"""Write the Mac's battery status to the native battery in the guest, and manage the launch agent that runs it."""

import ctypes
import datetime
import json
import os
import re
import select
import signal
import subprocess
import sys
import threading
import time
from xml.sax.saxutils import escape

from wn.appbundle import build_app, camera_executable_path, executable_path, keymap_executable_path, remove_app
from wn.backend import create_backend
from wn.battery_access import BLOCKED_STATE, AccessMonitor, BatteryFix, fix_pid_path, state_path, vm_state
from wn.battery_file import BatteryFile, battery_file_path
from wn.battery_sync import LOG_PREFIX, MINUTES_PER_HOUR, POLL_SECONDS, WRITE_INTERVAL_SECONDS, battery_reading, run_sync_loop, sync_message
from wn.clipboard import CONNECTED_STATE as CLIPBOARD_CONNECTED_STATE, PROTOCOL_VERSION as CLIPBOARD_PROTOCOL_VERSION, ClipboardServer, read_state as read_clipboard_state
from wn.config import agent_has_work, config_path, load_config_skipping_bad_entries
from wn.errors import WnError
from wn.keymap import helper_arguments
from wn.invocation import wn_command
from wn.qmp import qmp_client_for
from wn.share_sftp import SERVING_STATE, SftpServerSupervisor, read_mac_state, remove_file, share_paths, utc_now
from wn.shares import HOST_ADDRESS, REMOVE_COMMAND, shares_for_vm
from wn.utm_config import camera_socket_file

PMSET_COMMAND = ["/usr/bin/pmset", "-g", "batt"]
LAUNCHCTL_PATH = "/bin/launchctl"
AC_POWER_TEXT = "'AC Power'"
CHARGING_STATES = ("charging", "finishing charge")
CHARGED_STATE = "charged"
LAUNCHD_LABEL = "com.wn.agent"
LAUNCHD_LABEL_VARIABLE = "XPC_SERVICE_NAME"
LAUNCHD_TEMPLATE = os.path.join(os.path.dirname(os.path.abspath(__file__)), "launchd", LAUNCHD_LABEL + ".plist")
LAUNCH_AGENTS_DIRECTORY = os.path.join("~", "Library", "LaunchAgents")
LOG_PATH = os.path.join("~", "Library", "Logs", "wn-agent.log")
PID_FILE = os.path.join("~", "Library", "Application Support", "wn", "agent.pid")
REPOSITORY_DIRECTORY = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
BATTERY_LINE = re.compile(r"-InternalBattery-\d+.*?\t(?P<percent>\d+)%;\s*(?P<state>[^;]+);\s*(?P<rest>.*)")
TIME_REMAINING = re.compile(r"(?P<hours>\d+):(?P<minutes>\d{2}) remaining")
LAUNCHCTL_PID = re.compile(r"^\s*pid = (\d+)\s*$", re.MULTILINE)
EXIT_RUNNING = 0
EXIT_NOT_RUNNING = 1
EXIT_STOPPED = 1
EXIT_BATTERY_WORKS = 0
EXIT_BATTERY_BLOCKED = 1
LIBSYSTEM_PATH = "/usr/lib/libSystem.B.dylib"
POWER_SOURCES_NOTIFICATION = b"com.apple.system.powersources"
NOTIFY_STATUS_OK = 0
NOTIFY_READ_BYTES = 4096
NOTIFIED_POLL_SECONDS = WRITE_INTERVAL_SECONDS
CAMERA_PID_FILE = os.path.join("~", "Library", "Application Support", "wn", "camera-{}.pid")
KEYMAP_PID_FILE = os.path.join("~", "Library", "Application Support", "wn", "keymap.pid")
KEYMAP_STATE_FILE = os.path.join("~", "Library", "Application Support", "wn", "keymap-applied.txt")
OLD_CAMERA_PID_FILE = os.path.join("~", "Library", "Application Support", "wn", "camera.pid")
CAMERA_RESTART_SECONDS = 5
CAMERA_STOP_SECONDS = 3
CAMERA_LOG_PREFIX = "camera: "
CAMERA_PROGRAM = "wn-camera"
KEYMAP_PROGRAM = "wn-keymap"
KEYMAP_LABEL = "keymap"
UNINSTALL_KEYMAP_WARNING = "The key map is still in the config. It stops working in the UTM window until you install the agent again. To remove it for good, run {wn} keymap unset FROM for each mapping before you uninstall.\n"
CAMERA_ACCESS_PREFIX = "wn-camera: access: "
CAMERA_ACCESS_ALLOWED = "allowed"
LOG_TAIL_BYTES = 64 * 1024
BOOTOUT_POLL_SECONDS = 0.1
BOOTOUT_WAIT_SECONDS = 10
INVALID_ENTRY_LOG_PREFIX = "config: ignoring an invalid entry until it is fixed: "
NOTHING_TO_DO_MESSAGE = "No VM in the config has battery_sync, camera, clipboard, or shares, and the key map is empty, so the agent has nothing to do"
CONFIG_LOG_PREFIX = "config: "
VM_LINE_INDENT = "  "


