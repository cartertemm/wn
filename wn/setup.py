"""Create a Windows 11 ARM64 VM in UTM and install it with no input after the questions."""

import contextlib
import dataclasses
import enum
import os
import shlex
import shutil
import subprocess
import sys
import tempfile
import time
from typing import Optional, Tuple

from wn.agent import LOG_PATH, REPOSITORY_DIRECTORY, install_launch_agent, launch_agent_path
from wn.apps import DEFAULT_APP_NAMES, apps_named
from wn.backends.utm import STOPPED_STATE, UTMBackend, UTMCtlError
from wn.battery_file import prepare_battery_file
from wn.config import agent_has_work, check_vm_name, check_vm_name_case, config_path, load_config, update_config_file, update_vm_settings, vm_hint
from wn.downloads import BYTES_PER_GB, CACHE_FILE_NAME, DEFAULT_DOWNLOADS_DIR, WINDOWS_ROLE, fetch_all, verified_roles
from wn.errors import WnError
from wn.invocation import wn_command
from wn.payload import BATTERY_DRIVER, build_payload_iso, clone_file
from wn.qcow2 import create_empty_qcow2
from wn.qmp import QMPConnectionError, QMPError, qmp_client_for
from wn.screendump import looks_drawn, take_screendump
from wn.unattend import DEFAULT_EDITION, DEFAULT_TIME_ZONE, EDITIONS, SETUP_DONE_MARKER, SETUP_DONE_TEXT, SETUP_REBOOTING_TEXT, UnattendOptions, computer_name_for, mac_time_zone
from wn.utm_config import (
	BUNDLE_SUFFIX,
	DATA_DIRECTORY_NAME,
	DEFAULT_OPTIONS,
	FALLBACK_DISPLAY,
	SETUP_DISPLAY,
	UTMConfigError,
	WINDOW_DISPLAY,
	check_battery_file,
	check_qmp_socket_files,
	default_battery_file,
	detach_drives,
	random_mac_address,
	set_display_hardware,
	write_bundle,
)

UTM_APP_PATH = "/Applications/UTM.app"
UTM_PROCESS_NAME = "UTM"
WINDOWS_ISO_IMAGE = "windows11-arm64.iso"
PAYLOAD_IMAGE = "wnsetup.iso"
DISK_IMAGE = DEFAULT_OPTIONS["disk_image"]
CAPS_LOCK_TARGET = "kp_0"
DEFAULT_DISK_GIB = 64
# Measured peak near 40 GB with Microsoft's ISO: an 8.1 GB download cache, the 8.5 GB ISO copy, and the disk image during install.
MICROSOFT_ISO_SPACE_BYTES = 8 * BYTES_PER_GB
OTHER_DOWNLOADS_SPACE_BYTES = 1 * BYTES_PER_GB
BUNDLE_SPACE_WITHOUT_ISO_BYTES = 33 * BYTES_PER_GB

UTM_QUIT_TIMEOUT_SECONDS = 30
UTM_REGISTER_TIMEOUT_SECONDS = 60
QMP_OPEN_TIMEOUT_SECONDS = 120
BOOT_KEY_BURST_SECONDS = 15
BOOT_KEY_INTERVAL_SECONDS = 0.5
IP_POLL_SECONDS = 10
MARKER_POLL_SECONDS = 15
INSTALL_TIMEOUT_SECONDS = 60 * 60
HEARTBEAT_SECONDS = 60
STOP_TIMEOUT_SECONDS = 180
BOOT_TIMEOUT_SECONDS = 5 * 60
DESKTOP_TIMEOUT_SECONDS = 3 * 60
DESKTOP_POLL_SECONDS = 5
SHORT_POLL_SECONDS = 1
SECONDS_PER_MINUTE = 60
CAMERA_PROMPT_TEXT = "macOS will ask whether wn-agent may use the camera. Click Allow."


class SetupError(WnError):
	"""Raised when wn setup cannot create or install the VM."""


class IsoReadError(SetupError):
	def __init__(self, path, error):
		super().__init__("cannot read the ISO {}: {}".format(path, error.strerror))


