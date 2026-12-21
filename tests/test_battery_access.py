import errno
import io
import os
import subprocess
import sys
import tempfile
import unittest
from unittest import mock

from fakes import pin_wn_command
from wn import battery_access
from wn.battery_access import FILES_AND_FOLDERS, FULL_DISK_ACCESS, AccessMonitor, BatteryFix, read_state, require_utm_folders, show_dialog
from wn.battery_file import BatteryFile
from wn.battery_sync import BatteryBlockError, BatteryBlockedError, battery_reading
from wn.errors import WnError
from wn.utm_config import DEFAULT_BUNDLE_DIRECTORY, default_battery_file

BLOCKED = BatteryBlockedError("denied")
READING = battery_reading({"present": True, "percent": 51})
NO_BATTERY = battery_reading({"present": False, "percent": None, "on_ac": True})
RESET = ["/usr/bin/tccutil", "reset", "SystemPolicyAppDataDetailed", "com.wn.agent"]
OPEN = ["/usr/bin/open", FILES_AND_FOLDERS.url]
OPEN_FULL_DISK_ACCESS = ["/usr/bin/open", FULL_DISK_ACCESS.url]
NOT_PERMITTED = PermissionError(errno.EPERM, "Operation not permitted")


def setUpModule():
	pin_wn_command()


class AccessTestCase(unittest.TestCase):
	def setUp(self):
		self.home = tempfile.TemporaryDirectory()
		self.addCleanup(self.home.cleanup)
		patcher = mock.patch.dict(os.environ, {"HOME": self.home.name, "TERM_PROGRAM": "Apple_Terminal"})
		patcher.start()
		self.addCleanup(patcher.stop)
		self.use_macos(27)
		self.now = 0
		self.commands = []
		self.output = io.StringIO()
		self.on_sleep = lambda: None

	def use_macos(self, version):
		patcher = mock.patch("wn.battery_access.has_utm_switch", return_value=version >= 27)
		patcher.start()
		self.addCleanup(patcher.stop)

	def clock(self):
		return self.now

	def sleep(self, seconds):
		self.now += seconds
		self.on_sleep()

	def run_command(self, argv, **_):
		self.commands.append(argv)
		return subprocess.CompletedProcess(argv, 0, stdout="button returned:Open Settings\n", stderr="")