class AgentError(WnError):
	"""Raised when the agent cannot read the battery or manage its launch agent."""


def parse_pmset(text, updated):
	"""Turn ``pmset -g batt`` output into the battery status object that the battery sync reads."""
	lines = text.splitlines()
	on_ac = bool(lines) and AC_POWER_TEXT in lines[0]
	status = {"present": False, "percent": None, "charging": False, "on_ac": on_ac, "minutes_remaining": None, "updated": updated}
	for line in lines[1:]:
		match = BATTERY_LINE.search(line)
		if not match:
			continue
		state = match.group("state").strip()
		time_match = TIME_REMAINING.search(match.group("rest"))
		minutes = None
		if time_match and state != CHARGED_STATE:
			minutes = int(time_match.group("hours")) * MINUTES_PER_HOUR + int(time_match.group("minutes"))
		status.update(present=True, percent=int(match.group("percent")), charging=state in CHARGING_STATES, minutes_remaining=minutes)
		break
	return status


def battery_status(run=None):
	run = run or subprocess.run
	result = run(PMSET_COMMAND, capture_output=True, text=True)
	if result.returncode != 0:
		raise AgentError("pmset failed with exit code {}: {}".format(result.returncode, (result.stderr or "").strip() or "no output"))
	return parse_pmset(result.stdout, utc_now())


def qmp_address(config, vm_name, backend_factory=create_backend):
	return config.vm(vm_name).qmp_socket or backend_factory(config, vm_name).qmp_socket_path()


def sync_once(sync, status):
	"""Write one reading to the guest and return a line that says what happened."""
	try:
		return sync_message(sync.write(battery_reading(status)))
	except WnError as error:
		return LOG_PREFIX + str(error)


def launch_agent_path():
	return os.path.join(os.path.expanduser(LAUNCH_AGENTS_DIRECTORY), LAUNCHD_LABEL + ".plist")


def pid_file_path():
	return os.path.expanduser(PID_FILE)


def _launchctl(run, *arguments):
	return run([LAUNCHCTL_PATH] + list(arguments), capture_output=True, text=True)


def _require_success(result, verb):
	if result.returncode != 0:
		detail = (result.stderr or "").strip() or (result.stdout or "").strip() or "no output"
		raise AgentError("launchctl {} failed with exit code {}: {}".format(verb, result.returncode, detail))


def _service_target(uid):
	return "gui/{}/{}".format(uid, LAUNCHD_LABEL)


def _started_by_launchd():
	return os.environ.get(LAUNCHD_LABEL_VARIABLE) == LAUNCHD_LABEL


def launchd_state(run, uid):
	"""Return (loaded, pid) from ``launchctl print``. The PID is None while the job is loaded but not running."""
	result = _launchctl(run, "print", _service_target(uid))
	if result.returncode != 0:
		return False, None
	match = LAUNCHCTL_PID.search(result.stdout or "")
	return True, int(match.group(1)) if match else None


