import io
import json
import os
import unittest
from unittest import mock

from fakes import FakeBackend, pin_wn_command, share_item, short_temporary_directory, write_config, write_one_vm_config
from wn.agent import LOG_PATH, camera_pid_file_path, launch_agent_path
from wn.config import config_path, load_config
from wn.share_sftp import share_paths
from wn.shares import FIRST_PORT, SUPPORT_DIRECTORY
from wn.utm_config import camera_socket_file, default_battery_file, qmp_socket_file
from wn.downloads import DEFAULT_DOWNLOADS_DIR
from wn.vm_delete import DeleteItem, plan_cache_delete, plan_delete, plan_delete_all, run_delete

OTHER_SHARE = share_item(name="Other", vm="Other", mac_path="/Users/c/Other", vm_path="C:\\Users\\c\\Other", port=FIRST_PORT + 1)


def touch(path):
	os.makedirs(os.path.dirname(path), exist_ok=True)
	with open(path, "w"):
		pass


def setUpModule():
	pin_wn_command()


class DeleteTestCase(unittest.TestCase):
	def setUp(self):
		self.home = short_temporary_directory()
		patcher = mock.patch.dict(os.environ, {"HOME": self.home.name})
		patcher.start()
		self.addCleanup(patcher.stop)
		self.addCleanup(self.home.cleanup)
		self.backend = FakeBackend(state="stopped")

	def config_values(self):
		with open(os.path.join(self.home.name, ".config", "wn", "config.json")) as config_file:
			return json.load(config_file)

	def labels(self, name, in_utm=True):
		return [item.label for item in plan_delete(name, load_config(), self.backend, in_utm)]


class PlanDeleteTests(DeleteTestCase):
	def test_nothing_exists(self):
		self.assertEqual(self.labels("Windows", in_utm=False), [])

	def test_lists_every_item_in_removal_order(self):
		write_one_vm_config(self.home.name, shares=[share_item()])
		paths = share_paths()
		for path in (launch_agent_path(), qmp_socket_file("Windows"), qmp_socket_file("Windows", session=True), camera_socket_file("Windows"), default_battery_file("Windows"), paths.client_key("Windows"), camera_pid_file_path("Windows")):
			touch(path)
		self.assertEqual(self.labels("Windows"), [
			"the VM Windows in UTM, with its disk",
			"the QMP socket {}".format(qmp_socket_file("Windows")),
			"the session QMP socket {}".format(qmp_socket_file("Windows", session=True)),
			"the camera socket {}".format(camera_socket_file("Windows")),
			"the battery file {}".format(default_battery_file("Windows")),
			"the host keys and the log of share Projects",
			"the share client key {}".format(paths.client_key("Windows")),
			"the camera pid file {}".format(camera_pid_file_path("Windows")),
			"the wn agent launch agent, {}, and its log {}".format(launch_agent_path(), os.path.expanduser(LOG_PATH)),
			"the settings for Windows in {}".format(config_path()),
		])

	def test_the_agent_stays_while_other_vms_remain(self):
		write_config(self.home.name, {"default_vm": "Windows", "vms": {"Windows": {}, "Work": {}}})
		touch(launch_agent_path())
		self.assertEqual(self.labels("Work", in_utm=False), ["the settings for Work in {}".format(config_path())])

	def test_the_agent_stays_for_the_key_map(self):
		write_config(self.home.name, {"default_vm": "Work", "vms": {"Work": {}}, "keymap": {"caps_lock": "kp_0"}})
		touch(launch_agent_path())
		self.assertEqual(self.labels("Work", in_utm=False), ["the settings for Work in {}".format(config_path())])

	def test_other_vms_keep_their_files_and_the_shared_key_lock(self):
		write_config(self.home.name, {"default_vm": "Windows", "vms": {"Windows": {}, "Work": {}}})
		paths = share_paths()
		for path in (qmp_socket_file("Windows"), default_battery_file("Windows"), paths.client_key("Windows"), camera_pid_file_path("Windows"), paths.client_key_lock):
			touch(path)
		self.assertEqual(self.labels("Work", in_utm=False), ["the settings for Work in {}".format(config_path())])

	def test_a_vm_not_in_the_config_with_shares(self):
		write_one_vm_config(self.home.name, shares=[share_item(), OTHER_SHARE])
		touch(launch_agent_path())
		self.assertEqual(self.labels("Other", in_utm=False), [
			"the host keys and the log of share Other",
			"the settings for Other in {}".format(config_path()),
		])

	def test_uses_the_battery_file_from_the_vm_entry(self):
		battery = os.path.join(self.home.name, "custom-battery.bin")
		write_one_vm_config(self.home.name, vm={"battery_file": battery})
		touch(battery)
		self.assertIn("the battery file {}".format(battery), self.labels("Windows", in_utm=False))

	def test_a_battery_file_that_another_vm_uses_stays(self):
		battery = os.path.join(self.home.name, "shared-battery.bin")
		write_config(self.home.name, {"default_vm": "Windows", "vms": {"Windows": {"battery_file": battery}, "Work": {"battery_file": battery}}})
		touch(battery)
		self.assertEqual(self.labels("Work", in_utm=False), ["the settings for Work in {}".format(config_path())])

	def test_a_custom_qmp_socket_stays(self):
		custom = os.path.join(self.home.name, "custom.qmp")
		write_one_vm_config(self.home.name, vm={"qmp_socket": custom})
		touch(custom)
		self.assertFalse(any(custom in label for label in self.labels("Windows", in_utm=False)))

	def test_client_key_item_removes_both_files(self):
		write_one_vm_config(self.home.name)
		paths = share_paths()
		touch(paths.client_key("Windows"))
		touch(paths.client_public_key("Windows"))
		touch(paths.client_key_lock)
		items = plan_delete("Windows", load_config(), self.backend, False)
		next(item for item in items if item.label.startswith("the share client key")).remove()
		self.assertFalse(os.path.exists(paths.client_key("Windows")))
		self.assertFalse(os.path.exists(paths.client_public_key("Windows")))
		self.assertTrue(os.path.exists(paths.client_key_lock))

	def test_only_the_settings_wait_for_the_other_items(self):
		write_one_vm_config(self.home.name)
		touch(launch_agent_path())
		items = plan_delete("Windows", load_config(), self.backend, True)
		self.assertEqual([item.label for item in items if item.needs_success], ["the settings for Windows in {}".format(config_path())])


