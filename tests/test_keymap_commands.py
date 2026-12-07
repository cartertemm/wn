import io
import json
import os
import unittest
from unittest import mock

from fakes import pin_wn_command, short_temporary_directory, write_one_vm_config
from wn.agent import launch_agent_path
from wn.appbundle import keymap_executable_path
from wn.cli import main

NUM_LOCK_NOTE = "Keep Num Lock off in Windows, or this key types a digit."
INSTALL_HINT = "Run wn agent --install so the key map works in the UTM window."


def setUpModule():
	pin_wn_command()


class KeymapCommandTests(unittest.TestCase):
	def setUp(self):
		self.home = short_temporary_directory()
		self.addCleanup(self.home.cleanup)
		patcher = mock.patch.dict(os.environ, {"HOME": self.home.name})
		patcher.start()
		self.addCleanup(patcher.stop)
		agent_patcher = mock.patch("wn.keymap_commands.start_stopped_agent")
		self.start_agent = agent_patcher.start()
		self.addCleanup(agent_patcher.stop)
		self.write_keymap({})

	def write_keymap(self, keymap):
		if keymap:
			write_one_vm_config(self.home.name, keymap=keymap)
		else:
			write_one_vm_config(self.home.name)

	def read_config(self):
		with open(os.path.join(self.home.name, ".config", "wn", "config.json")) as config_file:
			return json.load(config_file)

	def run_cli(self, *argv):
		stdout = io.StringIO()
		stderr = io.StringIO()
		exit_code = main(["keymap"] + list(argv), stdout=stdout, stderr=stderr)
		return exit_code, stdout.getvalue(), stderr.getvalue()

	def install_agent_file(self, helper=True):
		os.makedirs(os.path.dirname(launch_agent_path()))
		open(launch_agent_path(), "w").close()
		if helper:
			os.makedirs(os.path.dirname(keymap_executable_path()))
			open(keymap_executable_path(), "w").close()

	def test_no_subcommand_prints_help(self):
		exit_code, stdout, _ = self.run_cli()
		self.assertEqual(exit_code, 0)
		for action in ("list", "set", "unset"):
			self.assertIn(action, stdout)

	def test_keys_lists_modifiers_first_with_aliases(self):
		exit_code, stdout, _ = self.run_cli("keys")
		self.assertEqual(exit_code, 0)
		self.assertEqual(stdout.splitlines()[:8], [
			"ctrl (control, lctrl)",
			"ctrl_r (rctrl)",
			"shift (lshift)",
			"shift_r (rshift)",
			"alt (option, lalt)",
			"alt_r (ralt, altgr)",
			"meta_l (win, meta, cmd, super)",
			"meta_r (rwin)",
		])

	def test_keys_lists_other_keys_without_letters_or_digits(self):
		_, stdout, _ = self.run_cli("keys")
		lines = stdout.splitlines()
		self.assertIn("caps_lock (capslock)", lines)
		self.assertIn("kp_0", lines)
		self.assertFalse([line for line in lines if len(line) == 1 and line.isalnum()])
		self.assertEqual(lines[-1], "Any letter or number")

	def test_list_empty(self):
		exit_code, stdout, _ = self.run_cli("list")
		self.assertEqual(exit_code, 0)
		self.assertEqual(stdout, "No key mappings\n")

	def test_list_sorts_by_source(self):
		self.write_keymap({"f1": "esc", "caps_lock": "kp_0"})
		_, stdout, _ = self.run_cli("list")
		self.assertEqual(stdout, "caps_lock -> kp_0\nf1 -> esc\n")

	def test_list_skips_a_bad_entry_and_names_it(self):
		self.write_keymap({"f1": "esc", "capslock": "kp_0"})
		exit_code, stdout, stderr = self.run_cli("list")
		self.assertEqual(exit_code, 0, stderr)
		self.assertIn("Ignoring a bad entry: ", stdout)
		self.assertIn("use the key name 'caps_lock' in place of 'capslock'", stdout)
		self.assertTrue(stdout.endswith("f1 -> esc\n"), stdout)

	def test_set_drops_a_bad_entry(self):
		self.write_keymap({"f1": "esc", "capslock": "kp_0"})
		exit_code, _, stderr = self.run_cli("set", "capslock", "kp_0")
		self.assertEqual(exit_code, 0, stderr)
		self.assertEqual(self.read_config()["keymap"], {"f1": "esc", "caps_lock": "kp_0"})

	def test_set_saves_canonical_names(self):
		self.write_keymap({"f1": "esc"})
		exit_code, stdout, stderr = self.run_cli("set", "capslock", "kp_0")
		self.assertEqual(exit_code, 0, stderr)
		self.assertEqual(self.read_config()["keymap"], {"f1": "esc", "caps_lock": "kp_0"})
		self.assertEqual(self.read_config()["default_vm"], "Windows")
		self.assertIn("caps_lock -> kp_0\n", stdout)
		self.assertIn(NUM_LOCK_NOTE, stdout)

	def test_set_without_keypad_target_has_no_num_lock_note(self):
		_, stdout, _ = self.run_cli("set", "f1", "esc")
		self.assertNotIn(NUM_LOCK_NOTE, stdout)
		self.assertNotIn("UTM drops", stdout)

	def test_set_warns_when_utm_drops_the_target(self):
		_, stdout, _ = self.run_cli("set", "f1", "insert")
		self.assertIn("UTM drops insert. The mapping works only in wn grab.", stdout)

	def test_set_unknown_name_keeps_config(self):
		before = self.read_config()
		exit_code, _, stderr = self.run_cli("set", "capslok", "kp_0")
		self.assertEqual(exit_code, 1)
		self.assertIn("unknown key name 'capslok'", stderr)
		self.assertIn("caps_lock", stderr)
		self.assertEqual(self.read_config(), before)
		self.start_agent.assert_not_called()

	def test_unset_accepts_alias(self):
		self.write_keymap({"f1": "esc", "caps_lock": "kp_0"})
		exit_code, _, stderr = self.run_cli("unset", "capslock")
		self.assertEqual(exit_code, 0, stderr)
		self.assertEqual(self.read_config()["keymap"], {"f1": "esc"})

	def test_unset_last_mapping_removes_setting(self):
		self.write_keymap({"caps_lock": "kp_0"})
		self.run_cli("unset", "caps_lock")
		self.assertNotIn("keymap", self.read_config())

	def test_unset_missing_mapping_is_an_error(self):
		self.write_keymap({"f1": "esc"})
		exit_code, _, stderr = self.run_cli("unset", "caps_lock")
		self.assertEqual(exit_code, 1)
		self.assertIn("caps_lock is not in the key map", stderr)
		self.assertEqual(self.read_config()["keymap"], {"f1": "esc"})
		self.start_agent.assert_not_called()

	def test_installed_agent_is_started(self):
		self.install_agent_file()
		_, stdout, _ = self.run_cli("set", "f1", "esc")
		self.start_agent.assert_called_once()
		self.assertNotIn(INSTALL_HINT, stdout)

	def test_missing_agent_prints_install_hint(self):
		_, stdout, _ = self.run_cli("set", "f1", "esc")
		self.start_agent.assert_not_called()
		self.assertIn(INSTALL_HINT, stdout)

	def test_agent_without_keymap_helper_prints_install_hint(self):
		self.install_agent_file(helper=False)
		_, stdout, _ = self.run_cli("set", "f1", "esc")
		self.start_agent.assert_called_once()
		self.assertIn(INSTALL_HINT, stdout)

	def test_unset_starts_installed_agent(self):
		self.write_keymap({"f1": "esc"})
		self.install_agent_file()
		self.run_cli("unset", "f1")
		self.start_agent.assert_called_once()
