import errno
import io
import os
import subprocess
import tempfile
import unittest
from unittest import mock

from fakes import pin_wn_command
from wn import battery_access
from wn.battery_access import FILES_AND_FOLDERS_URL, AccessMonitor, BatteryFix, read_state, require_utm_folders, show_dialog
from wn.battery_file import BatteryFile
from wn.battery_sync import BatteryBlockError, BatteryBlockedError, battery_reading
from wn.errors import WnError

BLOCKED = BatteryBlockedError("denied")
RESET = ["/usr/bin/tccutil", "reset", "SystemPolicyAppDataDetailed", "com.wn.agent"]
OPEN = ["/usr/bin/open", FILES_AND_FOLDERS_URL]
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
		self.now = 0
		self.commands = []
		self.output = io.StringIO()
		self.on_sleep = lambda: None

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
		self.fix_running = False
		self.monitor = self.new_monitor()

	def new_monitor(self):
		return AccessMonitor(lambda: self.fix_running, dialog=self.dialogs.append, clock=self.clock, start_thread=lambda target: target())

	def blocked_at(self, now, monitor=None):
		self.now = now
		(monitor or self.monitor).update(51, {"Windows": BLOCKED})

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

	def test_shows_a_dialog_again_for_a_new_block(self):
		self.blocked_at(0)
		self.blocked_at(30)
		self.monitor.update(51, {"Windows": None})
		self.blocked_at(100)
		self.blocked_at(130)
		self.assertEqual(len(self.dialogs), 2)

	def test_shows_no_dialog_while_the_fix_command_runs(self):
		self.fix_running = True
		self.blocked_at(0)
		self.blocked_at(60)
		self.assertEqual(self.dialogs, [])

	def test_shows_no_dialog_for_another_error(self):
		for now in (0, 60):
			self.now = now
			self.monitor.update(51, {"Windows": BatteryBlockError("missing")})
		self.assertEqual(self.dialogs, [])
		self.assertEqual(read_state()["vms"]["Windows"], {"state": "failed", "detail": "missing"})

	def test_dialog_opens_settings_after_clearing_the_old_choice(self):
		show_dialog(lambda: True, self.run_command, self.sleep)
		self.assertEqual(self.commands[1:], [RESET, OPEN])

	def test_an_old_dialog_does_not_clear_access_that_works(self):
		self.blocked_at(0)
		self.blocked_at(30)
		still_needed = self.dialogs[0]
		self.assertTrue(still_needed())
		self.fix_running = True
		self.assertFalse(still_needed())
		self.fix_running = False
		self.monitor.update(51, {"Windows": None})
		self.assertFalse(still_needed())
		show_dialog(still_needed, self.run_command, self.sleep)
		self.assertEqual(len(self.commands), 1)

	def test_not_now_changes_nothing(self):
		run = mock.Mock(return_value=subprocess.CompletedProcess([], 1, stdout="", stderr="User canceled."))
		show_dialog(lambda: True, run, self.sleep)
		run.assert_called_once()

	def test_dialog_script_compiles(self):
		with tempfile.TemporaryDirectory() as directory:
			result = subprocess.run(["/usr/bin/osacompile", "-o", os.path.join(directory, "dialog.scpt"), "-e", battery_access.DIALOG_SCRIPT], capture_output=True, text=True)
		self.assertEqual((result.returncode, result.stderr), (0, ""))


