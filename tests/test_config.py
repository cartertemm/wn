import json
import os
import tempfile
import unittest
from unittest import mock

from fakes import pin_wn_command
from wn.config import (
	NO_VMS_MESSAGE,
	REMOVE_SETTING,
	Config,
	ConfigError,
	VMResolutionError,
	VMSettings,
	agent_has_work,
	check_vm_name,
	config_path,
	load_config,
	load_config_skipping_bad_entries,
	remove_vm_settings,
	rename_vm_settings,
	resolve_vm_name,
	set_default_vm,
	update_config_file,
	update_vm_settings,
	vm_hint,
)
from wn.shares import MAC_TO_VM, Share


SHARE_PORT = 47321
BAD_PORT = 1


def setUpModule():
	pin_wn_command()


def make_share(port=SHARE_PORT):
	return Share(name="docs", vm="Windows", direction=MAC_TO_VM, mac_path="/Users/you/Documents", vm_path="C:\\Users\\you\\Mac", read_only=False, port=port)


class ConfigTests(unittest.TestCase):
	def setUp(self):
		self.home = tempfile.TemporaryDirectory()
		patcher = mock.patch.dict(os.environ, {"HOME": self.home.name})
		patcher.start()
		self.addCleanup(patcher.stop)
		self.addCleanup(self.home.cleanup)

	def write_config(self, content):
		path = os.path.join(self.home.name, ".config", "wn", "config.json")
		os.makedirs(os.path.dirname(path), exist_ok=True)
		with open(path, "w") as config_file:
			config_file.write(content)

	def test_path_is_under_home(self):
		self.assertEqual(config_path(), os.path.join(self.home.name, ".config", "wn", "config.json"))

	def test_missing_file_gives_defaults(self):
		self.assertEqual(load_config(), Config())

	def test_values_are_loaded(self):
		self.write_config(json.dumps({
			"backend": "qemu",
			"key_delay_ms": 35,
			"default_vm": "Win11",
			"vms": {"Win11": {"qmp_socket": "~/vm/qmp.sock"}},
		}))
		config = load_config()
		self.assertEqual(config.default_vm, "Win11")
		self.assertEqual(config.backend, "qemu")
		self.assertEqual(config.vm("Win11").qmp_socket, os.path.join(self.home.name, "vm", "qmp.sock"))
		self.assertEqual(config.key_delay_ms, 35)

	def test_partial_file_keeps_other_defaults(self):
		self.write_config(json.dumps({"backend": "utm"}))
		self.assertEqual(load_config().key_delay_ms, Config().key_delay_ms)

	def test_invalid_json(self):
		self.write_config("{not json")
		with self.assertRaises(ConfigError) as context:
			load_config()
		self.assertIn("config.json", str(context.exception))

	def test_unknown_key(self):
		self.write_config(json.dumps({"vm_nmae": "typo"}))
		with self.assertRaises(ConfigError) as context:
			load_config()
		self.assertIn("vm_nmae", str(context.exception))

	def test_wrong_type(self):
		self.write_config(json.dumps({"key_delay_ms": "fast"}))
		with self.assertRaises(ConfigError) as context:
			load_config()
		self.assertIn("key_delay_ms", str(context.exception))

	def test_bool_is_not_an_int(self):
		self.write_config(json.dumps({"key_delay_ms": True}))
		with self.assertRaises(ConfigError):
			load_config()

	def test_keygrab_defaults(self):
		config = load_config()
		self.assertIsNone(config.keygrab_binary)
		self.assertIsNone(config.keygrab_keycodes)
		self.assertTrue(config.keygrab_send_repeats)

	def test_keygrab_settings_are_loaded(self):
		self.write_config(json.dumps({
			"keygrab_binary": "~/bin/wn-keygrab",
			"keygrab_keycodes": "~/keycodes.json",
			"keygrab_send_repeats": False,
		}))
		config = load_config()
		self.assertEqual(config.keygrab_binary, os.path.join(self.home.name, "bin", "wn-keygrab"))
		self.assertEqual(config.keygrab_keycodes, os.path.join(self.home.name, "keycodes.json"))
		self.assertFalse(config.keygrab_send_repeats)

	def test_send_repeats_must_be_bool(self):
		self.write_config(json.dumps({"keygrab_send_repeats": 1}))
		with self.assertRaises(ConfigError) as context:
			load_config()
		self.assertIn("keygrab_send_repeats", str(context.exception))

	def test_utm_defaults(self):
		config = load_config()
		self.assertIsNone(config.default_vm)
		self.assertEqual(config.vms, {})
		self.assertEqual(config.utmctl_path, "/Applications/UTM.app/Contents/MacOS/utmctl")

	def test_utm_settings_are_loaded(self):
		self.write_config(json.dumps({"utmctl_path": "~/bin/utmctl"}))
		config = load_config()
		self.assertEqual(config.utmctl_path, os.path.join(self.home.name, "bin", "utmctl"))

	def test_vm_settings_defaults(self):
		self.assertEqual(VMSettings(), VMSettings(camera=False, battery_sync=True, screen_size=None, battery_file=None, qmp_socket=None))
		self.assertEqual(load_config().vm("Missing"), VMSettings())

	def test_vm_settings_are_loaded(self):
		self.write_config(json.dumps({"vms": {"Work": {"camera": True, "battery_sync": False, "screen_size": "1920x1080", "battery_file": "~/wn-battery.bin", "qmp_socket": None}}}))
		self.assertEqual(load_config().vm("Work"), VMSettings(camera=True, battery_sync=False, screen_size="1920x1080", battery_file=os.path.join(self.home.name, "wn-battery.bin")))

	def test_vms_keep_the_file_order(self):
		self.write_config(json.dumps({"vms": {"Work": {}, "Home": {}, "Lab": {}}}))
		self.assertEqual(list(load_config().vms), ["Work", "Home", "Lab"])

	def test_old_qmp_port_settings_are_ignored(self):
		self.write_config(json.dumps({"vms": {"Win11": {}}, "qmp_port": 4444, "qmp_session_port": 4445}))
		config = load_config()
		self.assertEqual(list(config.vms), ["Win11"])
		self.assertFalse(hasattr(config, "qmp_port"))

	def test_utmctl_path_must_be_string(self):
		self.write_config(json.dumps({"utmctl_path": None}))
		with self.assertRaises(ConfigError) as context:
			load_config()
		self.assertIn("utmctl_path", str(context.exception))

	def test_old_vm_settings_are_unknown_settings(self):
		for key, value in (("vm_name", "Windows"), ("camera", True), ("battery_sync", False), ("screen_size", "1x1"), ("battery_file", "/b"), ("qmp_socket", "/q")):
			with self.subTest(key=key):
				self.write_config(json.dumps({key: value}))
				with self.assertRaises(ConfigError) as context:
					load_config()
				self.assertIn("unknown setting '{}'".format(key), str(context.exception))

	def test_vm_errors(self):
		cases = (
			({"vms": []}, "{path}: setting 'vms' has the wrong type"),
			({"default_vm": 3}, "{path}: setting 'default_vm' has the wrong type"),
			({"vms": {"": {}}}, "{path}: vms: the VM name '' must not be empty or contain '/'"),
			({"vms": {"a/b": {}}}, "{path}: vms: the VM name 'a/b' must not be empty or contain '/'"),
			({"vms": {"Work-session": {}}}, "{path}: vms: the VM name 'Work-session' must not end in '-session'"),
			({"vms": {"Win": {}, "win": {}}}, "{path}: vms: the VM name 'Win' differs from the VM 'win' only in letter case. VM names must differ in more than letter case"),
			({"vms": {"Work": []}}, "{path}: vms.Work must be an object"),
			({"vms": {"Work": {"cam": True}}}, "{path}: vms.Work: unknown setting 'cam'. Known settings: camera, battery_sync, clipboard, screen_size, battery_file, qmp_socket"),
			({"vms": {"Work": {"camera": "yes"}}}, "{path}: vms.Work: setting 'camera' has the wrong type"),
			({"vms": {"Work": {"battery_sync": 1}}}, "{path}: vms.Work: setting 'battery_sync' has the wrong type"),
			({"vms": {"Work": {}}, "default_vm": "Home"}, "{path}: default_vm 'Home' is not in vms"),
			({"default_vm": "Home"}, "{path}: default_vm 'Home' is not in vms"),
		)
		for values, message in cases:
			with self.subTest(values=values):
				self.write_config(json.dumps(values))
				with self.assertRaises(ConfigError) as context:
					load_config()
				self.assertEqual(str(context.exception), message.format(path=config_path()))

	def test_update_creates_the_file(self):
		update_config_file({"key_delay_ms": 30})
		with open(config_path()) as config_file:
			self.assertEqual(json.load(config_file), {"key_delay_ms": 30})

	def test_update_keeps_other_settings(self):
		self.write_config(json.dumps({"backend": "utm", "key_delay_ms": 30}))
		update_config_file({"key_delay_ms": 40})
		with open(config_path()) as config_file:
			self.assertEqual(json.load(config_file), {"backend": "utm", "key_delay_ms": 40})

	def test_update_keeps_the_old_file_when_the_write_fails(self):
		self.write_config(json.dumps({"key_delay_ms": 30}))
		with mock.patch("wn.config.json.dump", side_effect=OSError("disk full")):
			with self.assertRaises(OSError):
				update_config_file({"key_delay_ms": 40})
		with open(config_path()) as config_file:
			self.assertEqual(json.load(config_file), {"key_delay_ms": 30})
		self.assertEqual(os.listdir(os.path.dirname(config_path())), ["config.json"])

	def test_update_refuses_a_file_that_is_not_an_object(self):
		self.write_config("[]")
		with self.assertRaises(ConfigError):
			update_config_file({"key_delay_ms": 30})

	def read_file(self):
		with open(config_path()) as config_file:
			return json.load(config_file)

	def test_first_vm_becomes_the_default(self):
		update_vm_settings("Work", {"camera": True})
		self.assertEqual(self.read_file(), {"vms": {"Work": {"camera": True}}, "default_vm": "Work"})

	def test_update_vm_settings_refuses_a_bad_name(self):
		for name in ("", "a/b"):
			with self.subTest(name=name):
				with self.assertRaises(ConfigError) as context:
					update_vm_settings(name, {})
				self.assertEqual(str(context.exception), "{}: vms: the VM name '{}' must not be empty or contain '/'".format(config_path(), name))
				self.assertFalse(os.path.exists(config_path()))

	def test_update_vm_settings_refuses_a_session_name(self):
		with self.assertRaises(ConfigError) as context:
			update_vm_settings("Work-session", {})
		self.assertEqual(str(context.exception), "{}: vms: the VM name 'Work-session' must not end in '-session'".format(config_path()))
		self.assertFalse(os.path.exists(config_path()))

	def test_check_vm_name_refuses_names_that_break_commands(self):
		for name in ("-Work", "a,b", "a\nb", "a\x00b", "a\tb", "a\x7fb"):
			with self.subTest(name=name):
				with self.assertRaises(ConfigError) as context:
					check_vm_name(name)
				self.assertEqual(str(context.exception), "the VM name {!r} must not start with '-' or contain a comma or a control character".format(name))

	def test_update_vm_settings_refuses_a_name_that_differs_only_in_case(self):
		update_vm_settings("Work", {})
		with self.assertRaises(ConfigError) as context:
			update_vm_settings("WORK", {})
		self.assertEqual(str(context.exception), "{}: vms: the VM name 'WORK' differs from the VM 'Work' only in letter case. VM names must differ in more than letter case".format(config_path()))
		self.assertEqual(self.read_file(), {"vms": {"Work": {}}, "default_vm": "Work"})

	def test_second_vm_is_not_the_default(self):
		update_vm_settings("Work", {})
		update_vm_settings("Home", {"battery_sync": False})
		self.assertEqual(self.read_file(), {"vms": {"Work": {}, "Home": {"battery_sync": False}}, "default_vm": "Work"})

	def test_update_vm_settings_merges_into_the_entry(self):
		update_vm_settings("Work", {"camera": True})
		update_vm_settings("Work", {"battery_sync": False})
		self.assertEqual(self.read_file()["vms"], {"Work": {"camera": True, "battery_sync": False}})

	def test_set_default_vm(self):
		update_vm_settings("Work", {})
		update_vm_settings("Home", {})
		set_default_vm("Home")
		self.assertEqual(self.read_file()["default_vm"], "Home")

	def share_of(self, vm, name="docs", port=SHARE_PORT):
		return dict(make_share(port).to_dict(), name=name, vm=vm)

	def test_removing_the_default_with_one_vm_left_moves_the_default(self):
		self.write_config(json.dumps({"default_vm": "Work", "vms": {"Work": {}, "Home": {}}, "shares": [self.share_of("Work")]}))
		remove_vm_settings("Work")
		self.assertEqual(self.read_file(), {"default_vm": "Home", "vms": {"Home": {}}})

	def test_removing_the_default_with_two_vms_left_clears_the_default(self):
		self.write_config(json.dumps({"default_vm": "Work", "vms": {"Work": {}, "Home": {}, "Lab": {}}}))
		remove_vm_settings("Work")
		self.assertEqual(self.read_file(), {"vms": {"Home": {}, "Lab": {}}})

	def test_removing_another_vm_keeps_the_default_and_the_other_shares(self):
		work_share = self.share_of("Work", name="other", port=SHARE_PORT + 1)
		self.write_config(json.dumps({"default_vm": "Work", "vms": {"Work": {}, "Home": {}}, "shares": [self.share_of("Home"), work_share]}))
		remove_vm_settings("Home")
		self.assertEqual(self.read_file(), {"default_vm": "Work", "vms": {"Work": {}}, "shares": [work_share]})

	def test_removing_the_last_vm_keeps_an_empty_vms(self):
		self.write_config(json.dumps({"default_vm": "Work", "vms": {"Work": {}}}))
		remove_vm_settings("Work")
		self.assertEqual(self.read_file(), {"vms": {}})

	def test_renaming_keeps_the_settings_and_the_place_in_vms(self):
		self.write_config(json.dumps({"default_vm": "Home", "vms": {"Lab": {}, "Work": {"camera": True}, "Home": {}}}))
		rename_vm_settings("Work", "Office")
		values = self.read_file()
		self.assertEqual(list(values["vms"]), ["Lab", "Office", "Home"])
		self.assertEqual(values["vms"]["Office"], {"camera": True})
		self.assertEqual(values["default_vm"], "Home")

	def test_renaming_the_default_vm_moves_the_default(self):
		self.write_config(json.dumps({"default_vm": "Work", "vms": {"Work": {}}}))
		rename_vm_settings("Work", "Office")
		self.assertEqual(self.read_file(), {"default_vm": "Office", "vms": {"Office": {}}})

	def test_renaming_moves_only_the_shares_of_that_vm(self):
		home_share = self.share_of("Home", name="other", port=SHARE_PORT + 1)
		self.write_config(json.dumps({"vms": {"Work": {}, "Home": {}}, "shares": [self.share_of("Work"), home_share]}))
		rename_vm_settings("Work", "Office")
		self.assertEqual(self.read_file()["shares"], [self.share_of("Office"), home_share])

	def test_renaming_without_shares_adds_no_shares(self):
		self.write_config(json.dumps({"vms": {"Work": {}}}))
		rename_vm_settings("Work", "Office")
		self.assertNotIn("shares", self.read_file())

	def test_agent_has_work(self):
		share = Share(name="docs", vm="W", direction=MAC_TO_VM, mac_path="/Users/you/Documents", vm_path="C:\\Users\\you\\Mac", read_only=False, port=SHARE_PORT)
		quiet = VMSettings(battery_sync=False)
		self.assertFalse(agent_has_work(Config()))
		self.assertFalse(agent_has_work(Config(vms={"W": quiet})))
		self.assertTrue(agent_has_work(Config(vms={"W": VMSettings()})))
		self.assertTrue(agent_has_work(Config(vms={"W": VMSettings(battery_sync=False, camera=True)})))
		self.assertTrue(agent_has_work(Config(vms={"W": quiet}, shares=(share,))))
		self.assertFalse(agent_has_work(Config(vms={"X": quiet}, shares=(share,))))
		self.assertTrue(agent_has_work(Config(keymap={"caps_lock": "kp_0"})))

	def test_keymap_defaults_to_empty(self):
		self.assertEqual(load_config().keymap, {})

	def test_keymap_is_loaded(self):
		self.write_config(json.dumps({"keymap": {"caps_lock": "kp_0"}}))
		self.assertEqual(load_config().keymap, {"caps_lock": "kp_0"})

	def test_bad_keymap_raises_config_error(self):
		for keymap in ([], {"capslock": "kp_0"}, {"caps_lock": "nokey"}):
			with self.subTest(keymap=keymap):
				self.write_config(json.dumps({"keymap": keymap}))
				with self.assertRaisesRegex(ConfigError, "keymap"):
					load_config()

	def test_skipping_load_leaves_out_bad_keymap_entries(self):
		self.write_config(json.dumps({"vms": {"Windows": {"camera": True}}, "keymap": {"capslock": "kp_0", "f1": "esc", "f2": "nokey", "f3": 1}}))
		config, problems = load_config_skipping_bad_entries()
		self.assertEqual((config.vm("Windows").camera, config.keymap), (True, {"f1": "esc"}))
		self.assertEqual(len(problems), 3)
		for problem, text in zip(problems, ("in place of 'capslock'", "nokey", "the value for 'f3' must be a key name")):
			self.assertTrue(problem.startswith("{}: keymap: ".format(config_path())), problem)
			self.assertIn(text, problem)

	def test_skipping_load_leaves_out_a_keymap_that_is_not_an_object(self):
		self.write_config(json.dumps({"vms": {"Windows": {"camera": True}}, "keymap": []}))
		config, problems = load_config_skipping_bad_entries()
		self.assertEqual((config.vm("Windows").camera, config.keymap), (True, {}))
		self.assertEqual(problems, ["{}: setting 'keymap' has the wrong type".format(config_path())])

	def test_shares_default_to_none(self):
		self.assertEqual(load_config().shares, ())

	def test_shares_become_share_objects(self):
		share = make_share()
		self.write_config(json.dumps({"shares": [share.to_dict()]}))
		self.assertEqual(load_config().shares, (share,))

	def test_bad_share_raises_config_error_naming_the_file(self):
		self.write_config(json.dumps({"shares": [make_share(BAD_PORT).to_dict()]}))
		with self.assertRaises(ConfigError) as context:
			load_config()
		self.assertIn(config_path(), str(context.exception))
		self.assertIn("shares[0]", str(context.exception))

	def test_shares_must_be_a_list(self):
		self.write_config(json.dumps({"shares": {}}))
		with self.assertRaises(ConfigError) as context:
			load_config()
		self.assertIn("has the wrong type", str(context.exception))

	def test_written_shares_load_again(self):
		share = make_share()
		update_config_file({"shares": [share.to_dict()]})
		self.assertEqual(load_config().shares, (share,))

	def test_skipping_load_leaves_out_bad_shares_and_names_them(self):
		good = make_share()
		other = Share(name="other", vm="Windows", direction=MAC_TO_VM, mac_path="/Users/you/Other", vm_path="C:\\Users\\you\\Other", read_only=False, port=SHARE_PORT + 1)
		self.write_config(json.dumps({"default_vm": "Win", "vms": {"Win": {}}, "shares": [good.to_dict(), dict(make_share(BAD_PORT).to_dict(), name="other"), other.to_dict()]}))
		config, problems = load_config_skipping_bad_entries()
		self.assertEqual(config.default_vm, "Win")
		self.assertEqual(config.shares, (good, other))
		self.assertEqual(problems, ["{}: shares[1]: port must be a whole number from 47321 to 47420".format(config_path())])

	def test_skipping_load_leaves_out_shares_that_are_not_a_list(self):
		self.write_config(json.dumps({"vms": {"Windows": {"camera": True}}, "shares": {}}))
		config, problems = load_config_skipping_bad_entries()
		self.assertEqual((config.vm("Windows").camera, config.shares), (True, ()))
		self.assertEqual(problems, ["{}: setting 'shares' has the wrong type".format(config_path())])

	def test_skipping_load_leaves_out_bad_vms_and_their_default(self):
		for name, entry, problem in (
			("a,b", {}, "vms: the VM name 'a,b' must not start with '-' or contain a comma or a control character"),
			("Work", [], "vms.Work must be an object"),
			("Work", {"camara": True}, "vms.Work: unknown setting 'camara'. Known settings: camera, battery_sync, clipboard, screen_size, battery_file, qmp_socket"),
			("Work", {"camera": "yes"}, "vms.Work: setting 'camera' has the wrong type"),
		):
			with self.subTest(name=name, entry=entry):
				self.write_config(json.dumps({"default_vm": name, "vms": {"Windows": {"camera": True}, name: entry}}))
				config, problems = load_config_skipping_bad_entries()
				self.assertEqual((config.vms, config.default_vm), ({"Windows": VMSettings(camera=True)}, None))
				self.assertEqual(problems, ["{}: {}".format(config_path(), problem)])

	def test_skipping_load_still_checks_the_other_settings(self):
		self.write_config(json.dumps({"key_delay_ms": "fast", "shares": [make_share(BAD_PORT).to_dict()]}))
		with self.assertRaisesRegex(ConfigError, "'key_delay_ms' has the wrong type"):
			load_config_skipping_bad_entries()

	def test_skipping_load_of_a_missing_file_gives_defaults(self):
		self.assertEqual(load_config_skipping_bad_entries(), (Config(), []))

	def test_update_removes_a_setting(self):
		self.write_config(json.dumps({"key_delay_ms": 30, "shares": []}))
		update_config_file({"shares": REMOVE_SETTING, "backend": REMOVE_SETTING})
		with open(config_path()) as config_file:
			self.assertEqual(json.load(config_file), {"key_delay_ms": 30})

	def test_update_keeps_none_as_a_value(self):
		update_config_file({"default_vm": None})
		with open(config_path()) as config_file:
			self.assertEqual(json.load(config_file), {"default_vm": None})

	def test_top_level_must_be_object(self):
		self.write_config("[]")
		with self.assertRaises(ConfigError):
			load_config()