def camera_pid_file_path(vm_name):
	return os.path.expanduser(CAMERA_PID_FILE.format(vm_name))


def keymap_pid_file_path():
	return os.path.expanduser(KEYMAP_PID_FILE)


def _write_pid_file(path, pid):
	os.makedirs(os.path.dirname(path), exist_ok=True)
	with open(path, "w") as pid_file:
		pid_file.write("{}\n".format(pid))


def _live_pid(path):
	"""Return the PID in ``path``, or None if there is no file or that process has exited."""
	try:
		with open(path) as pid_file:
			pid = int(pid_file.read().strip())
	except (OSError, ValueError):
		return None
	try:
		os.kill(pid, 0)
	except ProcessLookupError:
		return None
	except PermissionError:
		pass
	return pid


def foreground_pid():
	return _live_pid(pid_file_path())


def camera_pid(vm_name):
	return _live_pid(camera_pid_file_path(vm_name))


def keymap_state_file_path():
	return os.path.expanduser(KEYMAP_STATE_FILE)


def keymap_command(keymap):
	"""Return the wn-keymap command for ``keymap``. With an empty map, wn-keymap removes the mappings an earlier run left on, then exits."""
	return [keymap_executable_path(), "--state", keymap_state_file_path()] + helper_arguments(keymap)


def keymap_pid():
	return _live_pid(keymap_pid_file_path())


def render_launch_agent(python, working_directory):
	with open(LAUNCHD_TEMPLATE) as template_file:
		text = template_file.read()
	for placeholder, value in (
		("@LABEL@", LAUNCHD_LABEL),
		("@AGENT@", executable_path()),
		("@PYTHON@", python),
		("@WORKING_DIRECTORY@", working_directory),
		("@LOG@", os.path.expanduser(LOG_PATH)),
	):
		text = text.replace(placeholder, escape(value))
	return text


def install_launch_agent(python, working_directory, run=None, uid=None, sleep=time.sleep):
	"""Build the agent app, write the launch agent plist that runs it, and load it. Return the plist path.

	The plist starts Python through the app's stub, so macOS asks once whether wn-agent may use UTM's data.
	``launchctl bootout`` returns before the old job is gone, and a bootstrap before then fails with error 5, so wait for it.
	"""
	run = run or subprocess.run
	uid = os.getuid() if uid is None else uid
	path = launch_agent_path()
	if os.path.exists(path):
		_launchctl(run, "bootout", "gui/{}/{}".format(uid, LAUNCHD_LABEL))
		for _ in range(round(BOOTOUT_WAIT_SECONDS / BOOTOUT_POLL_SECONDS)):
			if not launchd_state(run, uid)[0]:
				break
			sleep(BOOTOUT_POLL_SECONDS)
	build_app(run)
	os.makedirs(os.path.dirname(path), exist_ok=True)
	os.makedirs(os.path.dirname(os.path.expanduser(LOG_PATH)), exist_ok=True)
	with open(path, "w") as plist_file:
		plist_file.write(render_launch_agent(python, working_directory))
	_require_success(_launchctl(run, "bootstrap", "gui/{}".format(uid), path), "bootstrap")
	return path


def uninstall_launch_agent(run=None, uid=None):
	"""Unload and delete the launch agent. Return False if it was not installed."""
	run = run or subprocess.run
	uid = os.getuid() if uid is None else uid
	path = launch_agent_path()
	if not os.path.exists(path):
		return False
	_launchctl(run, "bootout", "gui/{}/{}".format(uid, LAUNCHD_LABEL))
	os.remove(path)
	remove_file(state_path())
	remove_app()
	return True


def _register_power_notifications():
	library = ctypes.CDLL(LIBSYSTEM_PATH)
	library.notify_register_file_descriptor.restype = ctypes.c_uint32
	notify_fd = ctypes.c_int()
	token = ctypes.c_int()
	status = library.notify_register_file_descriptor(POWER_SOURCES_NOTIFICATION, ctypes.byref(notify_fd), 0, ctypes.byref(token))
	if status != NOTIFY_STATUS_OK:
		raise AgentError("notify_register_file_descriptor returned status {}".format(status))
	return notify_fd.value