class FixTests(AccessTestCase):
	def setUp(self):
		super().setUp()
		self.monitor = AccessMonitor(lambda: True, clock=self.clock)
		self.fix = BatteryFix(self.output, os.getpid, self.run_command, self.sleep, self.clock)

	def report(self, error):
		self.monitor.update(51, {"Windows": error})

	def test_guides_the_user_until_the_battery_works(self):
		self.report(BLOCKED)

		def turn_on_the_switch():
			self.assertTrue(os.path.exists(battery_access.fix_pid_path()))
			if self.now > 20:
				self.report(None)
		self.on_sleep = turn_on_the_switch
		self.assertTrue(self.fix.run("Windows", True))
		self.assertEqual(self.commands, [RESET, OPEN])
		self.assertTrue(self.output.getvalue().endswith("The battery works. Windows shows 51%.\n"))
		self.assertFalse(os.path.exists(battery_access.fix_pid_path()))

	def test_shows_another_error_that_the_block_was_hiding(self):
		self.report(BLOCKED)
		self.on_sleep = lambda: self.report(BatteryBlockError("missing"))
		self.assertFalse(self.fix.run("Windows", True))
		self.assertLess(self.now, 60)
		self.assertTrue(self.output.getvalue().endswith("The battery does not work: missing\n"))

	def test_keeps_waiting_while_the_agent_restarts(self):
		self.report(BLOCKED)

		def restart():
			if self.now < 20:
				os.remove(battery_access.state_path())
				self.on_sleep = finish

		def finish():
			if self.now > 20:
				self.report(None)
		self.on_sleep = restart
		self.assertTrue(self.fix.run("Windows", True))

	def test_gives_up_after_10_minutes(self):
		self.report(BLOCKED)
		self.assertFalse(self.fix.run("Windows", True))
		self.assertIn("Run wn agent fix to try again", self.output.getvalue())

	def test_ctrl_c_skips(self):
		self.report(BLOCKED)
		self.on_sleep = mock.Mock(side_effect=KeyboardInterrupt)
		self.assertFalse(self.fix.run("Windows", True))
		self.assertFalse(os.path.exists(battery_access.fix_pid_path()))

	def test_only_prints_the_command_without_a_terminal(self):
		self.report(BLOCKED)
		self.assertFalse(self.fix.run("Windows", False))
		self.assertEqual(self.commands, [])
		self.assertIn("Run wn agent fix in a terminal", self.output.getvalue())

	def test_waits_for_an_agent_that_writes_every_30_seconds(self):
		self.on_sleep = lambda: self.now >= 35 and self.report(None)
		self.assertTrue(self.fix.run("Windows", True))

	def test_an_agent_that_does_not_report(self):
		self.assertFalse(self.fix.run("Windows", True))
		self.assertIn("wn agent --install", self.output.getvalue())


class FolderTests(AccessTestCase):
	def require(self, interactive):
		require_utm_folders(self.home.name, self.output, interactive, self.run_command, self.sleep, self.clock)

	def test_says_nothing_when_allowed(self):
		self.require(True)
		self.assertEqual((self.commands, self.output.getvalue()), ([], ""))

	def test_waits_for_the_switch(self):
		with mock.patch("wn.battery_access.os.listdir", side_effect=[NOT_PERMITTED, NOT_PERMITTED, NOT_PERMITTED, [], []]):
			self.require(True)
		self.assertEqual(self.commands, [OPEN])
		self.assertIn("Find Terminal under Files & Folders", self.output.getvalue())

	def test_fails_at_once_without_a_terminal(self):
		with mock.patch("wn.battery_access.os.listdir", side_effect=NOT_PERMITTED), self.assertRaises(WnError):
			self.require(False)
		self.assertEqual((self.now, self.commands), (0, []))


class BatteryFileErrorTests(AccessTestCase):
	def write_with(self, error):
		with mock.patch("wn.battery_file.os.open", side_effect=error):
			BatteryFile("/x").write(battery_reading({"present": True, "percent": 51}))

	def test_a_privacy_denial_is_a_blocked_error(self):
		with self.assertRaises(BatteryBlockedError):
			self.write_with(NOT_PERMITTED)

	def test_file_permissions_are_not_a_blocked_error(self):
		with self.assertRaises(BatteryBlockError) as caught:
			self.write_with(PermissionError(errno.EACCES, "Permission denied"))
		self.assertNotIsInstance(caught.exception, BatteryBlockedError)


if __name__ == "__main__":
	unittest.main()
