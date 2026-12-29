import contextlib
import dataclasses
import io
import json
import os
import plistlib
import subprocess
import unittest
from unittest import mock

from fakes import FakeBackend, FakeClock, pin_wn_command, share_item, short_temporary_directory
from test_efivars import secure_flash
from wn.backend import VMStatus
from wn.backends.utm import UTMCtlError
from wn.config import REMOVE_SETTING, ConfigError, update_config_file, update_vm_settings
from wn.downloads import BYTES_PER_GB, IOT_ENTERPRISE_LTSC_ISO, Downloads
from wn.efivars import EFI_IMAGE_SECURITY_DATABASE_GUID, find, parse_signature_lists, qcow2_image, read_flash
from wn.authenticode import file_authenticode_sha256
from wn.payload import BATTERY_DRIVER
from wn.qmp import QMPConnectionError
from wn.setup import (
	INSTALL_TIMEOUT_SECONDS,
	PAYLOAD_IMAGE,
	WINDOWS_ISO_IMAGE,
	Installer,
	SetupError,
	SetupOptions,
	clone_file,
	keep_awake,
	open_utm,
	quit_utm,
	restart_utm,
	wait_for_vm,
)
from wn.unattend import EDITIONS, SETUP_DONE_MARKER
from wn.utm_config import DEFAULT_AUDIO_ARGUMENTS, WINDOW_DISPLAY, UTMConfigError


def setUpModule():
	pin_wn_command()


class ScriptedBackend:
	"""Answers like UTMBackend. ``ip_after`` and ``done_after`` are clock times when the guest gets there."""

	def __init__(self, clock, ip_after=600.0, done_after=900.0, known=False):
		self.clock = clock
		self.ip_after = ip_after
		self.done_after = done_after
		self.known = known
		self.state = "stopped"
		self.calls = []
		self.start_time = None

	def exists(self):
		return self.known

	def machines(self):
		return [("UUID", "stopped", "Windows")] if self.known else []

	def start(self):
		self.calls.append("start")
		self.state = "running"
		self.known = True
		if self.start_time is None:
			self.start_time = self.clock()

	def stop(self, force=False):
		self.calls.append("stop --force" if force else "stop")
		self.state = "stopped"

	def status(self):
		return VMStatus(name="Windows", state=self.state)

	def elapsed(self):
		return self.clock() - self.start_time if self.start_time is not None else -1

	def ip(self):
		if self.state == "running" and self.elapsed() >= self.ip_after:
			return "192.168.64.7"
		raise UTMCtlError("utmctl reported no IPv4 address")

	def pull_file(self, path):
		self.calls.append(("pull", path))
		if self.elapsed() >= self.done_after:
			return "done\n"
		if self.elapsed() >= self.ip_after:
			return "rebooting\n"
		raise UTMCtlError("cannot open file")

	def qmp_socket_path(self, session=False):
		return "tcp:127.0.0.1:4444"


class FakeQMP:
	def __init__(self, log, refusals=0):
		self.log = log
		self.refusals = refusals

	def __call__(self, address):
		return self

	def connect(self):
		if self.refusals:
			self.refusals -= 1
			raise QMPConnectionError("refused")
		self.log.append("connect")

	def close(self):
		self.log.append("close")

	def __enter__(self):
		self.connect()
		return self

	def __exit__(self, *exc_info):
		self.close()

	def execute(self, command, arguments=None):
		self.log.append((command, arguments))


class InstallerTestCase(unittest.TestCase):
	def setUp(self):
		self.directory = short_temporary_directory()
		self.addCleanup(self.directory.cleanup)
		root = self.directory.name
		home_patch = mock.patch.dict(os.environ, {"HOME": root})
		home_patch.start()
		self.addCleanup(home_patch.stop)
		self.bundle_dir = os.path.join(root, "bundles")
		os.makedirs(self.bundle_dir)
		self.windows_iso = os.path.join(root, "win.iso")
		with open(self.windows_iso, "wb") as iso:
			iso.write(b"windows")
		self.clock = FakeClock(1000.0)
		self.backend = ScriptedBackend(self.clock)
		self.qmp_log = []
		self.restarts = []
		self.payload_calls = []
		self.fetch_calls = []
		self.fetch_windows_isos = []
		self.agent_installs = []
		self.awake_log = []
		self.output = io.StringIO()
		self.group_container = os.path.join(root, "Library", "Group Containers", "WDNLXAD4W8.com.utmapp.UTM")
		os.makedirs(self.group_container)
		template = os.path.join(root, "edk2-arm-secure-vars.fd")
		with open(template, "wb") as template_file:
			template_file.write(qcow2_image(secure_flash()))
		template_patch = mock.patch("wn.utm_config.SECURE_VARS_TEMPLATE", template)
		template_patch.start()
		self.addCleanup(template_patch.stop)
		isdir_patch = mock.patch("wn.setup.os.path.isdir", side_effect=lambda path: path == "/Applications/UTM.app" or os.path.exists(path))
		isdir_patch.start()
		self.addCleanup(isdir_patch.stop)
		screen_patch = mock.patch("wn.setup.Installer.desktop_drawn", return_value=True)
		self.desktop_drawn = screen_patch.start()
		self.addCleanup(screen_patch.stop)
		self.free_bytes = 10 ** 15
		usage_patch = mock.patch("wn.setup.shutil.disk_usage", side_effect=lambda path: mock.Mock(free=self.free_bytes))
		self.disk_usage = usage_patch.start()
		self.addCleanup(usage_patch.stop)

	def fetch(self, downloads_dir, apps=(), report=None, pinned_iso=None, local_iso=None, output=None):
		self.fetch_calls.append((downloads_dir, tuple(app.name for app in apps)))
		self.fetch_windows_isos.append((pinned_iso, local_iso))
		return Downloads(windows_iso=local_iso or self.windows_iso, virtio_iso="virtio.iso", guest_tools_iso="tools.iso", apps={app.name: app.name + ".exe" for app in apps})

	def build_payload(self, image_path, unattend_options, virtio_iso, guest_tools_iso, app_paths, start_screen_reader=None, battery=True):
		self.payload_calls.append((unattend_options, virtio_iso, guest_tools_iso, app_paths, start_screen_reader, battery))
		with open(image_path, "wb") as image:
			image.write(b"payload")

	def restart_utm(self):
		self.restarts.append(self.clock())
		self.backend.known = True

	def install_agent(self):
		self.agent_installs.append(self.clock())
		return os.path.join(self.directory.name, "Library", "LaunchAgents", "com.wn.agent.plist")

	@contextlib.contextmanager
	def keep_awake(self):
		self.awake_log.append("awake")
		try:
			yield
		finally:
			self.awake_log.append("released")

	def installer(self, **overrides):
		values = {"name": "Windows", "username": "carter", "bundle_dir": self.bundle_dir, "downloads_dir": "/dl"}
		values.update(overrides)
		return Installer(
			SetupOptions(**values), self.output, backend=self.backend, fetch=self.fetch, build_payload=self.build_payload,
			restart=self.restart_utm, qmp_client_factory=FakeQMP(self.qmp_log),
			clock=self.clock, sleep=self.clock.sleep, install_agent=self.install_agent, keep_awake=self.keep_awake,
		)

	def bundle_config(self):
		with open(os.path.join(self.bundle_dir, "Windows.utm", "config.plist"), "rb") as config:
			return plistlib.load(config)