class MonitorTests(AccessTestCase):
	def setUp(self):
		super().setUp()
		self.dialogs = []
		self.answered = True
		self.fix_running = False
		self.monitor = self.new_monitor()

	def new_monitor(self):
		return AccessMonitor(lambda: self.fix_running, dialog=self.show_dialog, clock=self.clock, start_thread=lambda target: target())

	def show_dialog(self, still_needed):
		self.dialogs.append(still_needed)
		return self.answered

	def blocked_at(self, now, monitor=None):
		self.now = now
		(monitor or self.monitor).update(READING, {"Windows": BLOCKED})

	def test_shows_one_dialog_after_30_seconds(self):
		self.blocked_at(0)
		self.blocked_at(29)
		self.assertEqual(self.dialogs, [])
		self.blocked_at(30)
		self.blocked_at(90)
		self.assertEqual(len(self.dialogs), 1)

	def test_shows_no_second_dialog_after_the_agent_restarts(self):
		self.blocked_at(0)
		self.blocked_at(30)
		restarted = self.new_monitor()
		self.blocked_at(40, restarted)
		self.blocked_at(100, restarted)
		self.assertEqual(len(self.dialogs), 1)

	def test_shows_the_dialog_again_after_a_restart_when_the_user_did_not_answer(self):
		self.answered = False
		self.blocked_at(0)
		self.blocked_at(30)
		self.blocked_at(90)
		self.assertEqual(len(self.dialogs), 1)
		restarted = self.new_monitor()
		restarted.start()
		self.blocked_at(100, restarted)
		self.blocked_at(130, restarted)
		self.assertEqual(len(self.dialogs), 2)

	def test_shows_a_dialog_again_for_a_new_block(self):
		self.blocked_at(0)
		self.blocked_at(30)
		self.monitor.update(READING, {"Windows": None})
		self.blocked_at(100)
		self.blocked_at(130)
		self.assertEqual(len(self.dialogs), 2)

	def test_shows_no_dialog_while_the_fix_command_runs(self):
		self.fix_running = True
		self.blocked_at(0)
		self.blocked_at(60)
		self.assertEqual(self.dialogs, [])

	def test_shows_no_dialog_when_the_agent_runs_in_a_terminal(self):
		self.monitor.in_terminal = True
		self.blocked_at(0)
		self.blocked_at(60)
		self.assertEqual(self.dialogs, [])

	def test_shows_no_dialog_for_another_error(self):
		for now in (0, 60):
			self.now = now
			self.monitor.update(READING, {"Windows": BatteryBlockError("missing")})
		self.assertEqual(self.dialogs, [])
		self.assertEqual(read_state()["vms"]["Windows"], {"state": "failed", "detail": "missing"})

	def test_a_failed_battery_reading_does_not_end_the_block(self):
		self.blocked_at(0)
		self.blocked_at(30)
		self.monitor.update(None, {"Windows": WnError("pmset failed")})
		self.assertEqual(read_state()["vms"]["Windows"], {"state": "unread", "detail": "pmset failed"})
		self.blocked_at(40)
		self.blocked_at(100)
		self.assertEqual(len(self.dialogs), 1)

	def test_dialog_opens_settings_after_clearing_the_old_choice(self):
		self.assertTrue(show_dialog(lambda: True, self.run_command, self.sleep))
		self.assertEqual(self.commands[1:], [RESET, OPEN])

	def test_an_old_dialog_does_not_clear_access_that_works(self):
		self.blocked_at(0)
		self.blocked_at(30)
		still_needed = self.dialogs[0]
		self.assertTrue(still_needed())
		self.fix_running = True
		self.assertFalse(still_needed())
		self.fix_running = False
		self.monitor.update(READING, {"Windows": None})
		self.assertFalse(still_needed())
		show_dialog(still_needed, self.run_command, self.sleep)
		self.assertEqual(len(self.commands), 1)

	def test_not_now_changes_nothing(self):
		run = mock.Mock(return_value=subprocess.CompletedProcess([], 1, stdout="", stderr="execution error: User canceled. (-128)"))
		self.assertTrue(show_dialog(lambda: True, run, self.sleep))
		run.assert_called_once()

	def test_a_killed_dialog_is_not_an_answer(self):
		run = mock.Mock(return_value=subprocess.CompletedProcess([], -15, stdout="", stderr=""))
		self.assertFalse(show_dialog(lambda: True, run, self.sleep))

	def test_dialog_script_compiles(self):
		for version, step in ((27, "find wn-agent, and turn on its UTM switch."), (26, "and turn on wn-agent under Full Disk Access.")):
			self.use_macos(version)
			script = battery_access.dialog_script()
			self.assertIn(step, script)
			with self.subTest(version=version), tempfile.TemporaryDirectory() as directory:
				result = subprocess.run(["/usr/bin/osacompile", "-o", os.path.join(directory, "dialog.scpt"), "-e", script], capture_output=True, text=True)
				self.assertEqual((result.returncode, result.stderr), (0, ""))


class MacOSVersionTests(unittest.TestCase):
	def test_only_macos_27_and_later_have_the_utm_switch(self):
		for release, expected in (("24.6.0", False), ("25.2.0", False), ("27.3.0", True)):
			with self.subTest(release=release), mock.patch("wn.battery_access.os.uname", return_value=mock.Mock(release=release)):
				self.assertEqual(battery_access.has_utm_switch(), expected)


class FixLockTests(AccessTestCase):
	def test_a_killed_command_does_not_look_like_a_running_one(self):
		os.makedirs(os.path.dirname(battery_access.fix_lock_path()))
		script = "import time\nfrom wn.battery_access import fix_lock\nwith fix_lock():\n\tprint('locked', flush=True)\n\ttime.sleep(60)"
		with subprocess.Popen([sys.executable, "-c", script], stdout=subprocess.PIPE, text=True) as process:
			self.assertEqual(process.stdout.readline(), "locked\n")
			self.assertTrue(battery_access.fix_running())
			process.kill()
		self.assertFalse(battery_access.fix_running())