def power_change_waiter(log, register=_register_power_notifications):
	"""Return a wait function that ends early when macOS reports a power source change, and its poll interval.

	When the notification cannot be registered, log why and return time.sleep with the short poll interval.
	"""
	try:
		notify_fd = register()
	except (OSError, AttributeError, AgentError) as error:
		log.write("{}no power source notifications ({}), polling every {} s\n".format(LOG_PREFIX, error, POLL_SECONDS))
		log.flush()
		return time.sleep, POLL_SECONDS

	def wait(seconds):
		readable, _, _ = select.select([notify_fd], [], [], seconds)
		if readable:
			os.read(notify_fd, NOTIFY_READ_BYTES)

	return wait, NOTIFIED_POLL_SECONDS


def _stop_on_sigterm(signum, frame):
	raise KeyboardInterrupt


def camera_command(vm_name):
	return [camera_executable_path(), "--socket", camera_socket_file(vm_name)]


class HelperSupervisor:
	"""Runs a helper such as wn-camera or wn-keymap as a child, starts it again 5 s after it exits, and stops it with the agent.

	The helper writes to a pipe, and the supervisor copies each line to the agent log with the label in front. The supervisor logs its own message, after the label and ``log_prefix``, only when it differs from the last one.
	"""

	def __init__(self, label, command, log, pid_file, program, log_prefix="", popen=subprocess.Popen, wait=None):
		self.label = label
		self.command = command
		self.program = program
		self.log_prefix = log_prefix
		self.log = log
		self.popen = popen
		self.stopping = threading.Event()
		self.wait = wait or self.stopping.wait
		self.lock = threading.Lock()
		self.process = None
		self.thread = None
		self.last_message = None
		self.pid_file = pid_file

	def _write(self, message):
		if message == self.last_message:
			return
		self.last_message = message
		self.log.write("{}: {}{}\n".format(self.label, self.log_prefix, message))
		self.log.flush()

	def _copy_output(self, stream):
		with stream:
			for line in iter(stream.readline, b""):
				self.log.write("{}: {}\n".format(self.label, line.decode("utf-8", "replace").rstrip("\r\n")))
				self.log.flush()

	def _spawn(self):
		with self.lock:
			if self.stopping.is_set():
				return None, None
			try:
				self.process = self.popen(self.command, stdout=subprocess.PIPE, stderr=subprocess.STDOUT)
			except OSError as error:
				self._write("cannot start {}: {}".format(self.command[0], error))
				return None, None
			_write_pid_file(self.pid_file, self.process.pid)
			reader = None
			if self.process.stdout is not None:
				reader = threading.Thread(target=self._copy_output, args=(self.process.stdout,), daemon=True)
				reader.start()
			return self.process, reader

	def run(self):
		while not self.stopping.is_set():
			process, reader = self._spawn()
			if process is not None:
				code = process.wait()
				if reader is not None:
					reader.join(CAMERA_STOP_SECONDS)
				remove_file(self.pid_file)
				if self.stopping.is_set():
					return
				self._write("{} exited with code {}. Starting it again in {} s".format(self.program, code, CAMERA_RESTART_SECONDS))
			self.wait(CAMERA_RESTART_SECONDS)

	def start(self):
		self.thread = threading.Thread(target=self.run, daemon=True)
		self.thread.start()

	def stop(self):
		"""Send SIGTERM to the helper, and SIGKILL if it has not exited 3 s later."""
		with self.lock:
			self.stopping.set()
			process = self.process
		if process is not None:
			process.terminate()
			try:
				process.wait(timeout=CAMERA_STOP_SECONDS)
			except subprocess.TimeoutExpired:
				process.kill()
				process.wait()
		if self.thread is not None:
			self.thread.join()