class RunTests(InstallerTestCase):
	def test_full_run(self):
		address = self.installer().run()
		self.assertEqual(address, "192.168.64.7")
		self.assertEqual(self.fetch_calls, [("/dl", ("nvda",))])
		unattend_options, virtio_iso, guest_tools_iso, app_paths, _, _ = self.payload_calls[0]
		self.assertEqual((unattend_options.username, unattend_options.computer_name, unattend_options.edition), ("carter", "WINDOWS", "Pro"))
		self.assertEqual((virtio_iso, guest_tools_iso, app_paths), ("virtio.iso", "tools.iso", {"nvda": "nvda.exe"}))
		self.assertEqual(self.backend.calls.count("start"), 2)
		self.assertIn("stop", self.backend.calls)
		self.assertEqual(len(self.restarts), 2)
		self.assertIn(("pull", SETUP_DONE_MARKER), self.backend.calls)

	def test_consumer_edition_fetches_microsoft_iso(self):
		self.installer().run()
		self.assertEqual(self.fetch_windows_isos, [(None, None)])

	def test_iot_enterprise_ltsc_fetches_its_pinned_iso(self):
		self.installer(edition="IoT Enterprise LTSC").run()
		self.assertEqual(self.fetch_windows_isos, [(IOT_ENTERPRISE_LTSC_ISO, None)])
		self.assertEqual(self.payload_calls[0][0].edition, "IoT Enterprise LTSC")

	def assert_iso_option_clones_the_given_iso(self, edition):
		user_iso = os.path.join(self.directory.name, "my windows.iso")
		with open(user_iso, "wb") as iso:
			iso.write(b"my own windows")
		cloned = []
		original_build_payload = self.build_payload

		def build_payload(image_path, *arguments, **keywords):
			with open(os.path.join(os.path.dirname(image_path), WINDOWS_ISO_IMAGE), "rb") as iso:
				cloned.append(iso.read())
			original_build_payload(image_path, *arguments, **keywords)
		self.build_payload = build_payload
		self.installer(edition=edition, iso=user_iso).run()
		self.assertEqual(self.fetch_windows_isos, [(EDITIONS[edition].pinned_iso, user_iso)])
		self.assertEqual(cloned, [b"my own windows"])
		with open(user_iso, "rb") as iso:
			self.assertEqual(iso.read(), b"my own windows")

	def test_iso_option_for_a_consumer_edition(self):
		self.assert_iso_option_clones_the_given_iso("Pro")

	def test_iso_option_for_iot_enterprise_ltsc(self):
		self.assert_iso_option_clones_the_given_iso("IoT Enterprise LTSC")

	def test_final_bundle(self):
		self.installer().run()
		config = self.bundle_config()
		self.assertEqual([display["Hardware"] for display in config["Display"]], [WINDOW_DISPLAY])
		self.assertEqual([drive["ImageType"] for drive in config["Drive"]], ["Disk"])
		data = os.listdir(os.path.join(self.bundle_dir, "Windows.utm", "Data"))
		self.assertEqual(sorted(data), ["disk.qcow2", "efi_vars.fd"])
		self.assertEqual(config["QEMU"]["MachinePropertyOverride"], "kernel-irqchip=off")
		audio = list(DEFAULT_AUDIO_ARGUMENTS)
		self.assertEqual(config["QEMU"]["AdditionalArguments"][4:4 + len(audio)], audio)

	def test_battery_is_on_by_default(self):
		self.installer().run()
		arguments = self.bundle_config()["QEMU"]["AdditionalArguments"]
		self.assertEqual(arguments[arguments.index("-machine") + 1], "nvdimm=on")
		self.assertIn("maxmem=8193M,slots=1", arguments)
		self.assertIn("memory-backend-file,id=wnbattery,share=on,mem-path=wn-battery-Windows.bin,size=1M", arguments)
		self.assertIn("nvdimm,id=wnbatterynv,memdev=wnbattery", arguments)
		with open(os.path.join(self.group_container, "wn-battery-Windows.bin"), "rb") as battery_file:
			self.assertEqual(battery_file.read(4), b"WNBT")
		self.assertTrue(self.payload_calls[0][-1])

	def test_battery_file_exists_before_the_first_start(self):
		path = os.path.join(self.group_container, "wn-battery-Windows.bin")
		original_start = self.backend.start
		seen = []

		def start():
			seen.append(os.path.exists(path))
			original_start()
		self.backend.start = start
		self.installer().run()
		self.assertTrue(seen[0])

	def test_vars_file_has_the_driver_hash_in_db(self):
		self.installer().run()
		flash = read_flash(os.path.join(self.bundle_dir, "Windows.utm", "Data", "efi_vars.fd"))
		lists = parse_signature_lists(find(flash, "db", EFI_IMAGE_SECURITY_DATABASE_GUID).data)
		self.assertEqual(lists[-1][1][0][1], file_authenticode_sha256(BATTERY_DRIVER))

	def test_installs_the_agent_and_says_how_to_remove_it(self):
		self.installer().run()
		self.assertEqual(len(self.agent_installs), 1)
		output = self.output.getvalue()
		self.assertIn("com.wn.agent.plist", output)
		self.assertIn("wn agent --uninstall", output)
		self.assertIn(os.path.join(self.group_container, "wn-battery-Windows.bin"), output)
		self.assertNotIn("Warning", output)

	def test_no_battery(self):
		self.installer(battery=False, camera=False).run()
		arguments = self.bundle_config()["QEMU"]["AdditionalArguments"]
		self.assertNotIn("nvdimm=on", arguments)
		self.assertEqual(os.listdir(os.path.join(self.bundle_dir, "Windows.utm", "Data")), ["disk.qcow2"])
		self.assertEqual(os.listdir(self.group_container), [])
		self.assertFalse(self.payload_calls[0][-1])
		self.assertEqual(self.agent_installs, [])

	def test_camera_is_on_by_default(self):
		self.installer().run()
		arguments = self.bundle_config()["QEMU"]["AdditionalArguments"]
		self.assertIn("usb-redir,chardev=wncam,id=wncam0,bus=wncam-xhci.0", arguments)
		self.assertIn("macOS will ask whether wn-agent may use the camera. Click Allow.", self.output.getvalue())

	def test_camera_without_battery_still_installs_the_agent(self):
		self.installer(battery=False).run()
		self.assertEqual(len(self.agent_installs), 1)
		output = self.output.getvalue()
		self.assertIn("Click Allow", output)
		self.assertNotIn("battery status", output)
		self.assertNotIn("Warning", output)

	def test_no_camera(self):
		self.installer(camera=False).run()
		arguments = self.bundle_config()["QEMU"]["AdditionalArguments"]
		self.assertFalse(any("wncam" in argument for argument in arguments))
		self.assertNotIn("Click Allow", self.output.getvalue())
		with open(os.path.join(self.directory.name, ".config", "wn", "config.json")) as config_file:
			config = json.load(config_file)
		self.assertEqual(config["vms"]["Windows"], {"camera": False, "battery_sync": True})

	def test_camera_without_battery_turns_battery_sync_off(self):
		self.installer(battery=False).run()
		with open(os.path.join(self.directory.name, ".config", "wn", "config.json")) as config_file:
			config = json.load(config_file)
		self.assertEqual(config["vms"]["Windows"], {"camera": True, "battery_sync": False})

	def test_no_battery_and_no_camera_register_the_vm_with_both_off(self):
		self.installer(battery=False, camera=False).run()
		with open(os.path.join(self.directory.name, ".config", "wn", "config.json")) as config_file:
			self.assertEqual(json.load(config_file), {"default_vm": "Windows", "vms": {"Windows": {"camera": False, "battery_sync": False}}})

	def test_no_battery_and_no_camera_with_the_agent_installed_says_how_to_remove_it(self):
		agent_path = os.path.join(self.directory.name, "Library", "LaunchAgents", "com.wn.agent.plist")
		os.makedirs(os.path.dirname(agent_path))
		open(agent_path, "w").close()
		self.installer(battery=False, camera=False).run()
		self.assertIn("If you no longer want the wn agent, run wn agent --uninstall", self.output.getvalue())
		with open(os.path.join(self.directory.name, ".config", "wn", "config.json")) as config_file:
			self.assertEqual(json.load(config_file), {"default_vm": "Windows", "vms": {"Windows": {"camera": False, "battery_sync": False}}})

	def test_no_battery_and_no_camera_with_shares_does_not_suggest_uninstall(self):
		share = share_item()
		config_file_path = os.path.join(self.directory.name, ".config", "wn", "config.json")
		os.makedirs(os.path.dirname(config_file_path))
		with open(config_file_path, "w") as config_file:
			json.dump({"default_vm": "Other", "vms": {"Other": {"battery_sync": False}}, "shares": [dict(share, vm="Other")]}, config_file)
		agent_path = os.path.join(self.directory.name, "Library", "LaunchAgents", "com.wn.agent.plist")
		os.makedirs(os.path.dirname(agent_path))
		open(agent_path, "w").close()
		self.installer(battery=False, camera=False).run()
		self.assertNotIn("--uninstall", self.output.getvalue())

	def test_no_battery_and_no_camera_without_the_agent_says_nothing_about_it(self):
		self.installer(battery=False, camera=False).run()
		self.assertNotIn("--uninstall", self.output.getvalue())

	def test_remap_caps_lock_adds_the_mapping_and_keeps_the_others(self):
		update_config_file({"keymap": {"meta_r": "ctrl_r"}})
		self.installer(remap_caps_lock=True).run()
		with open(os.path.join(self.directory.name, ".config", "wn", "config.json")) as config_file:
			self.assertEqual(json.load(config_file)["keymap"], {"meta_r": "ctrl_r", "caps_lock": "kp_0"})

	def test_remap_caps_lock_turns_num_lock_off_in_windows(self):
		self.installer(remap_caps_lock=True).run()
		self.assertTrue(self.payload_calls[0][0].num_lock_off)

	def test_no_remap_keeps_the_key_map_and_num_lock(self):
		self.installer().run()
		with open(os.path.join(self.directory.name, ".config", "wn", "config.json")) as config_file:
			self.assertNotIn("keymap", json.load(config_file))
		self.assertFalse(self.payload_calls[0][0].num_lock_off)

	def test_privacy_choice_reaches_the_answer_file(self):
		self.installer(privacy_off=("location", "tailored-experiences")).run()
		self.assertEqual(self.payload_calls[0][0].privacy_off, ("location", "tailored-experiences"))

	def test_privacy_settings_stay_on_by_default(self):
		self.installer().run()
		self.assertEqual(self.payload_calls[0][0].privacy_off, ())

	def test_remap_caps_lock_without_battery_and_camera_installs_the_agent(self):
		self.installer(battery=False, camera=False, remap_caps_lock=True).run()
		self.assertEqual(len(self.agent_installs), 1)
		output = self.output.getvalue()
		self.assertIn("It applies the key map while UTM is in front.", output)
		self.assertNotIn("battery status", output)
		self.assertNotIn("Click Allow", output)

	def test_agent_message_without_remap_does_not_mention_the_key_map(self):
		self.installer().run()
		self.assertNotIn("key map", self.output.getvalue())

	def test_falls_back_to_plain_ramfb_when_desktop_stays_blank(self):
		self.desktop_drawn.return_value = False
		self.installer().run()
		self.assertEqual([display["Hardware"] for display in self.bundle_config()["Display"]], ["ramfb"])
		self.assertEqual(self.backend.calls.count("start"), 3)
		self.assertIn("Switching to ramfb", self.output.getvalue())

	def test_headless_keeps_no_display(self):
		self.installer(headless=True).run()
		config = self.bundle_config()
		self.assertEqual(config["Display"], [])
		self.desktop_drawn.assert_not_called()

	def test_boot_key_burst(self):
		self.installer().run()
		keys = [entry for entry in self.qmp_log if isinstance(entry, tuple) and entry[0] == "send-key"]
		self.assertEqual(len(keys), 30)
		self.assertEqual(keys[0][1], {"keys": [{"type": "qcode", "data": "ret"}]})

	def test_waits_for_qmp_port(self):
		installer = self.installer()
		installer.qmp_client_factory = FakeQMP(self.qmp_log, refusals=3)
		installer.run()
		self.assertIn("connect", self.qmp_log)

	def test_without_nvda(self):
		self.installer(software=()).run()
		self.assertEqual(self.fetch_calls, [("/dl", ())])
		self.assertEqual(self.payload_calls[0][3], {})

	def test_fetches_the_chosen_apps_in_catalog_order(self):
		self.installer(software=("scoop", "nvda")).run()
		self.assertEqual(self.fetch_calls, [("/dl", ("nvda", "scoop"))])
		self.assertIn("Building the setup disc (answer file, drivers, guest tools, NVDA screen reader, Scoop)", self.output.getvalue())

	def test_passes_the_apps_and_the_screen_reader_to_the_setup_disc(self):
		self.installer(software=("nvda", "jaws"), start_screen_reader="jaws").run()
		self.assertEqual(self.payload_calls[0][3:5], ({"nvda": "nvda.exe", "jaws": "jaws.exe"}, "jaws"))

	def config_values(self):
		with open(os.path.join(self.directory.name, ".config", "wn", "config.json")) as config_file:
			return json.load(config_file)

	def test_registers_the_first_vm_as_the_default(self):
		self.installer(name="Windows").run()
		self.assertEqual(self.config_values(), {"default_vm": "Windows", "vms": {"Windows": {"camera": True, "battery_sync": True}}})

	def test_keeps_the_other_settings(self):
		path = os.path.join(self.directory.name, ".config", "wn", "config.json")
		os.makedirs(os.path.dirname(path))
		with open(path, "w") as config_file:
			config_file.write('{"key_delay_ms": 30}')
		self.installer().run()
		self.assertEqual(self.config_values(), {"key_delay_ms": 30, "default_vm": "Windows", "vms": {"Windows": {"camera": True, "battery_sync": True}}})

	def test_second_vm_is_registered_and_the_default_stays(self):
		update_vm_settings("Home", {})
		self.installer().run()
		self.assertEqual(self.config_values(), {"default_vm": "Home", "vms": {"Home": {}, "Windows": {"camera": True, "battery_sync": True}}})
		self.assertNotIn("Warning", self.output.getvalue())

	def test_mac_stays_awake_from_the_download_to_the_summary(self):
		installer = self.installer()
		fetch, print_summary = installer.fetch, installer.print_summary
		installer.fetch = lambda *args, **kwargs: self.awake_log.append("fetch") or fetch(*args, **kwargs)
		installer.print_summary = lambda address: self.awake_log.append("summary") or print_summary(address)
		installer.run()
		self.assertEqual(self.awake_log, ["awake", "fetch", "summary", "released"])

	def test_mac_may_sleep_again_after_setup_fails_or_is_canceled(self):
		for error in (SetupError("no space"), KeyboardInterrupt()):
			with self.subTest(error=error):
				self.awake_log.clear()
				with mock.patch("wn.setup.Installer.check_ready", side_effect=error), self.assertRaises(type(error)):
					self.installer().run()
				self.assertEqual(self.awake_log, ["awake", "released"])

	def test_vm_is_registered_when_the_install_wait_is_interrupted(self):
		with mock.patch("wn.setup.Installer.wait_for_install", side_effect=KeyboardInterrupt), self.assertRaises(KeyboardInterrupt):
			self.installer().run()
		self.assertEqual(self.config_values()["vms"], {"Windows": {"camera": True, "battery_sync": True}})

	def next_steps_after_stop_in(self, step, **options):
		"""Stop setup in ``step`` in each way it can stop, and return what it says to do next."""
		steps = set()
		for error in (KeyboardInterrupt(), SetupError("it failed")):
			self.setUp()
			installer = self.installer(**options)
			with mock.patch.object(installer, step, side_effect=error), self.assertRaises(type(error)):
				installer.run()
			steps.add(installer.next_steps())
		self.assertEqual(len(steps), 1)
		return steps.pop()

	def test_stop_before_the_vm_exists_needs_no_steps(self):
		for step in ("check_ready", "fetch", "create_bundle"):
			with self.subTest(step=step):
				self.assertEqual(self.next_steps_after_stop_in(step), "")

	def test_stop_before_utm_has_the_vm_says_to_reopen_utm(self):
		for step in ("register_vm", "restart_utm_and_wait"):
			with self.subTest(step=step):
				self.assertEqual(self.next_steps_after_stop_in(step),
					"The VM 'Windows' is not finished. To remove it, quit UTM, open it again, and run this command:\n  wn delete Windows\nFinished downloads are kept for the next wn setup.")

	def test_stop_during_the_install_says_how_to_remove_the_vm(self):
		for step in ("press_keys_at_boot_prompt", "wait_for_install"):
			with self.subTest(step=step):
				self.assertEqual(self.next_steps_after_stop_in(step, name="My VM", battery=False),
					"The VM 'My VM' is not finished and may still be running. To remove it, run these commands:\n  wn stop 'My VM' --force\n  wn delete 'My VM'\nFinished downloads are kept for the next wn setup.")

	def test_stop_after_windows_is_installed_keeps_the_vm(self):
		for step in ("finish_bundle", "wait_for_ip", "update_agent", "print_summary"):
			with self.subTest(step=step):
				self.assertEqual(self.next_steps_after_stop_in(step, headless=True), "Windows is installed in the VM 'Windows'. To finish, run this command:\n  wn agent --install")
		self.assertEqual(self.next_steps_after_stop_in("wait_for_ip", headless=True, battery=False, camera=False), "Windows is installed in the VM 'Windows'.")
		self.assertEqual(self.next_steps_after_stop_in("switch_to_final_display", battery=False, camera=False), "Windows is installed in the VM 'Windows'.")

	def test_unknown_mac_time_zone_warns_and_uses_utc(self):
		with mock.patch("wn.setup.mac_time_zone", return_value=None):
			self.installer().run()
		self.assertEqual(self.payload_calls[0][0].time_zone, "UTC")
		self.assertIn("Warning: cannot find the Windows time zone that matches this Mac. Windows will use UTC\n", self.output.getvalue())

	def test_vm_is_not_registered_when_the_bundle_is_not_created(self):
		with mock.patch("wn.setup.create_empty_qcow2", side_effect=OSError("disk full")), self.assertRaises(SetupError):
			self.installer().run()
		self.assertFalse(os.path.exists(os.path.join(self.directory.name, ".config", "wn", "config.json")))

	def test_progress_lines_have_elapsed_time(self):
		self.installer().run()
		lines = [line for line in self.output.getvalue().splitlines() if line.startswith("[")]
		self.assertTrue(any("Windows Setup is installing" in line for line in lines))
		self.assertTrue(any("Restarting into the finished system" in line for line in lines))
		self.assertRegex(lines[-1], r"^\[\d\d:\d\d\] Done$")
		self.assertIn("IP address: 192.168.64.7", self.output.getvalue())

	def test_summary_for_the_default_vm_has_plain_commands(self):
		self.installer().run()
		output = self.output.getvalue()
		self.assertIn("Default VM: Windows\n", output)
		self.assertIn("  wn status\n", output)
		self.assertNotIn("--vm", output)

	def test_summary_names_the_command_that_started_wn(self):
		with mock.patch("wn.invocation._command", "python3 -m wn"), mock.patch("wn.setup.DEFAULT_DOWNLOADS_DIR", "/dl"):
			self.installer().run()
		output = self.output.getvalue()
		self.assertIn("  python3 -m wn status\n", output)
		self.assertIn("To free the space, run python3 -m wn delete --cache", output)

	def test_summary_for_a_second_vm_names_it(self):
		update_vm_settings("Home", {})
		self.installer().run()
		output = self.output.getvalue()
		self.assertIn("Default VM: Home\n", output)
		self.assertIn("  wn status Windows\n", output)
		self.assertIn("  wn key --vm Windows win+r\n", output)

	def test_summary_quotes_a_name_with_a_space(self):
		update_vm_settings("Home", {})
		self.installer(name="My VM", battery=False).run()
		output = self.output.getvalue()
		self.assertIn("VM name: My VM\n", output)
		self.assertIn("  wn status 'My VM'\n", output)
		self.assertIn("  wn type --vm 'My VM' notepad\n", output)

	def test_summary_with_no_default_vm_names_the_vm(self):
		update_vm_settings("Home", {})
		update_vm_settings("Work", {})
		update_config_file({"default_vm": REMOVE_SETTING})
		self.installer().run()
		output = self.output.getvalue()
		self.assertIn("Default VM: none. Set one with wn default NAME\n", output)
		self.assertIn("  wn start Windows\n", output)
		self.assertIn("  wn key --vm Windows win+r\n", output)

	def test_summary_names_the_cache_and_how_to_delete_it(self):
		with mock.patch("wn.setup.DEFAULT_DOWNLOADS_DIR", "/dl"):
			self.installer().run()
		self.assertIn("The download cache /dl keeps the Windows ISO for the next wn setup (0.0 GB). To free the space, run wn delete --cache\n", self.output.getvalue())

	def test_summary_for_another_downloads_folder_says_to_delete_it(self):
		self.installer().run()
		self.assertIn("The downloads in /dl stay there for the next wn setup (0.0 GB). To free the space, delete the files wn downloaded there\n", self.output.getvalue())

	def test_summary_shows_the_cache_size(self):
		downloads_dir = os.path.join(self.directory.name, "downloads")
		os.makedirs(downloads_dir)
		with open(os.path.join(downloads_dir, "win.iso"), "wb") as cached:
			cached.truncate(2 * BYTES_PER_GB)
		self.installer(downloads_dir=downloads_dir).run()
		self.assertIn("(2.0 GB)", self.output.getvalue())