@dataclasses.dataclass(frozen=True)
class SetupOptions:
	name: str
	username: str
	bundle_dir: str
	downloads_dir: str
	password: str = ""
	cpus: int = DEFAULT_OPTIONS["cpu_count"]
	memory_mib: int = DEFAULT_OPTIONS["memory_mib"]
	disk_gib: int = DEFAULT_DISK_GIB
	headless: bool = False
	software: Tuple[str, ...] = DEFAULT_APP_NAMES
	start_screen_reader: Optional[str] = None
	edition: str = DEFAULT_EDITION
	mac_address: Optional[str] = None
	battery: bool = True
	battery_file: Optional[str] = None
	camera: bool = True
	iso: Optional[str] = None
	remap_caps_lock: bool = False
	privacy_off: Tuple[str, ...] = ()


def nearest_existing_directory(path):
	path = os.path.abspath(os.path.expanduser(path))
	while not os.path.exists(path):
		path = os.path.dirname(path)
	return path


def directory_file_bytes(path, skip_names=frozenset()):
	if not os.path.isdir(path):
		return 0
	with os.scandir(path) as entries:
		return sum(entry.stat().st_size for entry in entries if entry.is_file() and entry.name not in skip_names)


def running_vm_names(backend):
	return [name for _, state, name in backend.machines() if state != STOPPED_STATE]


def check_no_running_vms(backend):
	running = running_vm_names(backend)
	if running:
		raise SetupError("wn setup restarts UTM, which stops every running VM. Stop all VMs first, then run {} setup again. Running: {}".format(wn_command(), ", ".join(running)))


def check_new_vm_name(name, battery_file=None):
	"""Raise when setup cannot create VM ``name``. Pass ``battery_file`` when the VM gets the native battery."""
	check_vm_name(name)
	check_qmp_socket_files(name)
	vms = load_config().vms
	check_vm_name_case(name, vms)
	if name in vms:
		raise SetupError("the config already has a VM named '{}'. Pick another name, or run {} delete {} first".format(name, wn_command(), shlex.quote(name)))
	if battery_file is not None:
		try:
			check_battery_file(battery_file)
		except UTMConfigError:
			raise SetupError("QEMU cannot open the battery file {} because its name has a space. Pick a VM name without spaces, or add --no-battery".format(battery_file)) from None


@contextlib.contextmanager
def keep_awake(popen=subprocess.Popen):
	"""Keep the Mac from idle sleep, which pauses the VM. ``-w`` makes caffeinate exit with wn, even when wn is killed."""
	process = popen(["caffeinate", "-i", "-w", str(os.getpid())])
	try:
		yield
	finally:
		process.terminate()
		process.wait()


def install_agent():
	return install_launch_agent(sys.executable, REPOSITORY_DIRECTORY)


def quit_utm(run=subprocess.run, sleep=time.sleep, clock=time.monotonic):
	"""Quit UTM by PID if it runs, and wait until it is gone."""
	result = run(["pgrep", "-x", UTM_PROCESS_NAME], capture_output=True, text=True)
	for pid in result.stdout.split():
		run(["kill", pid], capture_output=True)
		deadline = clock() + UTM_QUIT_TIMEOUT_SECONDS
		while run(["kill", "-0", pid], capture_output=True).returncode == 0:
			if clock() > deadline:
				raise SetupError("UTM (PID {}) did not quit within {} s. Quit it and run the command again".format(pid, UTM_QUIT_TIMEOUT_SECONDS))
			sleep(SHORT_POLL_SECONDS / 4)


def open_utm(run=subprocess.run):
	"""Open UTM in the background. It reads every bundle when it starts."""
	try:
		run(["open", "-g", UTM_APP_PATH], check=True)
	except subprocess.CalledProcessError as error:
		raise SetupError("cannot open UTM: {}".format(error)) from None


def restart_utm(run=subprocess.run, sleep=time.sleep, clock=time.monotonic):
	"""Quit UTM if it runs, then open it so it rereads every bundle."""
	quit_utm(run, sleep, clock)
	open_utm(run)


def wait_for_vm(backend, name, sleep=time.sleep, clock=time.monotonic):
	"""Wait until UTM lists VM ``name``, which is the VM of ``backend``."""
	deadline = clock() + UTM_REGISTER_TIMEOUT_SECONDS
	while True:
		try:
			if backend.exists():
				return
		except UTMCtlError:
			pass
		if clock() > deadline:
			raise SetupError("UTM did not list the VM '{}' within {} s. Open UTM and check it".format(name, UTM_REGISTER_TIMEOUT_SECONDS))
		sleep(SHORT_POLL_SECONDS)