class FixTests(AccessTestCase):
	"""The fake agent reports ``self.error`` after each second of sleep, unless ``self.silent`` is set."""

	def setUp(self):
		super().setUp()
		self.monitor = AccessMonitor(lambda: True, clock=self.clock, now=self.clock)
		self.fix = BatteryFix(self.output, os.getpid, self.run_command, self.sleep, self.clock, self.clock)
		self.now = 1000
		self.monitor.start()
		self.vm_names = ["Windows"]
		self.error = BLOCKED
		self.reading = READING
		self.silent = False

	def sleep(self, seconds):
		super().sleep(seconds)
		if not self.silent:
			self.report()

	def report(self):
		self.monitor.update(self.reading, dict.fromkeys(self.vm_names, self.error))

	def elapsed(self):
		return self.now - 1000

	def run_fix(self, interactive=True):
		return self.fix.run(self.vm_names, interactive)

	def test_guides_the_user_until_the_battery_works(self):
		def turn_on_the_switch():
			if self.elapsed() > 20:
				self.assertTrue(battery_access.fix_running())
				self.error = None
		self.on_sleep = turn_on_the_switch
		self.assertTrue(self.run_fix())
		self.assertEqual(self.commands, [RESET, OPEN])
		self.assertTrue(self.output.getvalue().endswith("The battery works. Windows shows 51%.\n"))
		self.assertFalse(battery_access.fix_running())

	def test_shows_another_error_that_the_block_was_hiding(self):
		def unblock():
			if self.elapsed() > 5:
				self.error = BatteryBlockError("missing")
		self.on_sleep = unblock
		self.assertFalse(self.run_fix())
		self.assertLess(self.elapsed(), 60)
		self.assertTrue(self.output.getvalue().endswith("The battery of Windows does not work: missing\n"))

	def test_keeps_waiting_when_the_mac_battery_cannot_be_read(self):
		def fail_once_then_unblock():
			pmset_fails = 10 < self.elapsed() < 20
			self.reading = None if pmset_fails else READING
			self.error = WnError("pmset failed") if pmset_fails else BLOCKED
			if self.elapsed() > 30:
				self.error = None
		self.on_sleep = fail_once_then_unblock
		self.assertTrue(self.run_fix())
		self.assertGreater(self.elapsed(), 30)
		self.assertNotIn("pmset failed", self.output.getvalue())

	def test_shows_why_the_mac_battery_cannot_be_read(self):
		self.reading = None
		self.error = WnError("pmset failed")
		self.assertFalse(self.run_fix())
		self.assertTrue(self.output.getvalue().endswith("The battery of Windows does not work: pmset failed\n"))

	def test_says_that_the_mac_has_no_battery(self):
		self.reading = NO_BATTERY
		self.error = None
		self.assertTrue(self.run_fix())
		self.assertTrue(self.output.getvalue().endswith("This Mac has no battery. Windows has no battery level to show.\n"))

	def test_keeps_waiting_while_the_agent_restarts(self):
		def restart():
			self.silent = 10 < self.elapsed() < 20
			if self.silent and os.path.exists(battery_access.state_path()):
				os.remove(battery_access.state_path())
			if self.elapsed() >= 20:
				self.error = None
		self.on_sleep = restart
		self.assertTrue(self.run_fix())
		self.assertGreaterEqual(self.elapsed(), 20)

	def test_gives_up_after_10_minutes(self):
		self.assertFalse(self.run_fix())
		self.assertIn("Run wn agent fix to try again", self.output.getvalue())
		self.assertLess(self.elapsed(), 11 * 60)
		self.assertNotIn("--install", self.output.getvalue())

	def test_says_how_to_restart_the_agent_after_10_minutes_on_macos_26(self):
		self.use_macos(26)
		self.assertFalse(self.run_fix())
		self.assertIn("If wn-agent is already on under Full Disk Access, run wn agent --install to restart it. Otherwise, run wn agent fix to try again", self.output.getvalue())

	def test_guides_once_for_all_vms(self):
		def turn_on_the_switch():
			if self.elapsed() > 20:
				self.error = None
		self.vm_names = ["Windows", "Work"]
		self.on_sleep = turn_on_the_switch
		self.assertTrue(self.run_fix())
		self.assertEqual(self.commands, [RESET, OPEN])
		self.assertTrue(self.output.getvalue().endswith("The battery works. Windows shows 51%.\nThe battery works. Work shows 51%.\n"))

	def test_ctrl_c_skips_the_wait_for_the_first_report(self):
		self.on_sleep = mock.Mock(side_effect=KeyboardInterrupt)
		self.assertFalse(self.run_fix())
		self.assertEqual(self.commands, [])
		self.assertTrue(self.output.getvalue().endswith("Skipped the battery check. Run wn agent fix to check again\n"))

	def test_ctrl_c_skips_all_vms(self):
		def press_ctrl_c():
			if self.elapsed() > 10:
				raise KeyboardInterrupt
		self.vm_names = ["Windows", "Work"]
		self.on_sleep = press_ctrl_c
		self.assertFalse(self.run_fix())
		self.assertLess(self.elapsed(), 15)
		self.assertEqual(self.commands, [RESET, OPEN])
		self.assertEqual(self.output.getvalue().count("to try again"), 2)

	def test_ctrl_c_skips(self):
		def press_ctrl_c():
			if self.elapsed() > 5:
				raise KeyboardInterrupt
		self.on_sleep = press_ctrl_c
		self.assertFalse(self.run_fix())
		self.assertFalse(battery_access.fix_running())

	def test_only_prints_the_command_without_a_terminal(self):
		self.assertFalse(self.run_fix(interactive=False))
		self.assertEqual(self.commands, [])
		self.assertIn("Run wn agent fix in a terminal", self.output.getvalue())

	def test_guides_to_full_disk_access_on_macos_26(self):
		def turn_on_the_switch():
			if self.elapsed() > 20:
				self.error = None
		self.use_macos(26)
		self.on_sleep = turn_on_the_switch
		self.assertTrue(self.run_fix())
		self.assertEqual(self.commands, [OPEN_FULL_DISK_ACCESS])
		self.assertIn("Turn on wn-agent under Full Disk Access.", self.output.getvalue())
		self.assertIn("wn-agent.app\n", self.output.getvalue())
		self.assertNotIn("UTM switch", self.output.getvalue())

	def test_waits_for_the_answer_to_the_question_of_macos_26(self):
		def answer_after_2_minutes():
			self.silent = self.elapsed() < 120
		self.use_macos(26)
		self.error = None
		self.on_sleep = answer_after_2_minutes
		self.assertTrue(self.run_fix())
		self.assertIn("Look for that question and choose Allow.", self.output.getvalue())
		self.assertNotIn("--install", self.output.getvalue())

	def test_does_not_mention_a_question_when_the_agent_is_too_old_to_report(self):
		self.use_macos(26)
		self.silent = True
		os.remove(battery_access.state_path())
		self.assertFalse(self.run_fix())
		self.assertLess(self.elapsed(), 60)
		self.assertNotIn("choose Allow", self.output.getvalue())
		self.assertIn("wn agent --install", self.output.getvalue())

	def test_does_not_mention_a_question_when_no_agent_runs(self):
		self.use_macos(26)
		self.silent = True
		self.fix.agent_pid = lambda: None
		self.assertFalse(self.run_fix())
		self.assertNotIn("choose Allow", self.output.getvalue())
		self.assertIn("wn agent --install", self.output.getvalue())

	def test_an_agent_in_a_terminal_must_be_installed(self):
		self.monitor.in_terminal = True
		self.assertFalse(self.run_fix())
		self.assertEqual(self.commands, [])
		self.assertIn("runs in a terminal. Press Ctrl+C there, then run wn agent --install", self.output.getvalue())

	def test_waits_for_an_agent_that_writes_every_30_seconds(self):
		def write_after_35_seconds():
			self.silent = self.elapsed() < 35
		self.error = None
		self.on_sleep = write_after_35_seconds
		self.assertTrue(self.run_fix())

	def test_does_not_trust_a_report_from_before_the_command(self):
		self.error = None
		self.report()
		self.now += 1
		self.error = BLOCKED
		self.assertFalse(self.run_fix(interactive=False))
		self.assertNotIn("The battery works", self.output.getvalue())

	def test_an_agent_that_does_not_report(self):
		self.silent = True
		self.assertFalse(self.run_fix())
		self.assertIn("wn agent --install", self.output.getvalue())