class FailureTests(InstallerTestCase):
	def test_name_with_a_slash(self):
		with self.assertRaises(ConfigError) as context:
			self.installer(name="a/b").run()
		self.assertEqual(str(context.exception), "the VM name 'a/b' must not be empty or contain '/'")
		self.assertEqual(self.fetch_calls, [])

	def test_name_that_ends_in_session(self):
		with self.assertRaises(ConfigError) as context:
			self.installer(name="Work-session").run()
		self.assertEqual(str(context.exception), "the VM name 'Work-session' must not end in '-session'")
		self.assertEqual(self.fetch_calls, [])

	def test_name_that_differs_only_in_case_from_a_config_vm(self):
		update_vm_settings("windows", {})
		with self.assertRaises(ConfigError) as context:
			self.installer().run()
		self.assertEqual(str(context.exception), "the VM name 'Windows' differs from the VM 'windows' only in letter case. VM names must differ in more than letter case")
		self.assertEqual(self.fetch_calls, [])

	def test_name_already_in_the_config(self):
		update_vm_settings("Windows", {})
		with self.assertRaises(SetupError) as context:
			self.installer().run()
		self.assertEqual(str(context.exception), "the config already has a VM named 'Windows'. Pick another name, or run wn delete Windows first")
		self.assertEqual(self.fetch_calls, [])

	def test_name_with_a_space_already_in_the_config(self):
		update_vm_settings("My VM", {})
		with self.assertRaises(SetupError) as context:
			self.installer(name="My VM").run()
		self.assertEqual(str(context.exception), "the config already has a VM named 'My VM'. Pick another name, or run wn delete 'My VM' first")

	def test_name_with_a_space_and_the_battery(self):
		with self.assertRaises(SetupError) as context:
			self.installer(name="My VM").run()
		self.assertIn("because its name has a space. Pick a VM name without spaces, or add --no-battery", str(context.exception))
		self.assertEqual(self.fetch_calls, [])

	def test_name_with_a_space_and_no_battery(self):
		self.installer(name="My VM", battery=False).run()
		self.assertEqual(len(self.fetch_calls), 1)

	def test_existing_vm(self):
		self.backend.known = True
		with self.assertRaises(SetupError):
			self.installer().run()
		self.assertEqual(self.fetch_calls, [])

	def test_vm_name_too_long_for_the_qmp_sockets(self):
		with self.assertRaises(UTMConfigError):
			self.installer(name="W" * 100).run()
		self.assertEqual(self.fetch_calls, [])

	def test_other_vm_running(self):
		self.backend.machines = lambda: [("UUID", "started", "Linux"), ("UUID2", "started", "Work")]
		with self.assertRaises(SetupError) as context:
			self.installer().run()
		self.assertEqual(str(context.exception), "wn setup restarts UTM, which stops every running VM. Stop all VMs first, then run wn setup again. Running: Linux, Work")
		self.assertEqual(self.fetch_calls, [])

	def test_vm_started_during_download_blocks_the_restart(self):
		def fetch_then_start_vm(*arguments, **keywords):
			self.backend.machines = lambda: [("UUID", "started", "Linux")]
			return self.fetch(*arguments, **keywords)
		installer = self.installer()
		installer.fetch = fetch_then_start_vm
		with self.assertRaises(SetupError) as context:
			installer.run()
		self.assertIn("Linux", str(context.exception))
		self.assertEqual(str(context.exception), "wn setup restarts UTM, which stops every running VM. Running: Linux. Stop them first")
		self.assertEqual(self.restarts, [])

	def test_vm_started_during_install_blocks_the_second_restart(self):
		original_stop = self.backend.stop

		def stop_then_start_other_vm(force=False):
			original_stop(force)
			self.backend.machines = lambda: [("UUID", "stopped", "Windows"), ("UUID2", "started", "Linux")]
		self.backend.stop = stop_then_start_other_vm
		with self.assertRaises(SetupError) as context:
			self.installer().run()
		self.assertIn("Linux", str(context.exception))
		self.assertEqual(len(self.restarts), 1)

	def test_not_enough_free_space(self):
		self.free_bytes = 10 * 1000 ** 3
		with self.assertRaises(SetupError) as context:
			self.installer().run()
		self.assertIn("GB free", str(context.exception))
		self.assertEqual(self.fetch_calls, [])

	def test_cached_downloads_count_as_free_space(self):
		downloads_dir = os.path.join(self.directory.name, "downloads")
		os.makedirs(downloads_dir)
		with open(os.path.join(downloads_dir, "win.iso"), "wb") as cached:
			cached.write(b"x" * 60)
		with self.space_constants():
			self.free_bytes = 1040
			self.installer(downloads_dir=downloads_dir).check_free_space()
			self.free_bytes = 1039
			with self.assertRaises(SetupError):
				self.installer(downloads_dir=downloads_dir).check_free_space()

	def space_constants(self):
		return mock.patch.multiple("wn.setup", MICROSOFT_ISO_SPACE_BYTES=60, OTHER_DOWNLOADS_SPACE_BYTES=40, BUNDLE_SPACE_WITHOUT_ISO_BYTES=940)

	def assert_space_needed(self, needed_bytes, **overrides):
		self.free_bytes = needed_bytes
		self.installer(**overrides).check_free_space()
		self.free_bytes = needed_bytes - 1
		with self.assertRaises(SetupError):
			self.installer(**overrides).check_free_space()

	def test_space_fits_the_microsoft_iso(self):
		with self.space_constants():
			self.assert_space_needed(60 + 40 + 940 + 60)

	def test_space_fits_the_pinned_iso(self):
		small_iso = dataclasses.replace(EDITIONS["IoT Enterprise LTSC"], pinned_iso=dataclasses.replace(IOT_ENTERPRISE_LTSC_ISO, size=30))
		with self.space_constants(), mock.patch.dict("wn.setup.EDITIONS", {"IoT Enterprise LTSC": small_iso}):
			self.assert_space_needed(30 + 40 + 940 + 30, edition="IoT Enterprise LTSC")

	def test_space_with_iso_option_leaves_out_the_iso_download_and_counts_its_size(self):
		with self.space_constants():
			self.assert_space_needed(40 + 940 + len(b"windows"), iso=self.windows_iso)

	def test_space_with_a_missing_iso_gives_an_error(self):
		missing = os.path.join(self.directory.name, "missing.iso")
		with self.assertRaises(SetupError) as context:
			self.installer(iso=missing).check_free_space()
		self.assertEqual(str(context.exception), "cannot read the ISO {}: No such file or directory".format(missing))

	def write_verified_download(self, name, role, size):
		downloads_dir = os.path.join(self.directory.name, "downloads")
		os.makedirs(downloads_dir, exist_ok=True)
		path = os.path.join(downloads_dir, name)
		with open(path, "wb") as cached:
			cached.write(b"x" * size)
		cache_path = os.path.join(downloads_dir, "verified.json")
		cache = {}
		if os.path.exists(cache_path):
			with open(cache_path, encoding="utf-8") as file:
				cache = json.load(file)
		cache[name] = {"role": role, "path": path, "size": size, "mtime_ns": 0, "sha256": "0" * 64}
		with open(cache_path, "w", encoding="utf-8") as file:
			json.dump(cache, file)
		return downloads_dir

	def small_ltsc_iso(self):
		small_iso = dataclasses.replace(EDITIONS["IoT Enterprise LTSC"], pinned_iso=dataclasses.replace(IOT_ENTERPRISE_LTSC_ISO, size=30))
		return mock.patch.dict("wn.setup.EDITIONS", {"IoT Enterprise LTSC": small_iso})

	def test_cached_microsoft_iso_does_not_count_for_the_pinned_iso(self):
		downloads_dir = self.write_verified_download("Win11_Arm64.iso", "windows_iso", 50)
		with self.space_constants(), self.small_ltsc_iso():
			self.assert_space_needed(30 + 40 + 940 + 30, edition="IoT Enterprise LTSC", downloads_dir=downloads_dir)

	def test_cached_pinned_iso_does_not_count_for_the_microsoft_iso(self):
		downloads_dir = self.write_verified_download("ltsc.iso", IOT_ENTERPRISE_LTSC_ISO.role, 50)
		with self.space_constants():
			self.assert_space_needed(60 + 40 + 940 + 60, downloads_dir=downloads_dir)

	def test_cached_pinned_iso_counts_for_its_own_edition(self):
		downloads_dir = self.write_verified_download("ltsc.iso", IOT_ENTERPRISE_LTSC_ISO.role, 30)
		with self.space_constants(), self.small_ltsc_iso():
			self.assert_space_needed(40 + 940 + 30, edition="IoT Enterprise LTSC", downloads_dir=downloads_dir)

	def test_cached_windows_isos_do_not_count_with_iso_option(self):
		self.write_verified_download("Win11_Arm64.iso", "windows_iso", 50)
		downloads_dir = self.write_verified_download("guest-tools.iso", "guest_tools_iso", 10)
		with self.space_constants():
			self.assert_space_needed(40 - 10 + 940 + len(b"windows"), iso=self.windows_iso, downloads_dir=downloads_dir)

	def test_existing_bundle(self):
		os.makedirs(os.path.join(self.bundle_dir, "Windows.utm"))
		with self.assertRaises(SetupError):
			self.installer().run()

	def test_timeout(self):
		self.backend.ip_after = INSTALL_TIMEOUT_SECONDS * 2
		with self.assertRaises(SetupError) as context:
			self.installer().run()
		self.assertIn("did not finish", str(context.exception))

	def test_vm_stops_during_setup(self):
		original_ip = self.backend.ip

		def stop_then_ip():
			self.backend.state = "stopped"
			return original_ip()
		self.backend.ip = stop_then_ip
		with self.assertRaises(SetupError) as context:
			self.installer().run()
		self.assertIn("stopped", str(context.exception))

	def test_bundle_removed_when_payload_fails(self):
		def broken_payload(*arguments, **keywords):
			raise OSError("disk full")
		installer = self.installer()
		installer.build_payload = broken_payload
		with self.assertRaises(SetupError):
			installer.run()
		self.assertFalse(os.path.exists(os.path.join(self.bundle_dir, "Windows.utm")))


