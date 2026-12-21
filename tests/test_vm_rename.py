import dataclasses
import io
import json
import os
import plistlib
import shutil
import unicodedata
import unittest
from unittest import mock

from fakes import FakeBackend, pin_wn_command, share_item, short_temporary_directory, write_config
from wn.clipboard import secret_path
from wn.config import ConfigError, config_path, load_config
from wn.errors import WnError
from wn.share_sftp import share_paths
from wn.utm_config import build_config, camera_socket_file, config_plist_bytes, default_battery_file, qmp_socket_file
from wn.vm_rename import RenameError, RenameStep, bundle_path, check_rename, exists_exactly, plan_rename, run_rename

MAC_ADDRESS = "42:9C:1E:00:00:01"


def touch(path, text=""):
	os.makedirs(os.path.dirname(path), exist_ok=True)
	with open(path, "w") as handle:
		handle.write(text)


def read(path):
	with open(path) as handle:
		return handle.read()


def fail():
	raise OSError("disk full")


def setUpModule():
	pin_wn_command()


class RenameTestCase(unittest.TestCase):
	def setUp(self):
		self.home = short_temporary_directory()
		self.addCleanup(self.home.cleanup)
		patcher = mock.patch.dict(os.environ, {"HOME": self.home.name})
		patcher.start()
		self.addCleanup(patcher.stop)
		self.utm = mock.Mock()
		for name in ("quit_utm", "open_utm", "wait_for_vm"):
			utm_patcher = mock.patch("wn.vm_rename." + name, getattr(self.utm, name))
			utm_patcher.start()
			self.addCleanup(utm_patcher.stop)

	def write_bundle(self, name, battery=True):
		bundle = bundle_path(name)
		os.makedirs(os.path.join(bundle, "Data"), exist_ok=True)
		config = build_config({"name": name, "mac_address": MAC_ADDRESS, "battery": battery, "battery_file": default_battery_file(name)})
		with open(os.path.join(bundle, "config.plist"), "wb") as plist_file:
			plist_file.write(config_plist_bytes(config))

	def bundle_vm_name(self, name):
		with open(os.path.join(bundle_path(name), "config.plist"), "rb") as plist_file:
			return plistlib.load(plist_file)["Information"]["Name"]

	def set_bundle_vm_name(self, bundle_name, vm_name):
		path = os.path.join(bundle_path(bundle_name), "config.plist")
		with open(path, "rb") as plist_file:
			config = plistlib.load(plist_file)
		config["Information"]["Name"] = vm_name
		with open(path, "wb") as plist_file:
			plistlib.dump(config, plist_file)

	def config_values(self):
		return json.loads(read(config_path()))

	def plan(self, old, new):
		return plan_rename(old, new, load_config().vm(old), FakeBackend(name=new))

	def run_steps(self, steps, old, new):
		output = io.StringIO()
		errors = io.StringIO()
		return run_rename(steps, old, new, output, errors), output.getvalue(), errors.getvalue()

	def rename(self, old, new):
		return self.run_steps(self.plan(old, new), old, new)