class PlanDeleteAllTests(DeleteTestCase):
	def test_lists_every_vm_then_the_agent_the_folder_and_the_config(self):
		write_config(self.home.name, {"default_vm": "Windows", "vms": {"Windows": {}, "Work": {}}})
		touch(launch_agent_path())
		touch(default_battery_file("Work"))
		os.makedirs(os.path.expanduser(SUPPORT_DIRECTORY), exist_ok=True)
		work = FakeBackend(name="Work", state="stopped")
		items = plan_delete_all(load_config(), {"Windows": (self.backend, True), "Work": (work, False)})
		self.assertEqual([item.label for item in items], [
			"the VM Windows in UTM, with its disk",
			"the battery file {}".format(default_battery_file("Work")),
			"the wn agent launch agent, {}, and its log {}".format(launch_agent_path(), os.path.expanduser(LOG_PATH)),
			"the folder {} with the download cache, the share files, and wn-agent.app".format(os.path.expanduser(SUPPORT_DIRECTORY)),
			"the config file {}".format(config_path()),
		])
		self.assertEqual([item.label for item in items if item.needs_success], ["the config file {}".format(config_path())])

	def test_a_shared_battery_file_is_listed_once(self):
		battery = os.path.join(self.home.name, "shared-battery.bin")
		write_config(self.home.name, {"default_vm": "Windows", "vms": {"Windows": {"battery_file": battery}, "Work": {"battery_file": battery}}})
		touch(battery)
		items = plan_delete_all(load_config(), {"Windows": (self.backend, False), "Work": (FakeBackend(name="Work"), False)})
		self.assertEqual([item.label for item in items], ["the battery file {}".format(battery), "the config file {}".format(config_path())])

	def test_lists_the_shares_of_vms_not_in_the_config(self):
		write_one_vm_config(self.home.name, shares=[share_item(), OTHER_SHARE])
		paths = share_paths()
		touch(paths.log_file("Other"))
		items = plan_delete_all(load_config(), {"Windows": (self.backend, False)})
		self.assertEqual([item.label for item in items], [
			"the host keys and the log of share Projects",
			"the host keys and the log of share Other",
			"the config file {}".format(config_path()),
		])
		items[1].remove()
		self.assertFalse(os.path.exists(paths.log_file("Other")))

	def test_without_vms_lists_the_agent_the_folder_and_the_config(self):
		write_config(self.home.name, {"vms": {}})
		touch(launch_agent_path())
		os.makedirs(os.path.expanduser(SUPPORT_DIRECTORY), exist_ok=True)
		self.assertEqual([item.label for item in plan_delete_all(load_config(), {})], [
			"the wn agent launch agent, {}, and its log {}".format(launch_agent_path(), os.path.expanduser(LOG_PATH)),
			"the folder {} with the download cache, the share files, and wn-agent.app".format(os.path.expanduser(SUPPORT_DIRECTORY)),
			"the config file {}".format(config_path()),
		])

	def test_folder_item_removes_the_folder(self):
		touch(os.path.join(os.path.expanduser(SUPPORT_DIRECTORY), "downloads", "file.zip"))
		plan_delete_all(load_config(), {})[-1].remove()
		self.assertFalse(os.path.exists(os.path.expanduser(SUPPORT_DIRECTORY)))

	def test_config_item_removes_the_file(self):
		write_one_vm_config(self.home.name)
		plan_delete_all(load_config(), {"Windows": (self.backend, False)})[-1].remove()
		self.assertFalse(os.path.exists(config_path()))