class CloneFileTests(unittest.TestCase):
	def setUp(self):
		self.directory = short_temporary_directory()
		self.addCleanup(self.directory.cleanup)
		self.source = os.path.join(self.directory.name, "source.iso")
		self.destination = os.path.join(self.directory.name, "copy.iso")
		with open(self.source, "wb") as source:
			source.write(b"windows")

	def test_clones_with_cp(self):
		commands = []

		def run(command, **kwargs):
			commands.append(command)
			return mock.Mock(returncode=0)
		clone_file(self.source, self.destination, run=run)
		self.assertEqual(commands, [["cp", "-c", self.source, self.destination]])
		self.assertFalse(os.path.exists(self.destination))

	def test_copies_when_cp_fails(self):
		clone_file(self.source, self.destination, run=lambda command, **kwargs: mock.Mock(returncode=1))
		with open(self.destination, "rb") as copy:
			self.assertEqual(copy.read(), b"windows")

	def test_real_clone(self):
		clone_file(self.source, self.destination)
		with open(self.destination, "rb") as copy:
			self.assertEqual(copy.read(), b"windows")


class RestartUTMTests(unittest.TestCase):
	def test_kills_by_pid_then_opens(self):
		commands = []
		alive = {"checks": 2}

		def run(command, **kwargs):
			commands.append(command)
			result = mock.Mock(stdout="", returncode=0)
			if command[0] == "pgrep":
				result.stdout = "4242\n"
			if command[:2] == ["kill", "-0"]:
				alive["checks"] -= 1
				result.returncode = 0 if alive["checks"] > 0 else 1
			return result
		clock = FakeClock(1000.0)
		restart_utm(run=run, sleep=clock.sleep, clock=clock)
		self.assertEqual(commands[0], ["pgrep", "-x", "UTM"])
		self.assertEqual(commands[1], ["kill", "4242"])
		self.assertEqual(commands[-1], ["open", "-g", "/Applications/UTM.app"])

	def test_opens_when_not_running(self):
		commands = []

		def run(command, **kwargs):
			commands.append(command)
			return mock.Mock(stdout="", returncode=1 if command[0] == "pgrep" else 0)
		restart_utm(run=run)
		self.assertEqual(commands, [["pgrep", "-x", "UTM"], ["open", "-g", "/Applications/UTM.app"]])

	def test_quit_reports_a_utm_that_does_not_quit(self):
		def run(command, **kwargs):
			return mock.Mock(stdout="4242\n" if command[0] == "pgrep" else "", returncode=0)
		clock = FakeClock(1000.0)
		with self.assertRaises(SetupError) as context:
			quit_utm(run=run, sleep=clock.sleep, clock=clock)
		self.assertIn("Quit it and run the command again", str(context.exception))

	def test_open_reports_a_failure_as_a_wn_error(self):
		def run(command, **kwargs):
			raise subprocess.CalledProcessError(1, command)
		with self.assertRaises(SetupError) as context:
			open_utm(run=run)
		self.assertIn("cannot open UTM", str(context.exception))

	def test_wait_reports_a_vm_that_utm_does_not_list(self):
		clock = FakeClock(1000.0)
		with self.assertRaises(SetupError) as context:
			wait_for_vm(FakeBackend(in_utm=False), "Work", sleep=clock.sleep, clock=clock)
		self.assertIn("UTM did not list the VM 'Work'", str(context.exception))


class KeepAwakeTests(unittest.TestCase):
	def test_caffeinate_runs_until_the_block_ends(self):
		popen = mock.Mock()
		with keep_awake(popen=popen):
			popen.assert_called_once_with(["caffeinate", "-i", "-w", str(os.getpid())])
			popen.return_value.terminate.assert_not_called()
		self.assertEqual(popen.return_value.mock_calls, [mock.call.terminate(), mock.call.wait()])


if __name__ == "__main__":
	unittest.main()