class CheckRenameTests(RenameTestCase):
	def setUp(self):
		super().setUp()
		write_config(self.home.name, {"default_vm": "Windows", "vms": {"Windows": {}, "Lab": {}}})
		self.write_bundle("Windows")
		self.machines = [("U1", "stopped", "Windows"), ("U2", "stopped", "Lab")]

	def check(self, old="Windows", new="Work"):
		check_rename(old, new, load_config(), self.machines)

	def assert_refused(self, text, **names):
		with self.assertRaises(RenameError) as context:
			self.check(**names)
		self.assertIn(text, str(context.exception))

	def test_accepts_a_good_rename(self):
		self.check()

	def test_refuses_a_bad_new_name(self):
		for new in ("", "a/b", "-x", "a,b", "Work-session"):
			with self.subTest(new=new):
				with self.assertRaises(WnError):
					self.check(new=new)

	def test_refuses_a_name_in_the_config(self):
		self.assert_refused("already has a VM named 'Lab'", new="Lab")

	def test_refuses_a_name_that_differs_from_another_vm_only_in_case(self):
		with self.assertRaises(ConfigError):
			self.check(new="lab")

	def test_allows_a_change_in_letter_case(self):
		touch(secret_path("Windows"), "token")
		self.check(new="windows")

	def test_refuses_an_unknown_vm(self):
		self.assert_refused("no VM named 'Nope'", old="Nope")

	def test_refuses_the_same_name(self):
		self.assert_refused("already named", new="Windows")

	def test_refuses_a_missing_bundle(self):
		self.assert_refused(bundle_path("Lab"), old="Lab")

	def test_refuses_a_vm_utm_does_not_list(self):
		self.machines = [("U2", "stopped", "Lab")]
		self.assert_refused("UTM has no VM named 'Windows'")

	def test_refuses_a_name_utm_already_has(self):
		self.machines.append(("U3", "stopped", "Work"))
		self.assert_refused("UTM already has a VM named 'Work'")

	def test_refuses_a_bundle_folder_that_utm_does_not_list(self):
		os.makedirs(bundle_path("Work"))
		self.assert_refused("{} already exists".format(bundle_path("Work")))

	def test_refuses_leftover_files_of_the_new_name(self):
		touch(secret_path("Work"), "old token")
		self.assert_refused("delete Work")

	def test_refuses_while_any_vm_runs(self):
		self.machines[1] = ("U2", "started", "Lab")
		self.assert_refused("Running: Lab")

	def test_refuses_a_new_name_with_a_space_for_the_default_battery_file(self):
		with self.assertRaises(WnError):
			self.check(new="My VM")

	def test_the_bundle_decides_if_a_space_is_allowed(self):
		write_config(self.home.name, {"vms": {"Windows": {"battery_sync": False}}})
		with self.assertRaises(WnError):
			self.check(new="My VM")
		write_config(self.home.name, {"vms": {"Windows": {}}})
		self.write_bundle("Windows", battery=False)
		self.check(new="My VM")

	def test_refuses_a_vm_that_is_not_a_qemu_vm(self):
		with open(os.path.join(bundle_path("Windows"), "config.plist"), "wb") as plist_file:
			plistlib.dump({"Backend": "Apple", "Information": {"Name": "Windows"}}, plist_file)
		with self.assertRaisesRegex(WnError, "is not a UTM QEMU configuration"):
			self.check()

	def test_refuses_shares_left_from_an_earlier_vm(self):
		write_config(self.home.name, {"vms": {"Windows": {}}, "shares": [share_item(name="Private", vm="Work")]})
		self.assert_refused("Private")

	def test_refuses_a_battery_file_that_another_vm_uses(self):
		for name in ("Windows", "Work"):
			with self.subTest(name=name):
				write_config(self.home.name, {"vms": {"Windows": {}, "Lab": {"battery_file": default_battery_file(name)}}})
				self.assert_refused("battery_file setting of Lab")

	def test_finds_a_bundle_with_a_decomposed_accent(self):
		name = unicodedata.normalize("NFC", "Caf\u00e9")
		write_config(self.home.name, {"vms": {name: {}}})
		self.write_bundle(unicodedata.normalize("NFD", name))
		self.machines = [("U1", "stopped", name)]
		self.check(old=name)

	def test_a_rename_in_utm_is_accepted_when_no_file_has_the_new_name(self):
		os.rename(bundle_path("Windows"), bundle_path("Work"))
		self.machines = [("U1", "stopped", "Work")]
		touch(secret_path("Windows"), "good token")
		self.check()

	def test_a_rename_in_utm_is_refused_when_a_file_has_the_new_name(self):
		os.rename(bundle_path("Windows"), bundle_path("Work"))
		self.machines = [("U1", "stopped", "Work")]
		touch(secret_path("Windows"), "good token")
		touch(secret_path("Work"), "stale token")
		with self.assertRaises(RenameError) as context:
			self.check()
		self.assertIn(secret_path("Work"), str(context.exception))
		self.assertNotIn("delete", str(context.exception))

	def test_allows_a_space_with_a_custom_battery_file(self):
		write_config(self.home.name, {"vms": {"Windows": {"battery_file": "/tmp/battery.bin"}}})
		self.check(new="My VM")

	def test_refuses_a_qmp_socket_setting_with_the_old_name(self):
		write_config(self.home.name, {"vms": {"Windows": {"qmp_socket": qmp_socket_file("Windows")}}})
		self.assert_refused("qmp_socket")

	def test_allows_another_qmp_socket_setting(self):
		write_config(self.home.name, {"vms": {"Windows": {"qmp_socket": "/tmp/other.qmp"}}})
		self.check()

	def test_reports_a_folder_that_macos_blocks(self):
		with mock.patch("wn.vm_rename.os.listdir", side_effect=PermissionError("Operation not permitted")):
			self.assert_refused("Operation not permitted")

	def test_a_resumed_run_accepts_either_name_in_utm(self):
		os.rename(bundle_path("Windows"), bundle_path("Work"))
		for name in ("Windows", "Work"):
			with self.subTest(name=name):
				self.machines = [("U1", "stopped", name)]
				self.check()

	def test_refuses_another_vm_that_has_the_new_name(self):
		shutil.rmtree(bundle_path("Windows"))
		self.write_bundle("Work")
		for machines in ([("U3", "stopped", "Work")], [("U1", "stopped", "Windows")], []):
			with self.subTest(machines=machines):
				self.machines = machines
				self.assert_refused("looks like a different VM")

	def test_a_rename_in_utm_that_changed_the_name_in_the_bundle_is_accepted(self):
		os.rename(bundle_path("Windows"), bundle_path("Work"))
		self.set_bundle_vm_name("Work", "Work")
		self.machines = [("U1", "stopped", "Work")]
		self.check()

	def test_refuses_two_vms_that_look_like_a_resumed_run(self):
		os.rename(bundle_path("Windows"), bundle_path("Work"))
		self.machines = [("U1", "stopped", "Windows"), ("U3", "stopped", "Work")]
		self.assert_refused(bundle_path("Windows"))