def load_serving_config(log, path=None):
	"""Return the config without its invalid VMs and shares, and log one line for each one left out."""
	config, problems = load_config_skipping_bad_entries(path)
	for problem in problems:
		log.write(INVALID_ENTRY_LOG_PREFIX + problem + "\n")
	log.flush()
	return config


class AgentServices:
	"""Keeps one wn-camera supervisor per VM with camera on, one wn-keymap supervisor when the key map is not empty, and the battery file of each VM with battery_sync, in line with the config file."""

	def __init__(self, output, popen=subprocess.Popen, config_file=None):
		self.output = output
		self.popen = popen
		self.config_file = config_file or config_path()
		self.config_mtime = None
		self.config_error = None
		self.cameras = {}
		self.battery_files = {}
		self.keymap = None
		self.keymap_settings = {}

	def _mtime(self):
		try:
			return os.stat(self.config_file).st_mtime_ns
		except FileNotFoundError:
			return None

	def start(self, config):
		self.config_mtime = self._mtime()
		self.apply(config)

	def apply(self, config):
		self.battery_files = {name: BatteryFile(battery_file_path(name, settings), create=False) for name, settings in config.vms.items() if settings.battery_sync}
		wanted = [name for name, settings in config.vms.items() if settings.camera]
		for name in [name for name in self.cameras if name not in wanted]:
			self.cameras[name].stop()
			del self.cameras[name]
		for name in wanted:
			if name not in self.cameras:
				camera = HelperSupervisor(name, camera_command(name), self.output, camera_pid_file_path(name), CAMERA_PROGRAM, CAMERA_LOG_PREFIX, self.popen)
				self.cameras[name] = camera
				camera.start()
		if config.keymap != self.keymap_settings:
			self._stop_keymap()
			if config.keymap:
				self.keymap = HelperSupervisor(KEYMAP_LABEL, keymap_command(config.keymap), self.output, keymap_pid_file_path(), KEYMAP_PROGRAM, popen=self.popen)
				self.keymap.start()
			self.keymap_settings = dict(config.keymap)
		if not config.keymap:
			self._remove_left_over_keymap()

	def _remove_left_over_keymap(self):
		"""Run wn-keymap once with no mappings when a killed wn-keymap left its mappings on."""
		if os.path.exists(keymap_state_file_path()) and os.path.exists(keymap_executable_path()):
			self.popen(keymap_command({})).wait()

	def _stop_keymap(self):
		if self.keymap is not None:
			self.keymap.stop()
			self.keymap = None

	def _log_config_error(self, message):
		if message != self.config_error:
			self.config_error = message
			self.output.write(CONFIG_LOG_PREFIX + message + "\n")
			self.output.flush()

	def refresh(self):
		"""Load and apply the config again when the file changed, and return the battery files to write.

		A failed load or apply is logged once and tried again on the next call. Invalid VMs and shares are left out without a log line, because the share supervisor logs them.
		"""
		mtime = self._mtime()
		if mtime != self.config_mtime:
			try:
				config = load_config_skipping_bad_entries(self.config_file)[0]
			except WnError as error:
				self._log_config_error("cannot read the config, keeping the last good one: {}".format(error))
				return self.battery_files
			try:
				self.apply(config)
			except Exception as error:
				self._log_config_error("cannot apply the config, trying again: {}".format(error))
				return self.battery_files
			self.config_mtime = mtime
			self.config_error = None
		return self.battery_files

	def stop(self):
		for camera in self.cameras.values():
			camera.stop()
		self.cameras = {}
		self._stop_keymap()