class PlanCacheDeleteTests(DeleteTestCase):
	def test_no_cache_lists_nothing(self):
		self.assertEqual(plan_cache_delete(), [])

	def test_cache_item_removes_the_cache_folder(self):
		cache = os.path.expanduser(DEFAULT_DOWNLOADS_DIR)
		touch(os.path.join(cache, "windows.iso"))
		items = plan_cache_delete()
		self.assertEqual([item.label for item in items], ["the download cache {}".format(cache)])
		items[0].remove()
		self.assertFalse(os.path.exists(cache))
		self.assertTrue(os.path.exists(os.path.dirname(cache)))


class ConfigUpdateTests(DeleteTestCase):
	def remove_config_item(self, name):
		plan_delete(name, load_config(), self.backend, False)[-1].remove()

	def test_the_vm_and_its_shares_go_and_other_settings_stay(self):
		write_one_vm_config(self.home.name, vm={"camera": True}, key_delay_ms=30, shares=[share_item(), OTHER_SHARE])
		self.remove_config_item("Windows")
		self.assertEqual(self.config_values(), {"key_delay_ms": 30, "vms": {}, "shares": [OTHER_SHARE]})

	def test_another_vm_keeps_the_default_vm(self):
		write_one_vm_config(self.home.name, shares=[share_item(), OTHER_SHARE])
		self.remove_config_item("Other")
		self.assertEqual(self.config_values(), {"default_vm": "Windows", "vms": {"Windows": {}}, "shares": [share_item()]})

	def test_the_default_moves_to_the_last_vm(self):
		write_config(self.home.name, {"default_vm": "Windows", "vms": {"Windows": {}, "Work": {}}})
		self.remove_config_item("Windows")
		self.assertEqual(self.config_values(), {"default_vm": "Work", "vms": {"Work": {}}})

	def test_the_default_is_cleared_when_two_vms_remain(self):
		write_config(self.home.name, {"default_vm": "Windows", "vms": {"Windows": {}, "Work": {}, "Lab": {}}})
		self.remove_config_item("Windows")
		self.assertEqual(self.config_values(), {"vms": {"Work": {}, "Lab": {}}})

	def test_share_item_removes_the_host_keys_and_the_log(self):
		write_one_vm_config(self.home.name, shares=[share_item()])
		paths = share_paths()
		touch(paths.host_key("Projects"))
		touch(paths.host_public_key("Projects"))
		touch(paths.log_file("Projects"))
		items = plan_delete("Windows", load_config(), self.backend, False)
		next(item for item in items if item.label == "the host keys and the log of share Projects").remove()
		self.assertFalse(os.path.exists(paths.host_key("Projects")))
		self.assertFalse(os.path.exists(paths.host_public_key("Projects")))
		self.assertFalse(os.path.exists(paths.log_file("Projects")))

	def test_launch_agent_item_removes_the_agent_log(self):
		write_one_vm_config(self.home.name)
		touch(launch_agent_path())
		touch(os.path.expanduser(LOG_PATH))
		with mock.patch("wn.vm_delete.uninstall_launch_agent") as uninstall:
			next(item for item in plan_delete("Windows", load_config(), self.backend, False) if item.label.startswith("the wn agent")).remove()
		uninstall.assert_called_once_with()
		self.assertFalse(os.path.exists(os.path.expanduser(LOG_PATH)))


class RunDeleteTests(unittest.TestCase):
	def run_items(self, items):
		output = io.StringIO()
		errors = io.StringIO()
		exit_code = run_delete(items, output, errors)
		return exit_code, output.getvalue(), errors.getvalue()

	def test_removes_every_item_in_order(self):
		removed = []
		items = [DeleteItem("first", lambda: removed.append("first")), DeleteItem("second", lambda: removed.append("second"))]
		exit_code, output, errors = self.run_items(items)
		self.assertEqual(exit_code, 0)
		self.assertEqual(removed, ["first", "second"])
		self.assertEqual(output, "Removed first\nRemoved second\n")
		self.assertEqual(errors, "")

	def test_a_failure_does_not_stop_the_rest(self):
		removed = []

		def fail():
			raise OSError("Permission denied")
		items = [DeleteItem("first", fail), DeleteItem("second", lambda: removed.append("second"))]
		exit_code, output, errors = self.run_items(items)
		self.assertEqual(exit_code, 1)
		self.assertEqual(removed, ["second"])
		self.assertEqual(output, "Removed second\n")
		self.assertEqual(errors, "wn: error: cannot remove first: Permission denied\nwn: error: some items were not removed. Fix the errors above, then run wn delete again\n")

	def test_an_item_that_needs_success_is_kept_after_a_failure(self):
		removed = []

		def fail():
			raise OSError("Permission denied")
		items = [DeleteItem("first", fail), DeleteItem("second", lambda: removed.append("second")), DeleteItem("settings", lambda: removed.append("settings"), needs_success=True)]
		exit_code, output, errors = self.run_items(items)
		self.assertEqual(exit_code, 1)
		self.assertEqual(removed, ["second"])
		self.assertEqual(output, "Removed second\nKept settings, so that wn delete can run again\n")
		self.assertEqual(errors, "wn: error: cannot remove first: Permission denied\nwn: error: some items were not removed. Fix the errors above, then run wn delete again\n")


if __name__ == "__main__":
	unittest.main()