class ResolveVMNameTests(unittest.TestCase):
	def config(self, names, default=None):
		return Config(vms={name: VMSettings() for name in names}, default_vm=default)

	def test_option_then_argument_then_default_then_only_vm(self):
		config = self.config(["Windows", "Work"], default="Windows")
		self.assertEqual(resolve_vm_name(config, "Work", None, "start"), "Work")
		self.assertEqual(resolve_vm_name(config, None, "Work", "start"), "Work")
		self.assertEqual(resolve_vm_name(config, "Work", "Work", "start"), "Work")
		self.assertEqual(resolve_vm_name(config, None, None, "start"), "Windows")
		self.assertEqual(resolve_vm_name(self.config(["Work"]), None, None, "start"), "Work")

	def test_vm_hint_is_empty_for_the_vm_a_bare_command_acts_on(self):
		self.assertEqual(vm_hint(self.config(["Windows", "Work"], default="Windows"), "Windows"), "")
		self.assertEqual(vm_hint(self.config(["Work"]), "Work", option=True), "")

	def test_vm_hint_names_any_other_vm(self):
		config = self.config(["Windows", "My VM"], default="Windows")
		self.assertEqual(vm_hint(config, "My VM"), " 'My VM'")
		self.assertEqual(vm_hint(config, "My VM", option=True), " --vm 'My VM'")
		self.assertEqual(vm_hint(self.config(["Windows", "Work"]), "Work"), " Work")

	def assert_error(self, message, config, *arguments, **options):
		with self.assertRaises(VMResolutionError) as context:
			resolve_vm_name(config, *arguments, **options)
		self.assertEqual(str(context.exception), message)

	def test_errors(self):
		two = self.config(["Windows", "Work"])
		self.assert_error("--vm Work and the VM name Windows do not match. Give only one of them", two, "Work", "Windows", "start")
		self.assert_error("unknown VM 'Nope'. VMs: Windows, Work", two, "Nope", None, "start")
		self.assert_error("more than one VM and no default. Name one, such as wn ip --vm Windows, or set a default with wn default NAME. VMs: Windows, Work", two, None, None, "ip")
		self.assert_error("more than one VM and no default. Name one, such as wn ip --vm 'My VM', or set a default with wn default NAME. VMs: My VM, Work", self.config(["My VM", "Work"]), None, None, "ip")
		self.assert_error(NO_VMS_MESSAGE.format(wn="wn"), self.config([]), None, None, "start")
		self.assert_error(NO_VMS_MESSAGE.format(wn="wn"), self.config([]), "Nope", None, "start")
		self.assertEqual(NO_VMS_MESSAGE.format(wn="wn"), "wn knows no VMs. Create one with wn setup, or add a VM from UTM with wn default NAME")

	def test_no_vms_names_the_command_that_started_wn(self):
		with mock.patch("wn.invocation._command", "python3 -m wn"):
			self.assert_error("wn knows no VMs. Create one with python3 -m wn setup, or add a VM from UTM with python3 -m wn default NAME", self.config([]), None, None, "start")

	def test_an_unregistered_name_is_allowed_when_asked(self):
		self.assertEqual(resolve_vm_name(self.config([]), None, "Old", "delete", registered_only=False), "Old")


if __name__ == "__main__":
	unittest.main()