def serve(config, output, wait=None, popen=subprocess.Popen):
	"""Serve every VM in the config until Ctrl+C or SIGTERM: battery files, camera helpers, and share servers. Config changes are picked up each tick. The PID is in the pid file while it runs."""
	if not agent_has_work(config):
		output.write(NOTHING_TO_DO_MESSAGE + "\n")
		return
	running = foreground_pid()
	if running is not None:
		raise AgentError("the agent is already running with PID {}. Run {} agent stop first".format(running, wn_command()))
	path = pid_file_path()
	_write_pid_file(path, os.getpid())
	remove_file(os.path.expanduser(OLD_CAMERA_PID_FILE))
	previous_handler = signal.signal(signal.SIGTERM, _stop_on_sigterm)
	services = AgentServices(output, popen)
	share_supervisor = SftpServerSupervisor(output, popen=popen, load=lambda path: load_serving_config(output, path))
	clipboard_server = ClipboardServer(output, load=lambda path: load_config_skipping_bad_entries(path)[0])
	try:
		output.write("Running the agent in the foreground with PID {}. Press Ctrl+C to stop\n".format(os.getpid()))
		output.flush()
		services.start(config)
		share_supervisor.start()
		clipboard_server.start()
		poll_seconds = POLL_SECONDS
		if wait is None:
			wait, poll_seconds = power_change_waiter(output)
		monitor = AccessMonitor(fix_running=lambda: _live_pid(fix_pid_path()) is not None, in_terminal=not _started_by_launchd())
		run_sync_loop(services.refresh, battery_status, output, wait, poll_seconds, on_write=monitor.update)
	except KeyboardInterrupt:
		return EXIT_STOPPED
	finally:
		clipboard_server.stop()
		share_supervisor.stop()
		services.stop()
		signal.signal(signal.SIGTERM, previous_handler)
		os.remove(path)


def start_agent(config, output, foreground=False, run=None, uid=None, wait=None):
	"""Start the launchd job if it is installed, else serve in the foreground."""
	run = run or subprocess.run
	uid = os.getuid() if uid is None else uid
	path = launch_agent_path()
	if foreground or not os.path.exists(path):
		return serve(config, output, wait)
	loaded, pid = launchd_state(run, uid)
	if pid is not None:
		output.write("{} is already running with PID {}\n".format(LAUNCHD_LABEL, pid))
	elif loaded:
		_require_success(_launchctl(run, "kickstart", _service_target(uid)), "kickstart")
		output.write("Started {} with launchctl kickstart\n".format(LAUNCHD_LABEL))
	else:
		_require_success(_launchctl(run, "bootstrap", "gui/{}".format(uid), path), "bootstrap")
		output.write("Loaded and started {} with launchctl bootstrap\n".format(LAUNCHD_LABEL))


def start_stopped_agent(output):
	"""Start the installed launch agent when no agent runs, so it serves the work that a command just added to the config."""
	if os.path.exists(launch_agent_path()) and foreground_pid() is None:
		start_agent(None, output)


def stop_agent(output, run=None, uid=None):
	"""Unload the launchd job, or send SIGTERM to the agent in the pid file.

	launchd restarts the job when it exits with an error, and the agent exits with an error after a SIGTERM. ``bootout`` stops it until
	the next login or ``wn agent start``, and leaves the plist in place.
	"""
	run = run or subprocess.run
	uid = os.getuid() if uid is None else uid
	if os.path.exists(launch_agent_path()) and launchd_state(run, uid)[0]:
		_require_success(_launchctl(run, "bootout", _service_target(uid)), "bootout")
		output.write("Stopped {} with launchctl bootout. It starts again when you log in or run {} agent start\n".format(LAUNCHD_LABEL, wn_command()))
		return
	pid = foreground_pid()
	if pid is None:
		output.write("not running\n")
		return
	os.kill(pid, signal.SIGTERM)
	output.write("Sent SIGTERM to the agent with PID {}\n".format(pid))


def _qmp_line(address):
	try:
		with qmp_client_for(address) as client:
			state = client.execute("query-status")["status"]
	except (WnError, OSError, KeyError, TypeError):
		return "QMP: {} (not reachable)".format(address)
	return "QMP: {} (reachable, VM {})".format(address, state)


def _battery_file_line(path):
	if not os.path.exists(path):
		return "Battery file: {} (missing)".format(path)
	try:
		_, block = BatteryFile(path).read()
	except WnError as error:
		return "Battery file: {} ({})".format(path, error)
	if block is None:
		return "Battery file: {} (no battery block yet)".format(path)
	updated = datetime.datetime.fromtimestamp(block["updated_unix"], datetime.timezone.utc)
	return "Battery file: {} (updated {})".format(path, updated.strftime("%Y-%m-%dT%H:%M:%SZ"))