class FolderTests(AccessTestCase):
	def require(self, interactive, bundle_directory=DEFAULT_BUNDLE_DIRECTORY):
		require_utm_folders(bundle_directory, self.output, interactive, self.run_command, self.sleep, self.clock)

	def test_says_nothing_when_allowed(self):
		self.require(True)
		self.assertEqual((self.commands, self.output.getvalue()), ([], ""))

	def test_waits_for_the_switch(self):
		with mock.patch("wn.battery_access.os.listdir", side_effect=[NOT_PERMITTED, NOT_PERMITTED, NOT_PERMITTED, [], []]):
			self.require(True)
		self.assertEqual(self.commands, [OPEN])
		self.assertIn("Find Terminal under Files & Folders", self.output.getvalue())

	def test_names_full_disk_access_on_macos_26(self):
		self.use_macos(26)
		with mock.patch("wn.battery_access.os.listdir", side_effect=NOT_PERMITTED), self.assertRaisesRegex(WnError, "Turn on Terminal under Full Disk Access"):
			self.require(False)

	def test_fails_at_once_without_a_terminal(self):
		with mock.patch("wn.battery_access.os.listdir", side_effect=NOT_PERMITTED), self.assertRaises(WnError):
			self.require(False)
		self.assertEqual((self.now, self.commands), (0, []))

	def test_names_a_blocked_folder_that_is_not_from_utm(self):
		folder = os.path.join(self.home.name, "Documents", "VMs")
		def deny_folder(path):
			if path == folder:
				raise NOT_PERMITTED
			return []
		with mock.patch("wn.battery_access.os.listdir", side_effect=deny_folder), self.assertRaises(WnError) as caught:
			self.require(True, "~/Documents/VMs")
		self.assertIn("macOS is blocking Terminal from {}.".format(folder), str(caught.exception))
		self.assertNotIn("UTM", str(caught.exception))
		self.assertEqual((self.now, self.commands, self.output.getvalue()), (0, [], ""))

	def test_guides_to_the_switch_when_only_the_utm_folder_is_blocked(self):
		def deny_utm(path):
			if "com.utmapp.UTM" in path:
				raise NOT_PERMITTED
			return []
		with mock.patch("wn.battery_access.os.listdir", side_effect=deny_utm), self.assertRaisesRegex(WnError, "turn on its UTM switch"):
			self.require(True, "~/Documents/VMs")
		self.assertEqual(self.commands, [OPEN])


class BatteryFileErrorTests(AccessTestCase):
	def write_with(self, error, path=None):
		with mock.patch("wn.battery_file.os.open", side_effect=error):
			BatteryFile(path or default_battery_file("Windows")).write(READING)

	def test_a_privacy_denial_is_a_blocked_error(self):
		with self.assertRaises(BatteryBlockedError):
			self.write_with(NOT_PERMITTED)

	def test_a_privacy_denial_outside_utm_names_the_folder(self):
		folder = os.path.join(self.home.name, "Documents", "vm")
		with self.assertRaises(BatteryBlockError) as caught:
			self.write_with(NOT_PERMITTED, os.path.join(folder, "battery.bin"))
		self.assertNotIsInstance(caught.exception, BatteryBlockedError)
		self.assertIn("System Settings > Privacy & Security", str(caught.exception))
		self.assertTrue(str(caught.exception).endswith("access to {}".format(folder)))

	def test_file_permissions_are_not_a_blocked_error(self):
		with self.assertRaises(BatteryBlockError) as caught:
			self.write_with(PermissionError(errno.EACCES, "Permission denied"))
		self.assertNotIsInstance(caught.exception, BatteryBlockedError)


if __name__ == "__main__":
	unittest.main()