class Stage(enum.Enum):
	"""How far wn setup got, which decides what the user must do after it stops early."""
	NO_VM = enum.auto()
	NOT_IN_UTM = enum.auto()
	INSTALLING = enum.auto()
	INSTALLED = enum.auto()


class Installer:
	"""Runs every step of ``wn setup``. The collaborators are parameters so tests can replace them."""

	def __init__(self, options, output, backend=None, fetch=fetch_all, build_payload=build_payload_iso, restart=restart_utm,
			qmp_client_factory=qmp_client_for, clock=time.monotonic, sleep=time.sleep, install_agent=install_agent, keep_awake=keep_awake):
		self.options = options
		self.output = output
		self.backend = backend or UTMBackend({}, options.name)
		self.fetch = fetch
		self.build_payload = build_payload
		self.restart = restart
		self.qmp_client_factory = qmp_client_factory
		self.clock = clock
		self.sleep = sleep
		self.install_agent = install_agent
		self.keep_awake = keep_awake
		self.started_at = clock()
		self.stage = Stage.NO_VM
		self.bundle = os.path.join(os.path.expanduser(options.bundle_dir), options.name + BUNDLE_SUFFIX)
		self.battery_file = options.battery_file or default_battery_file(options.name)

	def report(self, message):
		elapsed = int(self.clock() - self.started_at)
		self.output.write("[{:02d}:{:02d}] {}\n".format(elapsed // SECONDS_PER_MINUTE, elapsed % SECONDS_PER_MINUTE, message))
		self.output.flush()

	def run(self):
		with self.keep_awake():
			return self._install()

	def _install(self):
		self.check_ready()
		downloads = self.fetch(self.options.downloads_dir, apps=apps_named(self.options.software), report=self.report,
			pinned_iso=EDITIONS[self.options.edition].pinned_iso, local_iso=self.options.iso, output=self.output)
		self.create_bundle(downloads)
		self.stage = Stage.NOT_IN_UTM
		self.register_vm()
		self.report("Restarting UTM so it finds the new VM")
		self.restart_utm_and_wait()
		self.stage = Stage.INSTALLING
		self.report("Starting the VM. Windows Setup runs on its own from here")
		self.backend.start()
		self.press_keys_at_boot_prompt()
		self.wait_for_install()
		self.stage = Stage.INSTALLED
		if not self.options.headless:
			self.switch_to_final_display()
		else:
			self.finish_bundle(display=None)
		address = self.wait_for_ip()
		self.update_agent()
		self.print_summary(address)
		return address

	def next_steps(self):
		"""Say what a setup that stopped early left behind and what to do about it. Return an empty string when it left no VM."""
		name = self.options.name
		wn = wn_command()
		if self.stage is Stage.NO_VM:
			return ""
		if self.stage is Stage.INSTALLED:
			text = "Windows is installed in the VM '{}'.".format(name)
			return text + " To finish, run this command:\n  {} agent --install".format(wn) if self.needs_agent() else text
		delete = "\n  {} delete {}\nFinished downloads are kept for the next {} setup.".format(wn, shlex.quote(name), wn)
		if self.stage is Stage.NOT_IN_UTM:
			return "The VM '{}' is not finished. To remove it, quit UTM, open it again, and run this command:{}".format(name, delete)
		return "The VM '{}' is not finished and may still be running. To remove it, run these commands:\n  {} stop {} --force{}".format(name, wn, shlex.quote(name), delete)

	def check_ready(self):
		if not os.path.isdir(UTM_APP_PATH):
			raise SetupError("UTM is not installed. Get it from https://mac.getutm.app and put it in /Applications")
		check_new_vm_name(self.options.name, self.battery_file if self.options.battery else None)
		if self.backend.exists():
			raise SetupError("UTM already has a VM named '{}'. Pick another name, or delete that VM first".format(self.options.name))
		if os.path.exists(self.bundle):
			raise SetupError("{} already exists. Remove it first or pick another name".format(self.bundle))
		check_no_running_vms(self.backend)
		self.check_free_space()

	def reusable_download_bytes(self):
		"""Bytes in the downloads folder that this run can reuse. A cached Windows ISO for another edition, or any cached Windows ISO with --iso, is never reused."""
		downloads_dir = os.path.abspath(os.path.expanduser(self.options.downloads_dir))
		pinned_iso = EDITIONS[self.options.edition].pinned_iso
		windows_roles = {WINDOWS_ROLE} | {edition.pinned_iso.role for edition in EDITIONS.values() if edition.pinned_iso is not None}
		if not self.options.iso:
			windows_roles.discard(pinned_iso.role if pinned_iso else WINDOWS_ROLE)
		unused = {name for name, role in verified_roles(downloads_dir).items() if role in windows_roles}
		return directory_file_bytes(downloads_dir, unused | {CACHE_FILE_NAME})

	def check_free_space(self):
		downloads = nearest_existing_directory(self.options.downloads_dir)
		bundles = nearest_existing_directory(self.options.bundle_dir)
		cached = self.reusable_download_bytes()
		pinned_iso = EDITIONS[self.options.edition].pinned_iso
		if self.options.iso:
			try:
				iso_bytes = os.path.getsize(self.options.iso)
			except OSError as error:
				raise IsoReadError(self.options.iso, error) from None
		else:
			iso_bytes = pinned_iso.size if pinned_iso else MICROSOFT_ISO_SPACE_BYTES
		download_bytes = OTHER_DOWNLOADS_SPACE_BYTES + (0 if self.options.iso else iso_bytes)
		bundle_bytes = BUNDLE_SPACE_WITHOUT_ISO_BYTES + iso_bytes
		needed = {downloads: max(0, download_bytes - cached)}
		if os.stat(downloads).st_dev == os.stat(bundles).st_dev:
			needed[downloads] += bundle_bytes
		else:
			needed[bundles] = bundle_bytes
		for path, needed_bytes in needed.items():
			free = shutil.disk_usage(path).free
			if free < needed_bytes:
				raise SetupError("wn setup needs {:.1f} GB free on the volume that holds {}, and it has {:.1f} GB. Free some space first".format(
					needed_bytes / BYTES_PER_GB, path, free / BYTES_PER_GB))

	def create_bundle(self, downloads):
		self.report("Creating the VM bundle {}".format(self.bundle))
		options = self.options
		bundle_options = {
			"name": options.name,
			"mac_address": options.mac_address or random_mac_address(),
			"cpu_count": options.cpus,
			"memory_mib": options.memory_mib,
			"iso_image": WINDOWS_ISO_IMAGE,
			"driver_iso_image": PAYLOAD_IMAGE,
			"headless": options.headless,
			"display": SETUP_DISPLAY,
			"battery": options.battery,
			"battery_file": self.battery_file if options.battery else None,
			"secure_boot_driver": BATTERY_DRIVER if options.battery else None,
			"camera": options.camera,
		}
		try:
			write_bundle(os.path.dirname(self.bundle), bundle_options)
			if options.battery:
				prepare_battery_file(self.battery_file)
			data = os.path.join(self.bundle, DATA_DIRECTORY_NAME)
			create_empty_qcow2(os.path.join(data, DISK_IMAGE), options.disk_gib)
			clone_file(downloads.windows_iso, os.path.join(data, WINDOWS_ISO_IMAGE))
			self.report("Building the setup disc (answer file, drivers, guest tools{})".format("".join(", " + app.label for app in apps_named(downloads.apps))))
			self.build_payload(os.path.join(data, PAYLOAD_IMAGE), self.unattend_options(), downloads.virtio_iso, downloads.guest_tools_iso, downloads.apps, options.start_screen_reader, battery=options.battery)
		except BaseException as error:
			shutil.rmtree(self.bundle, ignore_errors=True)
			if isinstance(error, OSError):
				raise SetupError("cannot create {}: {}".format(self.bundle, error)) from None
			raise

	def unattend_options(self):
		options = self.options
		time_zone = mac_time_zone()
		if time_zone is None:
			self.report("Warning: cannot find the Windows time zone that matches this Mac. Windows will use {}".format(DEFAULT_TIME_ZONE))
		return UnattendOptions(
			username=options.username,
			password=options.password,
			computer_name=computer_name_for(options.name),
			edition=options.edition,
			time_zone=time_zone or DEFAULT_TIME_ZONE,
			num_lock_off=options.remap_caps_lock,
			privacy_off=options.privacy_off,
		)

	def restart_utm_and_wait(self):
		running = running_vm_names(self.backend)
		if running:
			raise SetupError("wn setup restarts UTM, which stops every running VM. Running: {}. Stop them first".format(", ".join(running)))
		self.restart()
		wait_for_vm(self.backend, self.options.name, self.sleep, self.clock)

	def _connect_qmp(self, timeout_seconds):
		deadline = self.clock() + timeout_seconds
		address = self.backend.qmp_socket_path()
		while True:
			client = self.qmp_client_factory(address)
			try:
				client.connect()
				return client
			except QMPConnectionError:
				if self.clock() > deadline:
					raise SetupError("QEMU's QMP server at {} did not open within {} s".format(address, timeout_seconds)) from None
				self.sleep(BOOT_KEY_INTERVAL_SECONDS)

	def press_keys_at_boot_prompt(self):
		"""Answer "Press any key to boot from CD or DVD" by pressing Return every half second for a while."""
		client = self._connect_qmp(QMP_OPEN_TIMEOUT_SECONDS)
		try:
			burst_end = self.clock() + BOOT_KEY_BURST_SECONDS
			while self.clock() < burst_end:
				client.execute("send-key", {"keys": [{"type": "qcode", "data": "ret"}]})
				self.sleep(BOOT_KEY_INTERVAL_SECONDS)
		finally:
			client.close()

	def _guest_ip(self):
		try:
			return self.backend.ip()
		except UTMCtlError:
			return None

	def _setup_marker(self):
		try:
			return self.backend.pull_file(SETUP_DONE_MARKER).strip()
		except UTMCtlError:
			return None

	def _check_still_running(self):
		state = self.backend.status().state
		if state == STOPPED_STATE:
			raise SetupError("the VM stopped during setup. Open it in UTM to see the screen")

	def wait_for_install(self):
		deadline = self.clock() + INSTALL_TIMEOUT_SECONDS
		phase = None
		last_report = self.clock()
		while True:
			address = self._guest_ip()
			marker = self._setup_marker() if address else None
			if marker == SETUP_DONE_TEXT:
				self.report("Windows is installed and has restarted once")
				return
			if marker == SETUP_REBOOTING_TEXT:
				new_phase = "Restarting into the finished system"
			elif address:
				new_phase = "Guest tools are running (IP {}). Finishing the first sign-in steps".format(address)
			else:
				new_phase = "Windows Setup is installing. This takes 15 to 25 minutes"
			if new_phase != phase or self.clock() - last_report >= HEARTBEAT_SECONDS:
				self.report(new_phase)
				phase = new_phase
				last_report = self.clock()
			if self.clock() > deadline:
				raise SetupError("setup did not finish within {} minutes. Open the VM in UTM to see the screen".format(INSTALL_TIMEOUT_SECONDS // SECONDS_PER_MINUTE))
			self._check_still_running()
			self.sleep(MARKER_POLL_SECONDS if address else IP_POLL_SECONDS)

	def stop_and_wait(self):
		self.backend.stop()
		deadline = self.clock() + STOP_TIMEOUT_SECONDS
		forced = False
		while self.backend.status().state != STOPPED_STATE:
			if self.clock() > deadline and not forced:
				self.report("Windows did not shut down within {} s. Powering off".format(STOP_TIMEOUT_SECONDS))
				self.backend.stop(force=True)
				forced = True
			self.sleep(SHORT_POLL_SECONDS)

	def finish_bundle(self, display):
		self.report("Shutting down to remove the install discs{}".format(" and switch the display to {}".format(display) if display else ""))
		self.stop_and_wait()
		detach_drives(self.bundle, [WINDOWS_ISO_IMAGE, PAYLOAD_IMAGE])
		if display:
			set_display_hardware(self.bundle, display)
		self.restart_utm_and_wait()
		self.report("Starting the finished VM")
		self.backend.start()

	def wait_for_ip(self):
		deadline = self.clock() + BOOT_TIMEOUT_SECONDS
		while True:
			address = self._guest_ip()
			if address:
				return address
			if self.clock() > deadline:
				raise SetupError("the VM did not report an IP address within {} s after starting".format(BOOT_TIMEOUT_SECONDS))
			self.sleep(SHORT_POLL_SECONDS)

	def desktop_drawn(self):
		deadline = self.clock() + DESKTOP_TIMEOUT_SECONDS
		with tempfile.TemporaryDirectory(prefix="wn-setup-") as directory:
			destination = os.path.join(directory, "screen.ppm")
			while True:
				try:
					with self.qmp_client_factory(self.backend.qmp_socket_path()) as client:
						take_screendump(client, destination)
					with open(destination, "rb") as screen:
						if looks_drawn(screen.read()):
							return True
				except (QMPConnectionError, QMPError, OSError, ValueError):
					pass
				if self.clock() > deadline:
					return False
				self.sleep(DESKTOP_POLL_SECONDS)

	def switch_to_final_display(self):
		"""Drop ramfb so Windows has one display, which removes the invisible second screen after viogpudo."""
		self.finish_bundle(WINDOW_DISPLAY)
		self.wait_for_ip()
		if self.desktop_drawn():
			self.report("The desktop draws on {}".format(WINDOW_DISPLAY))
			return
		self.report("The screen stayed blank on {}. Switching to {}, which has one display at a fixed resolution".format(WINDOW_DISPLAY, FALLBACK_DISPLAY))
		self.stop_and_wait()
		set_display_hardware(self.bundle, FALLBACK_DISPLAY)
		self.restart_utm_and_wait()
		self.backend.start()

	def register_vm(self):
		update_vm_settings(self.options.name, {"camera": self.options.camera, "battery_sync": self.options.battery})
		if self.options.remap_caps_lock:
			update_config_file({"keymap": dict(load_config().keymap, caps_lock=CAPS_LOCK_TARGET)})
		self.report("Added {} to {}".format(self.options.name, config_path()))

	def needs_agent(self):
		return self.options.battery or self.options.camera or self.options.remap_caps_lock

	def update_agent(self):
		if self.needs_agent():
			self.start_agent()
		elif os.path.exists(launch_agent_path()) and not agent_has_work(load_config()):
			self.output.write("If you no longer want the wn agent, run {} agent --uninstall\n".format(wn_command()))

	def start_agent(self):
		"""Install and start the launch agent that writes the Mac's battery to the battery file, runs wn-camera, and applies the key map."""
		path = self.install_agent()
		lines = ["Installed the wn agent and started it: {}".format(path)]
		if self.options.battery:
			lines.append("It writes the Mac's battery status to {} for the battery in Windows.".format(self.battery_file))
		if self.options.camera:
			lines.append(CAMERA_PROMPT_TEXT)
		if self.options.remap_caps_lock:
			lines.append("It applies the key map while UTM is in front.")
		lines += [
			"Log: {}".format(os.path.expanduser(LOG_PATH)),
			"To remove it: {} agent --uninstall".format(wn_command()),
		]
		for line in lines:
			self.output.write(line + "\n")

	def print_summary(self, address):
		self.report("Done")
		name = self.options.name
		wn = wn_command()
		config = load_config()
		default_vm = config.default_vm
		named = vm_hint(config, name)
		option = vm_hint(config, name, option=True)
		for line in (
			"",
			"VM name: {}".format(name),
			"IP address: {}".format(address),
			"User: {}".format(self.options.username),
			"Default VM: {}".format(default_vm or "none. Set one with {} default NAME".format(wn)),
			"",
			"Use it with wn:",
			"  {} status{}".format(wn, named),
			"  {} stop{}".format(wn, named),
			"  {} start{}".format(wn, named),
			"  {} key{} win+r".format(wn, option),
			"  {} type{} notepad".format(wn, option),
			"The UTM window shows the screen. Command acts as the Windows key there.",
			"",
			self.cache_hint(),
		):
			self.output.write(line + "\n")

	def cache_hint(self):
		downloads_dir = self.options.downloads_dir
		path = os.path.abspath(os.path.expanduser(downloads_dir))
		size = directory_file_bytes(path) / BYTES_PER_GB
		if path == os.path.expanduser(DEFAULT_DOWNLOADS_DIR):
			return "The download cache {} keeps the Windows ISO for the next wn setup ({:.1f} GB). To free the space, run {} delete --cache".format(downloads_dir, size, wn_command())
		return "The downloads in {} stay there for the next wn setup ({:.1f} GB). To free the space, delete the files wn downloaded there".format(downloads_dir, size)