def last_camera_access(log_path, vm_name):
	"""Return the text of the last camera access line that VM ``vm_name``'s wn-camera wrote to the log, or None."""
	try:
		with open(log_path, "rb") as log_file:
			log_file.seek(0, os.SEEK_END)
			log_file.seek(max(0, log_file.tell() - LOG_TAIL_BYTES))
			text = log_file.read().decode("utf-8", "replace")
	except OSError:
		return None
	prefix = "{}: {}".format(vm_name, CAMERA_ACCESS_PREFIX)
	states = [line[len(prefix):] for line in text.splitlines() if line.startswith(prefix)]
	return states[-1] if states else None


def _camera_lines(vm_name, settings):
	if not settings.camera:
		return ["Camera: off in the config"]
	pid = camera_pid(vm_name)
	lines = ["Camera: running, PID {}".format(pid) if pid is not None else "Camera: stopped"]
	access = last_camera_access(os.path.expanduser(LOG_PATH), vm_name)
	if access is not None and access != CAMERA_ACCESS_ALLOWED:
		lines.append("Camera access: {}".format(access))
	return lines


def clipboard_line(settings, vm_name, running):
	if not settings.clipboard:
		return "Clipboard: off in the config"
	if not running:
		return "Clipboard: not served, the agent is not running"
	state = read_clipboard_state()
	entry = state["vms"].get(vm_name)
	if state.get("protocol") != CLIPBOARD_PROTOCOL_VERSION or not isinstance(entry, dict):
		return "Clipboard: no state yet"
	if entry.get("state") == CLIPBOARD_CONNECTED_STATE:
		return "Clipboard: Mac to Windows, {}".format(entry.get("detail"))
	return "Clipboard: {}, {}".format(entry.get("state"), entry.get("detail"))


def _share_lines(config, vm_name, running):
	shares = shares_for_vm(config.shares, vm_name)
	if not shares:
		return ["Shares: none in the config"]
	lines = ["Shares: {0} ({0} Mac to Windows)".format(len(shares))]
	states = read_mac_state(share_paths())["shares"] if running else {}
	for share in shares:
		state = states.get(share.name)
		if not running:
			lines.append("Share {}: not served, the agent is not running".format(share.name))
		elif state is None:
			lines.append("Share {}: no state yet".format(share.name))
		elif state.get("state") == SERVING_STATE:
			lines.append("Share {}: serving {} on {}:{}, PID {}".format(share.name, share.mac_path, HOST_ADDRESS, share.port, state.get("pid")))
		else:
			lines.append("Share {}: {}, {}".format(share.name, state.get("state"), state.get("detail")))
	return lines


def _uninstall_share_warning(count):
	if count == 1:
		return "1 share is still in the config. It stops working until you install the agent again. To remove it for good, run {} {} NAME before you uninstall.\n".format(wn_command(), REMOVE_COMMAND)
	return "{} shares are still in the config. They stop working until you install the agent again. To remove them for good, run {} {} NAME for each before you uninstall.\n".format(count, wn_command(), REMOVE_COMMAND)


def _keymap_line(keymap):
	if not keymap:
		return "Key map: none in the config"
	count = "1 mapping" if len(keymap) == 1 else "{} mappings".format(len(keymap))
	pid = keymap_pid()
	return "Key map: {}, {}".format(count, "{} running, PID {}".format(KEYMAP_PROGRAM, pid) if pid is not None else "{} stopped".format(KEYMAP_PROGRAM))


def _battery_line(vm_name, settings):
	if not settings.battery_sync:
		return "Battery file: off in the config"
	state = vm_state(vm_name, foreground_pid())
	if state and state["state"] == BLOCKED_STATE:
		return "Battery: blocked by macOS. Run {} agent fix".format(wn_command())
	return _battery_file_line(battery_file_path(vm_name, settings))