class PlanRenameTests(RenameTestCase):
	def setUp(self):
		super().setUp()
		self.reset()

	def reset(self):
		write_config(self.home.name, {"default_vm": "Windows", "vms": {"Windows": {}}, "shares": [share_item()]})
		self.write_bundle("Windows")
		paths = share_paths()
		self.files = {
			secret_path("Windows"): secret_path("Work"),
			paths.client_key("Windows"): paths.client_key("Work"),
			paths.client_public_key("Windows"): paths.client_public_key("Work"),
			default_battery_file("Windows"): default_battery_file("Work"),
		}
		self.sockets = [qmp_socket_file("Windows"), qmp_socket_file("Windows", session=True), camera_socket_file("Windows")]
		for path in list(self.files) + self.sockets:
			touch(path, path)

	def remove_new_files(self):
		for path in list(self.files.values()) + [os.path.join(bundle_path("Work"), "config.plist")]:
			os.remove(path)
		os.rmdir(os.path.join(bundle_path("Work"), "Data"))
		os.rmdir(bundle_path("Work"))

	def assert_renamed(self):
		for source, destination in self.files.items():
			self.assertFalse(os.path.exists(source))
			self.assertEqual(read(destination), source)
		for socket in self.sockets:
			self.assertFalse(os.path.exists(socket))
		self.assertFalse(os.path.exists(bundle_path("Windows")))
		self.assertEqual(self.bundle_vm_name("Work"), "Work")
		self.assertEqual(sorted(os.listdir(bundle_path("Work"))), ["Data", "config.plist"])
		values = self.config_values()
		self.assertEqual(values["default_vm"], "Work")
		self.assertEqual(list(values["vms"]), ["Work"])
		self.assertEqual(values["shares"][0]["vm"], "Work")

	def test_moves_every_file_and_updates_the_config(self):
		exit_code, output, errors = self.rename("Windows", "Work")
		self.assertEqual(exit_code, 0, errors)
		self.assert_renamed()
		self.assertEqual([call[0] for call in self.utm.method_calls], ["quit_utm", "open_utm", "wait_for_vm"])
		self.assertTrue(output.startswith("Quit UTM\nMoved {} to {}\n".format(bundle_path("Windows"), bundle_path("Work"))))
		self.assertTrue(output.endswith("Renamed Windows to Work in {}\n".format(config_path())))

	def test_utm_is_closed_while_the_bundle_changes_and_the_config_changes_last(self):
		def check_nothing_changed():
			self.assertEqual(self.bundle_vm_name("Windows"), "Windows")

		def check_only_the_config_is_left():
			self.assertEqual(self.bundle_vm_name("Work"), "Work")
			self.assertEqual(list(self.config_values()["vms"]), ["Windows"])
		self.utm.quit_utm.side_effect = check_nothing_changed
		self.utm.open_utm.side_effect = check_only_the_config_is_left
		self.assertEqual(self.rename("Windows", "Work")[0], 0)

	def test_a_failure_at_any_step_can_run_again_and_finish(self):
		for index, step in enumerate(self.plan("Windows", "Work")):
			with self.subTest(step=step.label):
				steps = self.plan("Windows", "Work")
				steps[index] = dataclasses.replace(steps[index], run=fail)
				exit_code, _, errors = self.run_steps(steps, "Windows", "Work")
				self.assertEqual(exit_code, 1)
				self.assertIn("run wn rename Windows Work again", errors)
				moved = exists_exactly(bundle_path("Work"))
				for name in ("Windows", "Work") if moved else ("Windows",):
					check_rename("Windows", "Work", load_config(), [("U1", "stopped", name)])
				exit_code, _, errors = self.rename("Windows", "Work")
				self.assertEqual(exit_code, 0, errors)
				self.assert_renamed()
			self.remove_new_files()
			self.reset()

	def test_a_resumed_run_keeps_the_keys_it_already_moved(self):
		steps = self.plan("Windows", "Work")
		steps[-1] = dataclasses.replace(steps[-1], run=fail)
		self.run_steps(steps, "Windows", "Work")
		paths = share_paths()
		touch(paths.client_key("Windows"), "made by the agent")
		touch(paths.client_public_key("Windows"), "made by the agent")
		check_rename("Windows", "Work", load_config(), [("U1", "stopped", "Work")])
		self.assertEqual(self.rename("Windows", "Work")[0], 0)
		self.assert_renamed()

	def test_the_public_share_key_moves_before_the_private_key(self):
		labels = "\n".join(step.label for step in self.plan("Windows", "Work"))
		paths = share_paths()
		self.assertLess(labels.index("Moved {} ".format(paths.client_public_key("Windows"))), labels.index("Moved {} ".format(paths.client_key("Windows"))))

	def test_a_custom_battery_file_stays(self):
		write_config(self.home.name, {"vms": {"Windows": {"battery_file": default_battery_file("Windows")}}})
		self.assertEqual(self.rename("Windows", "Work")[0], 0)
		self.assertTrue(os.path.exists(default_battery_file("Windows")))
		self.assertFalse(os.path.exists(default_battery_file("Work")))

	def test_a_failure_after_a_rename_in_utm_can_run_again_and_finish(self):
		os.rename(bundle_path("Windows"), bundle_path("Work"))
		steps = self.plan("Windows", "Work")
		steps[-1] = dataclasses.replace(steps[-1], run=fail)
		self.assertEqual(self.run_steps(steps, "Windows", "Work")[0], 1)
		check_rename("Windows", "Work", load_config(), [("U1", "stopped", "Work")])
		self.assertEqual(self.rename("Windows", "Work")[0], 0)
		self.assert_renamed()

	def test_an_empty_battery_file_setting_means_the_default_file(self):
		write_config(self.home.name, {"default_vm": "Windows", "vms": {"Windows": {"battery_file": ""}}, "shares": [share_item()]})
		self.assertEqual(self.rename("Windows", "Work")[0], 0)
		self.assert_renamed()
		with open(os.path.join(bundle_path("Work"), "config.plist"), "rb") as plist_file:
			self.assertIn("mem-path=wn-battery-Work.bin,", " ".join(plistlib.load(plist_file)["QEMU"]["AdditionalArguments"]))

	def test_a_change_in_letter_case(self):
		exit_code, _, errors = self.rename("Windows", "windows")
		self.assertEqual(exit_code, 0, errors)
		self.assertTrue(exists_exactly(bundle_path("windows")))
		self.assertTrue(exists_exactly(secret_path("windows")))
		self.assertEqual(self.bundle_vm_name("windows"), "windows")
		self.assertEqual(list(self.config_values()["vms"]), ["windows"])


class RunRenameTests(unittest.TestCase):
	def test_stops_at_the_first_failure(self):
		calls = []
		steps = [RenameStep("first", lambda: calls.append(1)), RenameStep("second", fail), RenameStep("third", lambda: calls.append(3))]
		output = io.StringIO()
		errors = io.StringIO()
		self.assertEqual(run_rename(steps, "a b", "c", output, errors), 1)
		self.assertEqual(calls, [1])
		self.assertEqual(output.getvalue(), "first\n")
		self.assertEqual(errors.getvalue(), "wn: error: disk full\nwn: error: fix the error above, then run wn rename 'a b' c again\n")