def fix_battery(config, output, interactive, vm_name=None):
	"""Guide the user until macOS lets the agent write the battery files. Return an exit code."""
	names = [name for name in ([vm_name] if vm_name else config.vms) if config.vm(name).battery_sync]
	if not names:
		output.write("No VM in the config has battery_sync, so there is nothing to fix\n")
		return EXIT_BATTERY_WORKS
	fix = BatteryFix(output, foreground_pid)
	return EXIT_BATTERY_WORKS if fix.run(names, interactive) else EXIT_BATTERY_BLOCKED


def _vm_status_lines(config, vm_name, running):
	settings = config.vm(vm_name)
	battery = _battery_line(vm_name, settings)
	return [_qmp_line(qmp_address(config, vm_name)), battery] + _camera_lines(vm_name, settings) + [clipboard_line(settings, vm_name, running)] + _share_lines(config, vm_name, running)


def agent_status(config, output, vm_name=None, run=None, uid=None):
	"""Print whether the agent is installed and running, and what it serves for each VM. Return 0 when it runs, else 1."""
	run = run or subprocess.run
	uid = os.getuid() if uid is None else uid
	path = launch_agent_path()
	installed = os.path.exists(path)
	pid = launchd_state(run, uid)[1] if installed else None
	if pid is None:
		pid = foreground_pid()
	lines = [
		"Installed: yes ({})".format(path) if installed else "Installed: no",
		"Running: yes, PID {}".format(pid) if pid is not None else "Running: no",
	]
	if pid is None and not agent_has_work(config):
		lines.append(NOTHING_TO_DO_MESSAGE)
	lines.append(_keymap_line(config.keymap))
	names = list(config.vms) if vm_name is None else [vm_name]
	if not names:
		lines.append("VMs: none in the config")
	for name in names:
		lines.append(name + ":")
		lines += [VM_LINE_INDENT + line for line in _vm_status_lines(config, name, pid is not None)]
	output.write("".join(line + "\n" for line in lines))
	return EXIT_RUNNING if pid is not None else EXIT_NOT_RUNNING


def run_agent_command(arguments, config, output, messages=None, wait=None, vm_name=None, interactive=False):
	messages = messages or sys.stderr
	if arguments.once:
		status = battery_status()
		output.write(json.dumps(status, indent="\t") + "\n")
		output.flush()
		for name, settings in config.vms.items():
			if settings.battery_sync:
				messages.write("{}: {}\n".format(name, sync_once(BatteryFile(battery_file_path(name, settings)), status)))
	elif arguments.install:
		path = install_launch_agent(sys.executable, REPOSITORY_DIRECTORY)
		output.write("Installed {}. The agent now starts when you log in. Log: {}\n".format(path, os.path.expanduser(LOG_PATH)))
		if any(settings.battery_sync for settings in config.vms.values()):
			fix_battery(config, output, interactive)
	elif arguments.uninstall:
		shares = [share for share in config.shares if share.vm in config.vms]
		if shares and os.path.exists(launch_agent_path()):
			output.write(_uninstall_share_warning(len(shares)))
		if config.keymap and os.path.exists(launch_agent_path()):
			output.write(UNINSTALL_KEYMAP_WARNING.format(wn=wn_command()))
		if uninstall_launch_agent():
			output.write("Removed {}\n".format(launch_agent_path()))
		else:
			output.write("The launch agent is not installed\n")
	elif arguments.agent_command == "start":
		return start_agent(config, output, arguments.foreground, wait=wait)
	elif arguments.agent_command == "stop":
		stop_agent(output)
	elif arguments.agent_command == "fix":
		if not os.path.exists(launch_agent_path()) and foreground_pid() is None:
			raise AgentError("the wn agent is not installed. Run {} agent --install".format(wn_command()))
		start_stopped_agent(output)
		return fix_battery(config, output, interactive, vm_name)
	elif arguments.agent_command == "status":
		return agent_status(config, output, vm_name)
