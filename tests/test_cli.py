import dataclasses
import errno
import hashlib
import io
import json
import os
import plistlib
import signal
import stat
import subprocess
import sys
import termios
import time
import unittest
from unittest import mock

from fake_keygrab_helper import read_log, write_fake_helper
from fake_qmp_server import FakeQMPServer, error_reply, reply
from fakes import FakeBackend, FakeBackends, FakeTerminalMenu, RecordingQMPClient, ShowError, fake_terminal_menu, pin_wn_command, share_item, short_temporary_directory, unused_port, write_config, write_one_vm_config
from wn.agent import launch_agent_path, pid_file_path
from wn.apps import APP_NAMES, APPS, apps_named
from wn.backends.utm import DuplicateVMError
from wn.cli import COMMANDS, main
from wn.config import config_path
from wn.errors import WnError
from wn.keys import combo_to_input_events
from wn.qmp import QMPConnectionError, qmp_client_for
from wn.shares import FIRST_PORT
from wn.unattend import EDITIONS as EDITION_TABLE
from wn.utm_config import UTM_GROUP_CONTAINER, default_battery_file, qmp_socket_file
from wn.vm_size import MacHardware

REPOSITORY = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
PROCESS_TIMEOUT_SECONDS = 10
# Python handles a signal that lands just before a sleep only after that sleep, so the hold must end before the timeout.
INTERRUPTED_HOLD_MS = "3000"
EDITIONS = list(EDITION_TABLE)
LTSC = "IoT Enterprise LTSC"
REMAP_QUESTION = "Remap the capslock key to numpad zero so it can be used as the screen reader modifier?"
PRIVACY_QUESTION = "Turn off Windows tracking and data collection? (y = turn all off, n = keep all on, c = choose)"
PRIVACY_NAMES = ("location", "find-my-device", "diagnostic-data", "inking-typing", "advertising-id", "tailored-experiences")
PRO_PRIVACY_LABELS = ["Location", "Find my device", "Diagnostic data (lower to Required)", "Inking and typing", "Advertising ID", "Tailored experiences"]


def menu_indexes(*names):
	return tuple(APP_NAMES.index(name) for name in names)


def menu_numbers(*names):
	return ",".join(str(index + 1) for index in menu_indexes(*names))


def labels(*names):
	return ", ".join(app.label for app in apps_named(names))


def rival_apps():
	replaced = [app.replaces for app in APPS if app.replaces]
	program = next(program for program in replaced if replaced.count(program) > 1)
	return program, tuple(app.name for app in APPS if app.replaces == program)[:2]


PROGRAM, RIVALS = rival_apps()


def one_replacement_message():
	return "Choose only one app that replaces {}: {}".format(PROGRAM, labels(*RIVALS))


def setUpModule():
	pin_wn_command()


def install_agent_file():
	os.makedirs(os.path.dirname(launch_agent_path()))
	open(launch_agent_path(), "w").close()


def stopped_launchctl(argv, **_):
	return subprocess.CompletedProcess(argv, 0, stdout="\tstate = waiting\n", stderr="")


def failing_launchctl(argv, **_):
	if argv[1] == "print":
		return stopped_launchctl(argv)
	return subprocess.CompletedProcess(argv, 5, stdout="", stderr="Input/output error\n")


class TerminalInput(io.StringIO):
	def isatty(self):
		return True


TerminalOutput = TerminalInput


class CLITestCase(unittest.TestCase):
	def setUp(self):
		self.home = short_temporary_directory()
		patcher = mock.patch.dict(os.environ, {"HOME": self.home.name})
		patcher.start()
		self.addCleanup(patcher.stop)
		self.addCleanup(self.home.cleanup)
		self.backends = FakeBackends()
		self.backend = self.backends["Windows"]
		write_one_vm_config(self.home.name)
		self.qmp_log = []
		sleep_patcher = mock.patch("wn.keys.time.sleep")
		sleep_patcher.start()
		self.addCleanup(sleep_patcher.stop)

	def run_real_cli(self, *argv, stdin=None):
		stdout = io.StringIO()
		stderr = io.StringIO()
		exit_code = main(list(argv), stdout=stdout, stderr=stderr, stdin=stdin)
		return exit_code, stdout.getvalue(), stderr.getvalue()

	def run_cli(self, *argv, stdin=None):
		stdout = io.StringIO()
		stderr = io.StringIO()
		exit_code = main(
			list(argv),
			backend_factory=self.backends,
			qmp_client_factory=RecordingQMPClient(self.qmp_log),
			stdout=stdout,
			stderr=stderr,
			stdin=stdin,
		)
		return exit_code, stdout.getvalue(), stderr.getvalue()


class OverviewTests(CLITestCase):
	def test_no_arguments_prints_the_overview(self):
		exit_code, stdout, stderr = self.run_cli()
		self.assertEqual(exit_code, 0)
		self.assertEqual(stderr, "")
		self.assertIn("wn setup", stdout)
		self.assertIn("wn --help", stdout)

	def test_every_overview_command_parses(self):
		_, stdout, _ = self.run_cli()
		commands = {line.split()[1] for line in stdout.splitlines() if line.startswith("  wn ")}
		self.assertGreater(len(commands), 10)
		self.assertLessEqual(commands, set(COMMANDS))


class LifecycleCommandTests(CLITestCase):
	def test_start(self):
		for state in ("stopped", "paused"):
			with self.subTest(state=state):
				self.backend.calls = []
				self.backend.state = state
				self.assertEqual(self.run_cli("start"), (0, "Windows: started\n", ""))
				self.assertEqual(self.backend.calls, [("status",), ("start",)])

	def test_start_when_already_running(self):
		for state in ("running", "starting", "resuming"):
			with self.subTest(state=state):
				self.backend.calls = []
				self.backend.state = state
				self.assertEqual(self.run_cli("start"), (0, "Windows: already running\n", ""))
				self.assertEqual(self.backend.calls, [("status",)])

	def test_stop(self):
		self.run_cli("stop")
		self.assertEqual(self.backend.calls, [("status",), ("qmp_socket_path", False), ("stop", False), ("status",)])

	def test_stop_presses_shift_first_so_the_display_is_on(self):
		with mock.patch("wn.cli.time.sleep") as sleep:
			exit_code, _, stderr = self.run_cli("stop")
		self.assertEqual(exit_code, 0, stderr)
		self.assertEqual(self.qmp_log, [("connect", "/fake/qmp.sock")] + [("input-send-event", arguments) for arguments in combo_to_input_events("shift")] + [("close",)])
		sleep.assert_any_call(2)

	def test_stop_sends_the_power_button_when_qmp_is_unreachable(self):
		def unreachable(address):
			raise QMPConnectionError("cannot connect to QMP socket {}".format(address))
		stderr = io.StringIO()
		exit_code = main(["stop"], backend_factory=self.backends, qmp_client_factory=unreachable, stdout=io.StringIO(), stderr=stderr)
		self.assertEqual(exit_code, 0)
		self.assertIn("wn: warning: cannot wake the display", stderr.getvalue())
		self.assertEqual(self.backend.calls, [("status",), ("qmp_socket_path", False), ("stop", False), ("status",)])

	def test_stop_when_already_stopped(self):
		for options in ((), ("--no-wait",), ("--timeout", "10"), ("--force-after-timeout",), ("--force",), ("--force", "--yes")):
			with self.subTest(options=options):
				self.backend.calls = []
				self.backend.state = "stopped"
				self.assertEqual(self.run_cli("stop", *options, stdin=io.StringIO()), (0, "Windows: already stopped\n", ""))
				self.assertEqual(self.backend.calls, [("status",)])
				self.assertEqual(self.qmp_log, [])

	def test_stop_no_wait(self):
		exit_code, stdout, _ = self.run_cli("stop", "--no-wait")
		self.assertEqual(exit_code, 0)
		self.assertEqual(stdout, "Windows: shutdown requested\n")
		self.assertEqual(self.backend.calls, [("status",), ("qmp_socket_path", False), ("stop", False)])

	def test_stop_force(self):
		self.run_cli("stop", "--force", "--yes")
		self.assertEqual(self.backend.calls, [("status",), ("stop", True)])
		self.assertEqual(self.qmp_log, [])

	def test_stop_force_asks_first(self):
		for answer in ("y\n", "yes\n", "YES\n"):
			with self.subTest(answer=answer):
				self.backend.calls = []
				self.backend.state = "running"
				exit_code, stdout, _ = self.run_cli("stop", "--force", stdin=TerminalInput(answer))
				self.assertEqual(exit_code, 0)
				self.assertEqual(stdout, "Power off Windows without shutting it down? Unsaved work is lost. [y/N]: ")
				self.assertEqual(self.backend.calls, [("status",), ("stop", True)])

	def test_stop_force_declined(self):
		for answer in ("n\n", "\n", "maybe\n"):
			with self.subTest(answer=answer):
				self.backend.calls = []
				exit_code, stdout, _ = self.run_cli("stop", "--force", stdin=TerminalInput(answer))
				self.assertEqual(exit_code, 1)
				self.assertEqual(stdout, "Power off Windows without shutting it down? Unsaved work is lost. [y/N]: Windows: not powered off\n")
				self.assertEqual(self.backend.calls, [("status",)])

	def test_stop_force_without_terminal_needs_yes(self):
		exit_code, stdout, stderr = self.run_cli("stop", "--force", stdin=io.StringIO("y\n"))
		self.assertEqual(exit_code, 1)
		self.assertEqual(stdout, "")
		self.assertIn("Add --yes", stderr)
		self.assertEqual(self.backend.calls, [("status",)])

	def test_stop_force_yes_does_not_ask(self):
		exit_code, stdout, _ = self.run_cli("stop", "--force", "--yes", stdin=TerminalInput(""))
		self.assertEqual(exit_code, 0)
		self.assertEqual(stdout, "")
		self.assertEqual(self.backend.calls, [("status",), ("stop", True)])

	def test_status(self):
		exit_code, stdout, _ = self.run_cli("status")
		self.assertEqual(exit_code, 0)
		self.assertEqual(stdout, "Windows: running\n")

	def test_ip(self):
		self.assertEqual(self.run_cli("ip")[1], "192.168.64.5\n")

	def test_ip_unknown(self):
		self.backend.ip_address = None
		exit_code, _, stderr = self.run_cli("ip")
		self.assertEqual(exit_code, 1)
		self.assertIn("IP address", stderr)

	def test_unimplemented_commands_are_hidden(self):
		with mock.patch("sys.stdout", io.StringIO()) as help_output, self.assertRaises(SystemExit):
			self.run_cli("--help")
		for command in ("net",):
			self.assertNotRegex(help_output.getvalue(), r"\b{}\b".format(command))
			with mock.patch("sys.stderr", io.StringIO()) as error_output, self.assertRaises(SystemExit) as context:
				self.run_cli(command)
			self.assertEqual(context.exception.code, 2)
			self.assertIn("invalid choice", error_output.getvalue())


class ShareCommandTests(CLITestCase):
	def help_text(self, *argv):
		with mock.patch("sys.stdout", io.StringIO()) as help_output, self.assertRaises(SystemExit):
			self.run_cli(*argv, "--help")
		return help_output.getvalue()

	def share_commands(self):
		patcher = mock.patch("wn.cli.ShareCommands")
		share_commands = patcher.start()
		self.addCleanup(patcher.stop)
		return share_commands.return_value

	def test_share_commands_are_listed_in_help(self):
		help_text = self.help_text()
		for command in ("share", "shares", "unshare"):
			self.assertRegex(help_text, r"\b{}\b".format(command))

	def test_share_help_shows_the_paths_the_options_and_the_limits(self):
		help_text = self.help_text("share")
		for expected in (
			"dir-on-mac",
			"dir-on-vm",
			"wn share ~/Projects 'C:\\Users\\you\\Projects'",
			"single quotes",
			"Forward slashes also work, such as C:/Users/you/Projects",
			"The folder that holds it must exist in Windows",
			"--read-only",
			"--name",
			"about 5 s after a file is closed",
			"Windows apps that watch folders do not see Mac changes",
			"are not kept",
			"wn shares",
			"wn unshare",
		):
			self.assertIn(expected, help_text)

	def test_shares_help_is_short(self):
		help_text = self.help_text("shares")
		self.assertIn("List the shared folders and their state", help_text)
		self.assertLess(len(help_text.splitlines()), 10)

	def test_unshare_help_names_the_share_argument(self):
		help_text = self.help_text("unshare")
		self.assertIn("usage: wn unshare [-h] [--vm NAME] [--discard] share", help_text)
		self.assertIn("as wn shares shows it", help_text)
		self.assertIn("The files stay on the Mac", help_text)

	def test_share_calls_add_share(self):
		share_commands = self.share_commands()
		share_commands.add_share.return_value = None
		exit_code, _, stderr = self.run_cli("share", "/a", "C:\\x", "--read-only", "--name", "X")
		self.assertEqual(exit_code, 0, stderr)
		share_commands.add_share.assert_called_once_with("/a", "C:\\x", True, "X")

	def test_share_passes_windows_paths_intact(self):
		share_commands = self.share_commands()
		share_commands.add_share.return_value = None
		for vm_dir in ("C:\\Users\\you\\My Mac Files", "C:\\Users\\you\\Bob's Mac", "D:\\-x\\--name"):
			share_commands.add_share.reset_mock()
			exit_code, _, stderr = self.run_cli("share", "/Users/you/My Files", vm_dir)
			self.assertEqual(exit_code, 0, stderr)
			share_commands.add_share.assert_called_once_with("/Users/you/My Files", vm_dir, False, None)

	def test_shares_calls_list_shares(self):
		share_commands = self.share_commands()
		share_commands.list_shares.return_value = 0
		self.assertEqual(self.run_cli("shares")[0], 0)
		share_commands.list_shares.assert_called_once_with()

	def test_shares_with_no_shares_says_so(self):
		exit_code, stdout, stderr = self.run_cli("shares")
		self.assertEqual(exit_code, 0, stderr)
		self.assertIn("No shares", stdout)

	def test_unshare_calls_remove_share(self):
		share_commands = self.share_commands()
		share_commands.remove_share.return_value = None
		self.assertEqual(self.run_cli("unshare", "Projects")[0], 0)
		share_commands.remove_share.assert_called_once_with("Projects", False)
		share_commands.remove_share.reset_mock()
		self.assertEqual(self.run_cli("unshare", "Old", "--discard")[0], 0)
		share_commands.remove_share.assert_called_once_with("Old", True)

	def test_unshare_passes_on_its_exit_code(self):
		self.share_commands().remove_share.return_value = 1
		self.assertEqual(self.run_cli("unshare", "Projects")[0], 1)

	def test_ctrl_c_during_unshare_while_the_share_is_in_the_config(self):
		write_one_vm_config(self.home.name, shares=[share_item()])
		self.share_commands().remove_share.side_effect = KeyboardInterrupt
		exit_code, _, stderr = self.run_cli("unshare", "projects")
		self.assertEqual(exit_code, 1)
		self.assertEqual(stderr, "\nwn: stopped. projects is still shared on the Mac, and Windows may still remove it after its uploads. Run wn unshare projects again to finish\n")

	def test_ctrl_c_during_unshare_after_the_mac_side_is_removed(self):
		self.share_commands().remove_share.side_effect = KeyboardInterrupt
		exit_code, _, stderr = self.run_cli("unshare", "Projects")
		self.assertEqual(exit_code, 1)
		self.assertEqual(stderr, "\nwn: stopped. Projects is removed from the Mac, but wn may not have finished removing its files from Windows\n")

	def test_ctrl_c_during_share_prints_one_line(self):
		self.share_commands().add_share.side_effect = KeyboardInterrupt
		exit_code, stdout, stderr = self.run_cli("share", "/a", "C:\\x")
		self.assertEqual(exit_code, 1)
		self.assertEqual(stderr, "\nwn: stopped. Run wn shares to see whether the share exists\n")

	def test_ctrl_c_during_shares_prints_one_line(self):
		self.share_commands().list_shares.side_effect = KeyboardInterrupt
		exit_code, _, stderr = self.run_cli("shares")
		self.assertEqual(exit_code, 1)
		self.assertEqual(stderr, "\nwn: stopped\n")

	def test_os_error_in_a_share_command_is_printed(self):
		share_commands = self.share_commands()
		share_commands.add_share.side_effect = OSError(48, "Address already in use")
		share_commands.list_shares.side_effect = PermissionError(13, "Permission denied")
		share_commands.remove_share.side_effect = FileNotFoundError(2, "No such file or directory")
		for argv, message in (
			(("share", "/a", "C:\\x"), "wn: error: [Errno 48] Address already in use\n"),
			(("shares",), "wn: error: [Errno 13] Permission denied\n"),
			(("unshare", "Projects"), "wn: error: [Errno 2] No such file or directory\n"),
		):
			exit_code, _, stderr = self.run_cli(*argv)
			self.assertEqual(exit_code, 1)
			self.assertEqual(stderr, message)

	def test_share_error_is_printed(self):
		self.share_commands().add_share.side_effect = WnError("boom")
		exit_code, _, stderr = self.run_cli("share", "/a", "C:\\x")
		self.assertEqual(exit_code, 1)
		self.assertIn("wn: error: boom", stderr)

	def test_agent_start_without_a_launchd_job_skips_a_bad_share(self):
		good = share_item()
		write_one_vm_config(self.home.name, shares=[good, dict(good, name="Bad", mac_path="/b", vm_path="C:\\y", port=1)])
		with mock.patch("wn.agent.serve", return_value=None) as serve:
			exit_code, _, stderr = self.run_cli("agent", "start")
		self.assertEqual((exit_code, stderr), (0, ""))
		self.assertEqual([share.name for share in serve.call_args[0][0].shares], ["Projects"])


FAKE_UTMCTL = os.path.join(os.path.dirname(os.path.abspath(__file__)), "fake_utmctl.py")


class StopCommandTests(CLITestCase):
	"""``wn stop`` against the fake utmctl, with a fake clock so the waits take no time."""

	def setUp(self):
		super().setUp()
		self.state_path = os.path.join(self.home.name, "utmctl.json")
		self.write_vm(status="started")
		patcher = mock.patch.dict(os.environ, {"FAKE_UTMCTL_STATE": self.state_path})
		patcher.start()
		self.addCleanup(patcher.stop)
		wrapper = os.path.join(self.home.name, "utmctl")
		with open(wrapper, "w") as wrapper_file:
			wrapper_file.write("#!/bin/sh\nexec '{}' '{}' \"$@\"\n".format(sys.executable, FAKE_UTMCTL))
		os.chmod(wrapper, stat.S_IRWXU)
		write_one_vm_config(self.home.name, utmctl_path=wrapper)
		self.now = [0.0]
		for target, replacement in (("wn.cli.time.monotonic", lambda: self.now[0]), ("wn.cli.time.sleep", self.advance)):
			patcher = mock.patch(target, side_effect=replacement)
			patcher.start()
			self.addCleanup(patcher.stop)

	def advance(self, seconds):
		self.now[0] += seconds

	def write_vm(self, **fields):
		vm = {"uuid": "9E1A6F38-2D0B-4C41-8F7E-3B5A1C2D0001", "name": "Windows", "status": "stopped", "ip_addresses": []}
		vm.update(fields)
		with open(self.state_path, "w") as state_file:
			json.dump({"vms": [vm]}, state_file)

	def vm_state(self):
		with open(self.state_path) as state_file:
			return json.load(state_file)["vms"][0]

	def vm_commands(self):
		with open(self.state_path) as state_file:
			return [call[0] for call in json.load(state_file)["calls"]]

	def test_start_a_running_vm(self):
		self.write_vm(status="started")
		self.assertEqual(self.run_real_cli("start"), (0, "Windows: already running\n", ""))
		self.assertEqual(self.vm_commands(), ["list"])

	def test_stop_a_stopped_vm(self):
		self.write_vm(status="stopped")
		self.assertEqual(self.run_real_cli("stop"), (0, "Windows: already stopped\n", ""))
		self.assertEqual(self.vm_commands(), ["list"])

	def test_stop_a_paused_vm(self):
		write_config(self.home.name, {"utmctl_path": os.path.join(self.home.name, "utmctl"), "default_vm": "Home", "vms": {"Home": {}, "Windows": {}}})
		self.write_vm(status="paused")
		for options in ((), ("--no-wait",), ("--force-after-timeout",)):
			with self.subTest(options=options):
				self.assertEqual(self.run_real_cli("stop", "Windows", *options), (1, "", "wn: error: Windows is paused, and a paused VM cannot shut down. Run wn start Windows to resume it and then wn stop Windows, or run wn stop Windows --force to power off now\n"))
				self.assertNotIn("stop", self.vm_commands())

	def test_force_powers_off_a_paused_vm(self):
		self.write_vm(status="paused")
		self.assertEqual(self.run_real_cli("stop", "--force", "--yes"), (0, "", ""))
		self.assertEqual(self.vm_state()["last_stop_flags"], ["--force"])

	def test_vm_unknown_to_utm(self):
		self.write_vm(name="Other")
		for argv in (("start",), ("stop",), ("stop", "--force", "--yes")):
			with self.subTest(argv=argv):
				self.assertEqual(self.run_real_cli(*argv), (1, "", "wn: error: UTM has no VM named 'Windows'. Known VMs: Other\n"))

	def test_waits_until_windows_has_stopped(self):
		self.write_vm(status="started", request_stop_lists=3)
		exit_code, stdout, stderr = self.run_real_cli("stop")
		self.assertEqual(exit_code, 0, stderr)
		self.assertEqual(stdout, "Windows: waiting up to 120 s for Windows to shut down\nWindows: stopped\n")
		self.assertEqual(self.vm_state()["last_stop_flags"], ["--request"])
		self.assertIn("cannot wake the display", stderr)
		self.assertEqual(self.now[0], 4.0)

	def test_fails_when_windows_keeps_running(self):
		self.write_vm(status="started", request_stop_lists=-1)
		exit_code, stdout, stderr = self.run_real_cli("stop")
		self.assertEqual(exit_code, 1)
		self.assertIn("Windows is still running 120 s after the shutdown request", stderr)
		self.assertIn("wn stop --force", stderr)
		self.assertIn("--force-after-timeout", stderr)
		self.assertEqual(stdout, "Windows: waiting up to 120 s for Windows to shut down\n")
		self.assertEqual(self.vm_state()["status"], "started")
		self.assertGreaterEqual(self.now[0], 120)

	def test_hint_names_a_vm_that_is_not_the_default(self):
		write_config(self.home.name, {"utmctl_path": os.path.join(self.home.name, "utmctl"), "default_vm": "Home", "vms": {"Home": {}, "Windows": {}}})
		self.write_vm(status="started", request_stop_lists=-1)
		exit_code, _, stderr = self.run_real_cli("stop", "Windows")
		self.assertEqual(exit_code, 1)
		self.assertIn("run wn stop Windows --force to power off now, or use wn stop Windows --force-after-timeout next time", stderr)

	def test_force_after_timeout_powers_off(self):
		self.write_vm(status="started", request_stop_lists=-1)
		exit_code, stdout, stderr = self.run_real_cli("stop", "--timeout", "10", "--force-after-timeout", stdin=io.StringIO())
		self.assertEqual(exit_code, 0, stderr)
		self.assertEqual(stdout, "Windows: waiting up to 10 s for Windows to shut down\nWindows: still running after 10 s, powered off\nWindows: stopped\n")
		self.assertEqual(self.vm_state()["last_stop_flags"], ["--force"])
		self.assertEqual(self.vm_state()["status"], "stopped")

	def test_force_after_timeout_does_nothing_extra_when_windows_stops(self):
		self.write_vm(status="started", request_stop_lists=3)
		exit_code, stdout, stderr = self.run_real_cli("stop", "--force-after-timeout")
		self.assertEqual(exit_code, 0, stderr)
		self.assertEqual(stdout, "Windows: waiting up to 120 s for Windows to shut down\nWindows: stopped\n")
		self.assertEqual(self.vm_state()["last_stop_flags"], ["--request"])

	def test_no_wait_returns_after_the_request(self):
		self.write_vm(status="started", request_stop_lists=-1)
		exit_code, stdout, stderr = self.run_real_cli("stop", "--no-wait")
		self.assertEqual(exit_code, 0, stderr)
		self.assertEqual(stdout, "Windows: shutdown requested\n")
		self.assertEqual(self.vm_state()["last_stop_flags"], ["--request"])
		self.assertIn("cannot wake the display", stderr)
		self.assertEqual(self.now[0], 0.0)

	def test_no_wait_rejects_wait_options(self):
		for extra in (["--timeout", "10"], ["--force-after-timeout"]):
			with self.subTest(extra=extra), mock.patch("sys.stderr", io.StringIO()) as stderr:
				with self.assertRaises(SystemExit) as context:
					self.run_real_cli("stop", "--no-wait", *extra)
				self.assertEqual(context.exception.code, 2)
				self.assertIn("--no-wait cannot be used", stderr.getvalue())
				self.assertNotIn("last_stop_flags", self.vm_state())

	def test_timeout_option(self):
		self.write_vm(status="started", request_stop_lists=-1)
		exit_code, _, stderr = self.run_real_cli("stop", "--timeout", "10")
		self.assertEqual(exit_code, 1)
		self.assertIn("10 s", stderr)
		self.assertEqual(self.now[0], 10.0)

	def test_force_powers_off_without_waiting(self):
		self.write_vm(status="started", request_stop_lists=-1)
		exit_code, stdout, stderr = self.run_real_cli("stop", "--force", "--yes")
		self.assertEqual(exit_code, 0, stderr)
		self.assertEqual(stdout, "")
		self.assertEqual(self.vm_state()["last_stop_flags"], ["--force"])
		self.assertEqual(self.now[0], 0.0)


def input_commands(*combos):
	return [{"execute": "input-send-event", "arguments": arguments} for combo in combos for arguments in combo_to_input_events(combo)]


def printed_commands(stdout):
	return [json.loads(line) for line in stdout.splitlines()]


class KeyCommandTests(CLITestCase):
	def test_dry_run_prints_commands_without_connecting(self):
		exit_code, stdout, _ = self.run_cli("key", "ctrl+alt+del", "--dry-run")
		self.assertEqual(exit_code, 0)
		self.assertEqual(printed_commands(stdout), input_commands("ctrl+alt+del"))
		self.assertEqual(self.qmp_log, [])
		self.assertEqual(self.backend.calls, [])

	def test_dry_run_with_several_combos(self):
		_, stdout, _ = self.run_cli("key", "win+r", "enter", "--hold-ms", "100", "--dry-run")
		self.assertEqual(printed_commands(stdout), input_commands("win+r", "enter"))

	def test_repeated_key_is_pressed_twice(self):
		_, stdout, _ = self.run_cli("key", "down", "down", "--dry-run")
		self.assertEqual(printed_commands(stdout), input_commands("down", "down"))

	def test_sends_through_backend_socket(self):
		self.assertEqual(self.run_cli("key", "win+r")[0], 0)
		press, release = combo_to_input_events("win+r")
		self.assertEqual(self.qmp_log, [
			("connect", "/fake/qmp.sock"),
			("input-send-event", press),
			("input-send-event", release),
			("close",),
		])

	def test_hold_and_delay_set_the_pauses(self):
		with mock.patch("wn.keys.time.sleep") as sleep:
			self.run_cli("key", "a", "--hold-ms", "70", "--delay-ms", "30")
		self.assertEqual([call.args[0] for call in sleep.call_args_list], [0.07, 0.03])

	def test_config_socket_overrides_backend(self):
		write_one_vm_config(self.home.name, vm={"qmp_socket": "/configured/qmp.sock"})
		self.run_cli("key", "a")
		self.assertEqual(self.qmp_log[0], ("connect", "/configured/qmp.sock"))
		self.assertEqual(self.backend.calls, [])

	def test_unknown_key_is_reported(self):
		exit_code, _, stderr = self.run_cli("key", "ctrl+entr")
		self.assertEqual(exit_code, 1)
		self.assertIn("enter", stderr)
		self.assertEqual(self.qmp_log, [])

	def test_negative_pauses_are_usage_errors(self):
		for option in ("--hold-ms", "--delay-ms"):
			with self.subTest(option=option), mock.patch("sys.stderr", io.StringIO()) as stderr:
				with self.assertRaises(SystemExit):
					self.run_cli("key", "a", "{}=-1".format(option))
				self.assertIn("0 or more", stderr.getvalue())
		self.assertEqual(self.qmp_log, [])

	def test_negative_delay_in_the_config_is_reported(self):
		write_config(self.home.name, {"key_delay_ms": -1, "vms": {"Windows": {}}})
		exit_code, _, stderr = self.run_cli("key", "a")
		self.assertEqual(exit_code, 1)
		self.assertIn("key_delay_ms", stderr)
		self.assertEqual(self.qmp_log, [])


class TypeCommandTests(CLITestCase):
	def test_dry_run(self):
		_, stdout, _ = self.run_cli("type", "Hi", "--dry-run")
		self.assertEqual(printed_commands(stdout), input_commands("shift+h", "i"))

	def test_repeated_letters_are_pressed_twice(self):
		_, stdout, _ = self.run_cli("type", "hello", "--dry-run")
		self.assertEqual(printed_commands(stdout), input_commands("h", "e", "l", "l", "o"))

	def test_sends_text(self):
		self.run_cli("type", "ok")
		self.assertEqual([entry[0] for entry in self.qmp_log], ["connect"] + ["input-send-event"] * 4 + ["close"])

	def test_unsupported_character(self):
		exit_code, _, stderr = self.run_cli("type", "café", "--dry-run")
		self.assertEqual(exit_code, 1)
		self.assertIn("U+00E9", stderr)


def abs_move(x, y):
	return {"events": [{"type": "abs", "data": {"axis": "x", "value": x}}, {"type": "abs", "data": {"axis": "y", "value": y}}]}


def button(name, down):
	return {"events": [{"type": "btn", "data": {"down": down, "button": name}}]}


class MouseCommandTests(CLITestCase):
	def mouse_dry_run(self, *argv):
		exit_code, stdout, stderr = self.run_cli("mouse", *argv, "--dry-run")
		self.assertEqual(exit_code, 0, stderr)
		self.assertEqual(self.qmp_log, [])
		return [command["arguments"] for command in printed_commands(stdout)]

	def test_move_absolute(self):
		self.assertEqual(self.mouse_dry_run("move", "16384", "100"), [abs_move(16384, 100)])

	def test_move_with_screen_size(self):
		self.assertEqual(self.mouse_dry_run("move", "640", "360", "--screen", "1280x720"), [abs_move(16383, 16383)])

	def test_move_uses_config_screen_size(self):
		write_one_vm_config(self.home.name, vm={"screen_size": "1920x1080"})
		self.assertEqual(self.mouse_dry_run("move", "960", "540"), [abs_move(16383, 16383)])

	def test_move_out_of_range(self):
		exit_code, _, stderr = self.run_cli("mouse", "move", "40000", "0", "--dry-run")
		self.assertEqual(exit_code, 1)
		self.assertIn("32767", stderr)

	def test_move_outside_screen(self):
		exit_code, _, stderr = self.run_cli("mouse", "move", "1280", "0", "--screen", "1280x720", "--dry-run")
		self.assertEqual(exit_code, 1)
		self.assertIn("1280x720", stderr)

	def test_bad_screen_size(self):
		exit_code, _, stderr = self.run_cli("mouse", "move", "1", "1", "--screen", "big", "--dry-run")
		self.assertEqual(exit_code, 1)
		self.assertIn("WIDTHxHEIGHT", stderr)

	def test_click_defaults_to_left(self):
		self.assertEqual(self.mouse_dry_run("click"), [button("left", True), button("left", False)])

	def test_click_right(self):
		self.assertEqual(self.mouse_dry_run("click", "right"), [button("right", True), button("right", False)])

	def test_doubleclick(self):
		self.assertEqual(self.mouse_dry_run("doubleclick"), [button("left", True), button("left", False)] * 2)

	def test_down_and_up(self):
		self.assertEqual(self.mouse_dry_run("down", "middle"), [button("middle", True)])
		self.assertEqual(self.mouse_dry_run("up"), [button("left", False)])

	def test_scroll(self):
		self.assertEqual(self.mouse_dry_run("scroll", "down", "2"), [button("wheel-down", True), button("wheel-down", False)] * 2)
		self.assertEqual(self.mouse_dry_run("scroll", "up"), [button("wheel-up", True), button("wheel-up", False)])

	def test_bad_button_is_usage_error(self):
		with mock.patch("sys.stderr", io.StringIO()):
			with self.assertRaises(SystemExit):
				self.run_cli("mouse", "click", "side")

	def test_sends_through_one_shot_socket(self):
		self.assertEqual(self.run_cli("mouse", "click")[0], 0)
		self.assertEqual(self.qmp_log, [
			("connect", "/fake/qmp.sock"),
			("input-send-event", button("left", True)),
			("input-send-event", button("left", False)),
			("close",),
		])


class UTMWiringTests(CLITestCase):
	def vm_qmp_server(self, handlers):
		os.makedirs(os.path.expanduser(UTM_GROUP_CONTAINER), exist_ok=True)
		return FakeQMPServer(handlers, socket_path=qmp_socket_file("Windows"))

	def test_key_reaches_the_vm_qmp_socket(self):
		handlers = {"input-send-event": lambda request: [reply(request, {})]}
		with self.vm_qmp_server(handlers) as server:
			write_one_vm_config(self.home.name, backend="utm")
			exit_code, _, stderr = self.run_real_cli("key", "win+r")
		self.assertEqual(exit_code, 0, stderr)
		self.assertEqual([request["execute"] for request in server.received], ["qmp_capabilities", "input-send-event", "input-send-event"])
		self.assertEqual([request["arguments"] for request in server.received[1:]], list(combo_to_input_events("win+r")))

	def interrupt_wn(self, signal_number, *argv):
		"""Run wn in its own process, send it ``signal_number`` after the first key press, and return the sent input, exit code, and stderr."""
		write_one_vm_config(self.home.name, backend="utm")
		with self.vm_qmp_server({"input-send-event": lambda request: [reply(request, {})]}) as server:
			process = subprocess.Popen([sys.executable, "-m", "wn", *argv], cwd=REPOSITORY, stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True)
			try:
				deadline = time.monotonic() + PROCESS_TIMEOUT_SECONDS
				while len(server.received) < 2 and time.monotonic() < deadline:
					time.sleep(0.01)
				process.send_signal(signal_number)
				_, stderr = process.communicate(timeout=PROCESS_TIMEOUT_SECONDS)
			finally:
				process.kill()
				process.wait()
		return [request["arguments"] for request in server.received[1:]], process.returncode, stderr

	def test_interrupted_key_is_released(self):
		for signal_number in (signal.SIGINT, signal.SIGHUP, signal.SIGTERM):
			with self.subTest(signal=signal_number):
				sent, exit_code, stderr = self.interrupt_wn(signal_number, "key", "win+ctrl+c", "--hold-ms", INTERRUPTED_HOLD_MS)
				self.assertEqual(sent, list(combo_to_input_events("win+ctrl+c")))
				self.assertEqual(exit_code, -signal.SIGINT)
				self.assertEqual(stderr, "\nwn: canceled\n")

	def test_interrupted_text_is_released(self):
		sent, _, _ = self.interrupt_wn(signal.SIGINT, "type", "HELLO", "--hold-ms", INTERRUPTED_HOLD_MS)
		self.assertEqual(sent, list(combo_to_input_events("shift+h")))

	def screendump_handlers(self):
		container = os.path.expanduser(UTM_GROUP_CONTAINER)
		os.makedirs(container, exist_ok=True)

		def screendump(request):
			with open(os.path.join(container, request["arguments"]["filename"]), "wb") as dump:
				dump.write(b"P6\n1 1\n255\n\x00\x00\x00")
			return [reply(request, {})]
		return {"screendump": screendump}

	def screenshot(self, server, converter):
		write_one_vm_config(self.home.name, backend="utm")
		with mock.patch("wn.screendump.subprocess.run", side_effect=converter):
			return self.run_real_cli("screenshot", os.path.join(self.home.name, "screen.png"))

	def test_screenshot_writes_png_and_prints_its_path(self):
		output = os.path.join(self.home.name, "screen.png")
		commands = []
		def converter(command, **_):
			commands.append(command)
			return subprocess.CompletedProcess(command, 0, stdout="", stderr="")
		with self.vm_qmp_server(self.screendump_handlers()) as server:
			exit_code, stdout, stderr = self.screenshot(server, converter)
		self.assertEqual(exit_code, 0, stderr)
		self.assertEqual(stdout, output + "\n")
		self.assertEqual([request["execute"] for request in server.received], ["qmp_capabilities", "screendump"])
		self.assertEqual(commands[0][-2:], ["--out", output])

	def test_screenshot_reports_a_qmp_error(self):
		handlers = {"screendump": lambda request: [error_reply(request, "GenericError", "no display")]}
		with self.vm_qmp_server(handlers) as server:
			exit_code, _, stderr = self.screenshot(server, lambda command, **_: self.fail("nothing to convert"))
		self.assertEqual(exit_code, 1)
		self.assertIn("wn: error:", stderr)
		self.assertIn("no display", stderr)

	def test_screenshot_reports_a_conversion_error(self):
		def converter(command, **_):
			return subprocess.CompletedProcess(command, 1, stdout="", stderr="Error: unable to write")
		with self.vm_qmp_server(self.screendump_handlers()) as server:
			exit_code, _, stderr = self.screenshot(server, converter)
		self.assertEqual(exit_code, 1)
		self.assertIn("sips could not write", stderr)
		self.assertIn("Error: unable to write", stderr)

	def test_screenshot_needs_an_output_path(self):
		with mock.patch("sys.stderr", io.StringIO()), self.assertRaises(SystemExit) as caught:
			self.run_cli("screenshot")
		self.assertEqual(caught.exception.code, 2)

	def test_status_reports_missing_utmctl(self):
		write_one_vm_config(self.home.name, utmctl_path="/no/such/utmctl")
		exit_code, _, stderr = self.run_real_cli("status")
		self.assertEqual(exit_code, 1)
		self.assertIn("/no/such/utmctl", stderr)


GRAB_LINES = [
	{"type": "grab", "active": True},
	{"type": "down", "keycode": 55, "flags": 0, "ts": 1.0},
	{"type": "up", "keycode": 55, "flags": 0, "ts": 1.0},
]
META_DOWN = {"events": [{"type": "key", "data": {"down": True, "key": {"type": "qcode", "data": "meta_l"}}}]}
META_UP = {"events": [{"type": "key", "data": {"down": False, "key": {"type": "qcode", "data": "meta_l"}}}]}


class GrabCommandTests(CLITestCase):
	def setUp(self):
		super().setUp()
		self.helper_path, self.helper_log = write_fake_helper(self.home.name, GRAB_LINES)
		write_one_vm_config(self.home.name, keygrab_binary=self.helper_path)

	def test_grab_sends_input_events(self):
		exit_code, stdout, stderr = self.run_cli("grab")
		self.assertEqual(exit_code, 0, stderr)
		self.assertEqual(self.qmp_log, [
			("connect", "/fake/qmp-session.sock"),
			("input-send-event", META_DOWN),
			("input-send-event", META_UP),
			("close",),
		])
		self.assertIn("grab on", stdout)

	def test_dry_run_prints_commands_without_connecting(self):
		exit_code, stdout, _ = self.run_cli("grab", "--dry-run")
		self.assertEqual(exit_code, 0)
		commands = [json.loads(line) for line in stdout.splitlines() if line.startswith("{")]
		self.assertEqual(commands, [
			{"execute": "input-send-event", "arguments": META_DOWN},
			{"execute": "input-send-event", "arguments": META_UP},
		])
		self.assertEqual(self.qmp_log, [])
		self.assertEqual(self.backend.calls, [])

	def test_options_reach_helper(self):
		self.run_cli("grab", "--start-released", "--release-hotkey", "control,shift", "--dry-run")
		self.assertEqual(read_log(self.helper_log)[0], ["--release-hotkey", "control,shift", "--start-released"])

	def test_default_release_hotkey(self):
		self.run_cli("grab", "--dry-run")
		self.assertEqual(read_log(self.helper_log)[0], ["--release-hotkey", "control,option,command"])

	def test_missing_helper_is_reported(self):
		write_one_vm_config(self.home.name, keygrab_binary="/no/such/wn-keygrab")
		exit_code, _, stderr = self.run_cli("grab", "--dry-run")
		self.assertEqual(exit_code, 1)
		self.assertIn("cannot run /no/such/wn-keygrab", stderr)

	def test_keycodes_override(self):
		keycodes_path = os.path.join(self.home.name, "keycodes.json")
		with open(keycodes_path, "w") as keycodes_file:
			json.dump({"keycodes": {"55": "meta_r"}}, keycodes_file)
		write_one_vm_config(self.home.name, keygrab_binary=self.helper_path, keygrab_keycodes=keycodes_path)
		_, stdout, _ = self.run_cli("grab", "--dry-run")
		self.assertIn('"meta_r"', stdout)

	def test_keymap_changes_grabbed_keys(self):
		write_one_vm_config(self.home.name, keygrab_binary=self.helper_path, keymap={"meta_l": "meta_r"})
		_, stdout, _ = self.run_cli("grab", "--dry-run")
		self.assertIn('"meta_r"', stdout)
		self.assertNotIn('"meta_l"', stdout)


class UnreachableQMPTests(CLITestCase):
	"""The commands that use QMP, with the real QMP client and no socket at the address."""

	def setUp(self):
		super().setUp()
		self.helper_path, self.helper_log = write_fake_helper(self.home.name, GRAB_LINES)
		self.screenshot_path = os.path.join(self.home.name, "screen.png")
		self.commands = (("key", "ctrl+a"), ("type", "hi"), ("mouse", "click"), ("screenshot", self.screenshot_path), ("grab",))
		self.write_vms("Windows")

	def write_vms(self, default, **settings):
		write_config(self.home.name, {"default_vm": default, "vms": {"Home": {}, "Windows": settings}, "keygrab_binary": self.helper_path})

	def run_cli(self, *argv):
		stdout = io.StringIO()
		stderr = io.StringIO()
		exit_code = main(list(argv), backend_factory=self.backends, qmp_client_factory=qmp_client_for, stdout=stdout, stderr=stderr)
		return exit_code, stdout.getvalue(), stderr.getvalue()

	def assert_each_command_fails(self, message, *options):
		for command in self.commands:
			with self.subTest(command=command):
				self.backend.calls = []
				address = self.backend.session_socket_path if command[0] == "grab" else self.backend.socket_path
				details = "cannot connect to QMP socket {}: [Errno 2] No such file or directory".format(address)
				self.assertEqual(self.run_cli(*command, *options), (1, "", "wn: error: {}\n".format(message.format(details=details))))
				self.assertEqual(self.backend.calls.count(("status",)), 1)
		self.assertFalse(os.path.exists(self.screenshot_path))
		self.assertFalse(os.path.exists(self.helper_log))

	def test_stopped(self):
		self.backend.state = "stopped"
		self.assert_each_command_fails("Windows is stopped. Start it with wn start")

	def test_paused(self):
		self.backend.state = "paused"
		self.assert_each_command_fails("Windows is paused. Resume it with wn start")

	def test_starting(self):
		self.backend.state = "starting"
		self.assert_each_command_fails("Windows is starting, and wn cannot reach its control socket. Try again in a few seconds. Details: {details}")

	def test_running(self):
		self.assert_each_command_fails("Windows is running, but wn cannot reach its control socket. If wn did not create this VM, it has no control socket yet. To add one, run wn stop, run wn update-vm-args --qmp, quit UTM and open it again, then run wn start. Details: {details}")

	def test_hints_name_a_vm_that_is_not_the_default(self):
		self.write_vms("Home")
		for state, message in (
			("stopped", "Windows is stopped. Start it with wn start Windows"),
			("paused", "Windows is paused. Resume it with wn start Windows"),
			("running", "Windows is running, but wn cannot reach its control socket. If wn did not create this VM, it has no control socket yet. To add one, run wn stop Windows, run wn update-vm-args --vm Windows --qmp, quit UTM and open it again, then run wn start Windows. Details: {details}"),
		):
			with self.subTest(state=state):
				self.backend.state = state
				self.assert_each_command_fails(message, "--vm", "Windows")

	def test_configured_address(self):
		for address, reason in (("/no/such.sock", "[Errno 2] No such file or directory"), ("tcp:127.0.0.1:{}".format(unused_port()), "[Errno 61] Connection refused")):
			self.write_vms("Windows", qmp_socket=address)
			for state, message in (
				("stopped", "Windows is stopped. Start it with wn start"),
				("running", "Windows is running, but wn cannot reach its control socket. Check the qmp_socket setting of Windows in {}, or remove it to use the default socket. Details: cannot connect to QMP socket {}: {}".format(config_path(), address, reason)),
			):
				with self.subTest(address=address, state=state):
					self.backend.state = state
					self.assertEqual(self.run_cli("key", "a"), (1, "", "wn: error: {}\n".format(message)))

	def test_status_error_is_shown(self):
		self.backend.in_utm = False
		self.assert_each_command_fails("UTM has no VM named 'Windows'")

	def test_dry_run_does_not_ask_for_the_state(self):
		self.backend.state = "stopped"
		for command in (("key", "a"), ("type", "a"), ("mouse", "click"), ("grab",)):
			with self.subTest(command=command):
				self.assertEqual(self.run_cli(*command, "--dry-run")[0], 0)
		self.assertEqual(self.backend.calls, [])


OLD_ARGUMENTS = ["-qmp", "tcp:127.0.0.1:4444,server=on,wait=off", "-audiodev", "coreaudio,id=ca0,out.buffer-length=20000", "-device", "intel-hda", "-device", "hda-output,audiodev=ca0"]


TUNED_ARGUMENTS = OLD_ARGUMENTS[:2] + ["-qmp", "tcp:127.0.0.1:4445,server=on,wait=off"] + [
	"-audiodev", "coreaudio,id=ca0,timer-period=2500,out.buffer-length=5000,out.buffer-count=3,out.frequency=48000,out.fixed-settings=on",
	"-device", "intel-hda", "-device", "hda-output,audiodev=ca0",
]


class UpdateVMArgsTests(CLITestCase):
	def setUp(self):
		super().setUp()
		self.bundle = os.path.join(self.home.name, "Windows.utm")
		os.makedirs(self.bundle)
		self.plist_path = os.path.join(self.bundle, "config.plist")
		with open(self.plist_path, "wb") as plist_file:
			plistlib.dump({"Information": {"Name": "Windows"}, "QEMU": {"AdditionalArguments": OLD_ARGUMENTS, "UEFIBoot": True}}, plist_file)
		self.backend.state = "stopped"

	def read_plist(self):
		with open(self.plist_path, "rb") as plist_file:
			return plistlib.load(plist_file)

	def test_qmp_moves_the_servers_to_unix_sockets(self):
		exit_code, stdout, stderr = self.run_cli("update-vm-args", "--bundle", self.bundle, "--qmp")
		self.assertEqual(exit_code, 0, stderr)
		config = self.read_plist()
		self.assertEqual(config["QEMU"]["AdditionalArguments"], ["-qmp", "unix:wn-Windows.qmp,server=on,wait=off", "-qmp", "unix:wn-Windows-session.qmp,server=on,wait=off"] + OLD_ARGUMENTS[2:])
		self.assertTrue(config["QEMU"]["UEFIBoot"])
		self.assertIn("wn-Windows-session.qmp", stdout)

	def test_audio_args_replace_audio_block(self):
		audio_args = "-audiodev coreaudio,id=ca0,timer-period=2500 -device intel-hda -device hda-output,audiodev=ca0"
		exit_code, stdout, stderr = self.run_cli("update-vm-args", "--bundle", self.bundle, "--audio-args", audio_args)
		self.assertEqual(exit_code, 0, stderr)
		arguments = self.read_plist()["QEMU"]["AdditionalArguments"]
		self.assertEqual(arguments, OLD_ARGUMENTS[:2] + audio_args.split())
		self.assertIn("+-audiodev coreaudio,id=ca0,timer-period=2500", stdout)
		self.assertIn("--audiodev coreaudio,id=ca0,out.buffer-length=20000", stdout)

	def test_extra_args_follow_audio_args(self):
		exit_code, stdout, stderr = self.run_cli("update-vm-args", "--bundle", self.bundle, "--audio-args", "-device intel-hda", "--extra-args", "-device virtio-keyboard-pci,id=vkbd")
		self.assertEqual(exit_code, 0, stderr)
		self.assertEqual(self.read_plist()["QEMU"]["AdditionalArguments"][2:], ["-device", "intel-hda", "-device", "virtio-keyboard-pci,id=vkbd"])
		self.assertIn("vkbd", stdout)

	def test_default_bundle_path_uses_vm_name(self):
		with mock.patch("wn.cli.update_additional_arguments", return_value=([], [])) as update:
			self.assertEqual(self.run_cli("update-vm-args")[0], 0)
		expected = os.path.join(self.home.name, "Library", "Containers", "com.utmapp.UTM", "Data", "Documents", "Windows.utm")
		self.assertEqual(update.call_args.args[0], expected)

	def add_memory_size(self, memory_mib):
		config = self.read_plist()
		config["System"] = {"MemorySize": memory_mib}
		with open(self.plist_path, "wb") as plist_file:
			plistlib.dump(config, plist_file)
		os.makedirs(os.path.join(self.bundle, "Data"))
		os.makedirs(self.group_container)

	@property
	def group_container(self):
		return os.path.join(self.home.name, "Library", "Group Containers", "WDNLXAD4W8.com.utmapp.UTM")

	def test_battery_adds_the_nvdimm_and_prepares_the_file(self):
		self.add_memory_size(8192)
		exit_code, stdout, stderr = self.run_cli("update-vm-args", "--bundle", self.bundle, "--battery")
		self.assertEqual(exit_code, 0, stderr)
		path = os.path.join(self.group_container, "wn-battery-Windows.bin")
		arguments = self.read_plist()["QEMU"]["AdditionalArguments"]
		self.assertIn("memory-backend-file,id=wnbattery,share=on,mem-path=wn-battery-Windows.bin,size=1M", arguments)
		self.assertIn("maxmem=8193M,slots=1", arguments)
		with open(path, "rb") as data_file:
			self.assertEqual(data_file.read(4), b"WNBT")
		self.assertIn(path, stdout)

	def test_battery_keeps_an_existing_file(self):
		self.add_memory_size(8192)
		path = os.path.join(self.group_container, "wn-battery-Windows.bin")
		with open(path, "wb") as data_file:
			data_file.write(b"keep")
		self.assertEqual(self.run_cli("update-vm-args", "--bundle", self.bundle, "--battery")[0], 0)
		with open(path, "rb") as data_file:
			self.assertEqual(data_file.read(4), b"keep")

	def test_battery_uses_the_configured_file(self):
		self.add_memory_size(4096)
		path = os.path.join(self.home.name, "battery.bin")
		write_one_vm_config(self.home.name, vm={"battery_file": path})
		exit_code, _, stderr = self.run_cli("update-vm-args", "--bundle", self.bundle, "--battery")
		self.assertEqual(exit_code, 0, stderr)
		self.assertIn("memory-backend-file,id=wnbattery,share=on,mem-path={},size=1M".format(path), self.read_plist()["QEMU"]["AdditionalArguments"])
		self.assertTrue(os.path.exists(path))

	def write_arguments(self, arguments):
		config = self.read_plist()
		config["QEMU"]["AdditionalArguments"] = arguments
		with open(self.plist_path, "wb") as plist_file:
			plistlib.dump(config, plist_file)

	def test_no_flags_keeps_custom_audio(self):
		self.write_arguments(TUNED_ARGUMENTS)
		with open(self.plist_path, "rb") as plist_file:
			original = plist_file.read()
		exit_code, stdout, stderr = self.run_cli("update-vm-args", "--bundle", self.bundle)
		self.assertEqual(exit_code, 0, stderr)
		with open(self.plist_path, "rb") as plist_file:
			self.assertEqual(plist_file.read(), original)
		self.assertIn("did not change", stdout)

	def test_battery_keeps_custom_audio_and_prints_a_diff(self):
		self.add_memory_size(8192)
		self.write_arguments(TUNED_ARGUMENTS)
		exit_code, stdout, stderr = self.run_cli("update-vm-args", "--bundle", self.bundle, "--battery")
		self.assertEqual(exit_code, 0, stderr)
		arguments = self.read_plist()["QEMU"]["AdditionalArguments"]
		self.assertEqual(arguments[:len(TUNED_ARGUMENTS)], TUNED_ARGUMENTS)
		self.assertIn("+-machine nvdimm=on", stdout)
		self.assertNotIn("\n-", stdout.split("+++", 1)[1])

	def test_no_battery_removes_the_nvdimm(self):
		self.add_memory_size(8192)
		self.write_arguments(TUNED_ARGUMENTS)
		self.assertEqual(self.run_cli("update-vm-args", "--bundle", self.bundle, "--battery")[0], 0)
		exit_code, stdout, stderr = self.run_cli("update-vm-args", "--bundle", self.bundle, "--no-battery")
		self.assertEqual(exit_code, 0, stderr)
		self.assertEqual(self.read_plist()["QEMU"]["AdditionalArguments"], TUNED_ARGUMENTS)
		self.assertIn("--machine nvdimm=on", stdout)

	def test_hints_name_the_command_that_started_wn(self):
		with mock.patch("wn.invocation._command", "python3 -m wn"):
			exit_code, stdout, stderr = self.run_cli("update-vm-args", "--bundle", self.bundle, "--camera")
		self.assertEqual(exit_code, 0, stderr)
		self.assertIn("python3 -m wn agent --install", stdout)

	def test_camera_adds_the_usb_webcam_and_turns_it_on_in_the_config(self):
		exit_code, stdout, stderr = self.run_cli("update-vm-args", "--bundle", self.bundle, "--camera")
		self.assertEqual(exit_code, 0, stderr)
		arguments = self.read_plist()["QEMU"]["AdditionalArguments"]
		self.assertEqual(arguments[len(OLD_ARGUMENTS):], [
			"-device", "qemu-xhci,id=wncam-xhci",
			"-chardev", "socket,id=wncam,path=wn-Windows-camera.sock,server=on,wait=off",
			"-device", "usb-redir,chardev=wncam,id=wncam0,bus=wncam-xhci.0",
		])
		with open(os.path.join(self.home.name, ".config", "wn", "config.json")) as config_file:
			self.assertTrue(json.load(config_file)["vms"]["Windows"]["camera"])
		self.assertIn("wn agent --install", stdout)

	def test_no_camera_removes_the_usb_webcam(self):
		self.assertEqual(self.run_cli("update-vm-args", "--bundle", self.bundle, "--camera")[0], 0)
		exit_code, _, stderr = self.run_cli("update-vm-args", "--bundle", self.bundle, "--no-camera")
		self.assertEqual(exit_code, 0, stderr)
		self.assertEqual(self.read_plist()["QEMU"]["AdditionalArguments"], OLD_ARGUMENTS)
		with open(os.path.join(self.home.name, ".config", "wn", "config.json")) as config_file:
			self.assertFalse(json.load(config_file)["vms"]["Windows"]["camera"])

	def test_no_camera_with_battery_sync_on_says_to_install_the_agent_again(self):
		_, stdout, _ = self.run_cli("update-vm-args", "--bundle", self.bundle, "--no-camera")
		self.assertIn("wn agent --install", stdout)
		self.assertNotIn("--uninstall", stdout)

	def test_no_camera_with_battery_sync_off_says_to_uninstall_the_agent(self):
		write_one_vm_config(self.home.name, vm={"camera": True, "battery_sync": False})
		exit_code, stdout, stderr = self.run_cli("update-vm-args", "--bundle", self.bundle, "--no-camera")
		self.assertEqual(exit_code, 0, stderr)
		self.assertIn("wn agent --uninstall", stdout)
		self.assertNotIn("--install", stdout)

	def test_no_camera_with_battery_sync_off_and_shares_keeps_the_agent(self):
		share = share_item()
		write_one_vm_config(self.home.name, vm={"camera": True, "battery_sync": False}, shares=[share])
		exit_code, stdout, stderr = self.run_cli("update-vm-args", "--bundle", self.bundle, "--no-camera")
		self.assertEqual(exit_code, 0, stderr)
		self.assertIn("wn agent --install", stdout)
		self.assertNotIn("--uninstall", stdout)

	def read_config(self):
		with open(os.path.join(self.home.name, ".config", "wn", "config.json")) as config_file:
			return json.load(config_file)

	def test_camera_for_a_vm_not_in_the_config_warns_and_leaves_the_config(self):
		write_one_vm_config(self.home.name, "Other")
		exit_code, stdout, stderr = self.run_cli("update-vm-args", "--bundle", self.bundle, "--camera")
		self.assertEqual(exit_code, 0, stderr)
		self.assertIn("usb-redir,chardev=wncam,id=wncam0,bus=wncam-xhci.0", self.read_plist()["QEMU"]["AdditionalArguments"])
		self.assertEqual(self.read_config(), {"default_vm": "Other", "vms": {"Other": {}}})
		self.assertIn("Warning: VM 'Windows' is not in vms in {}, so update-vm-args did not set camera for it. Run wn default Windows to add it".format(
			os.path.join(self.home.name, ".config", "wn", "config.json")), stdout)
		self.assertNotIn("Set camera to", stdout)

	def test_no_camera_for_a_vm_not_in_the_config_leaves_the_config(self):
		self.assertEqual(self.run_cli("update-vm-args", "--bundle", self.bundle, "--camera")[0], 0)
		write_one_vm_config(self.home.name, "Other", vm={"camera": True})
		exit_code, stdout, stderr = self.run_cli("update-vm-args", "--bundle", self.bundle, "--no-camera")
		self.assertEqual(exit_code, 0, stderr)
		self.assertEqual(self.read_plist()["QEMU"]["AdditionalArguments"], OLD_ARGUMENTS)
		self.assertEqual(self.read_config(), {"default_vm": "Other", "vms": {"Other": {"camera": True}}})
		self.assertIn("Warning: VM 'Windows' is not in vms in", stdout)

	def test_camera_for_a_second_vm_sets_its_entry(self):
		write_config(self.home.name, {"default_vm": "Windows", "vms": {"Windows": {}, "Other": {}}})
		bundle = os.path.join(self.home.name, "Other.utm")
		os.makedirs(bundle)
		with open(os.path.join(bundle, "config.plist"), "wb") as plist_file:
			plistlib.dump({"Information": {"Name": "Other"}, "QEMU": {"AdditionalArguments": OLD_ARGUMENTS, "UEFIBoot": True}}, plist_file)
		self.backends["Other"].state = "stopped"
		exit_code, stdout, stderr = self.run_cli("update-vm-args", "--bundle", bundle, "--camera")
		self.assertEqual(exit_code, 0, stderr)
		self.assertEqual(self.read_config()["vms"], {"Windows": {}, "Other": {"camera": True}})
		self.assertIn("Set camera to true", stdout)

	def test_next_step_names_a_vm_that_is_not_the_default(self):
		write_config(self.home.name, {"default_vm": "Windows", "vms": {"Windows": {}, "Other": {}}})
		bundle = os.path.join(self.home.name, "Other.utm")
		os.makedirs(bundle)
		with open(os.path.join(bundle, "config.plist"), "wb") as plist_file:
			plistlib.dump({"Information": {"Name": "Other"}, "QEMU": {"AdditionalArguments": OLD_ARGUMENTS, "UEFIBoot": True}}, plist_file)
		self.backends["Other"].state = "stopped"
		exit_code, stdout, stderr = self.run_cli("update-vm-args", "--bundle", bundle, "--qmp")
		self.assertEqual(exit_code, 0, stderr)
		self.assertIn("Next: quit UTM and open it again so it reads the new arguments, then run wn start Other\n", stdout)

	def test_bundle_with_the_matching_vm_option(self):
		exit_code, _, stderr = self.run_cli("update-vm-args", "--vm", "Windows", "--bundle", self.bundle, "--qmp")
		self.assertEqual(exit_code, 0, stderr)
		self.assertNotEqual(self.read_plist()["QEMU"]["AdditionalArguments"], OLD_ARGUMENTS)

	def test_bundle_of_a_vm_that_is_not_registered(self):
		bundle = os.path.join(self.home.name, "Lab.utm")
		os.makedirs(bundle)
		with open(os.path.join(bundle, "config.plist"), "wb") as plist_file:
			plistlib.dump({"Information": {"Name": "Lab"}, "QEMU": {"AdditionalArguments": OLD_ARGUMENTS, "UEFIBoot": True}}, plist_file)
		self.backends["Lab"].state = "stopped"
		before = self.read_config()
		exit_code, stdout, stderr = self.run_cli("update-vm-args", "--bundle", bundle, "--qmp")
		self.assertEqual(exit_code, 0, stderr)
		self.assertIn("Updated {}".format(os.path.join(bundle, "config.plist")), stdout)
		self.assertIn(("status",), self.backends["Lab"].calls)
		self.assertNotIn(("status",), self.backend.calls)
		self.assertEqual(self.read_config(), before)

	def test_camera_with_the_agent_running_says_the_agent_picks_it_up(self):
		install_agent_file()
		os.makedirs(os.path.dirname(pid_file_path()), exist_ok=True)
		with open(pid_file_path(), "w") as pid_file:
			pid_file.write(str(os.getpid()))
		with mock.patch("wn.agent.subprocess.run", side_effect=AssertionError("launchctl was called")):
			_, stdout, _ = self.run_cli("update-vm-args", "--bundle", self.bundle, "--camera")
		self.assertIn("Set camera to true in {}. The wn agent picks up the change within 30 s\n".format(os.path.join(self.home.name, ".config", "wn", "config.json")), stdout)
		self.assertNotIn("--install", stdout)

	def test_camera_starts_a_stopped_agent(self):
		install_agent_file()
		with mock.patch("wn.agent.subprocess.run", side_effect=stopped_launchctl) as run:
			_, stdout, _ = self.run_cli("update-vm-args", "--bundle", self.bundle, "--camera")
		self.assertIn("Set camera to true in {}. The wn agent picks up the change within 30 s\n".format(os.path.join(self.home.name, ".config", "wn", "config.json")), stdout)
		self.assertTrue(stdout.endswith("then run wn start\nStarted com.wn.agent with launchctl kickstart\n"), stdout)
		self.assertEqual(run.call_args.args[0][:2], ["/bin/launchctl", "kickstart"])

	def update_with_stopped_agent(self, *flags, launchctl=stopped_launchctl):
		"""Run update-vm-args with the agent installed and stopped. Return the exit code, stdout, stderr, and the number of times launchctl started the agent."""
		if not os.path.exists(launch_agent_path()):
			install_agent_file()
		with mock.patch("wn.agent.subprocess.run", side_effect=launchctl) as run:
			result = self.run_cli("update-vm-args", "--bundle", self.bundle, *flags)
		return result + (sum(call.args[0][1] in ("kickstart", "bootstrap") for call in run.call_args_list),)

	def test_two_settings_start_the_agent_once(self):
		self.add_memory_size(8192)
		exit_code, stdout, stderr, starts = self.update_with_stopped_agent("--battery", "--camera")
		self.assertEqual((exit_code, stderr, starts), (0, "", 1))
		self.assertEqual(self.read_config()["vms"]["Windows"], {"battery_sync": True, "camera": True})
		self.assertEqual(stdout.count("Started com.wn.agent"), 1)
		self.assertTrue(stdout.endswith("then run wn start\nStarted com.wn.agent with launchctl kickstart\n"), stdout)

	def test_failed_agent_start_keeps_both_settings_and_the_output(self):
		self.add_memory_size(8192)
		exit_code, stdout, stderr, starts = self.update_with_stopped_agent("--battery", "--camera", launchctl=failing_launchctl)
		self.assertEqual((exit_code, starts), (0, 1))
		self.assertEqual(stderr, "wn: warning: the settings are saved, but the agent did not start: launchctl kickstart failed with exit code 5: Input/output error. Run wn agent start\n")
		self.assertEqual(self.read_config()["vms"]["Windows"], {"battery_sync": True, "camera": True})
		self.assertIn("+-device usb-redir,", stdout)
		self.assertTrue(stdout.endswith("then run wn start\n"), stdout)

	def test_unchanged_arguments_still_start_the_agent_once(self):
		self.add_memory_size(8192)
		self.assertEqual(self.run_cli("update-vm-args", "--bundle", self.bundle, "--battery", "--camera")[0], 0)
		exit_code, stdout, stderr, starts = self.update_with_stopped_agent("--battery", "--camera")
		self.assertEqual((exit_code, stderr, starts), (0, "", 1))
		self.assertTrue(stdout.endswith("did not change\nStarted com.wn.agent with launchctl kickstart\n"), stdout)
		exit_code, stdout, stderr, starts = self.update_with_stopped_agent("--battery", "--camera", launchctl=failing_launchctl)
		self.assertEqual((exit_code, starts), (0, 1))
		self.assertTrue(stdout.endswith("did not change\n"), stdout)
		self.assertIn("Run wn agent start", stderr)

	def test_turning_settings_off_does_not_start_the_agent(self):
		for flags in (("--no-battery",), ("--no-camera",), ("--no-battery", "--no-camera")):
			with self.subTest(flags=flags):
				write_config(self.home.name, {"default_vm": "Windows", "vms": {"Windows": {"battery_sync": True, "camera": True}, "Other": {"camera": True}}})
				exit_code, _, stderr, starts = self.update_with_stopped_agent(*flags)
				self.assertEqual((exit_code, stderr, starts), (0, "", 0))

	def test_one_setting_on_and_one_off_starts_the_agent_once(self):
		self.add_memory_size(8192)
		for flags in (("--battery", "--no-camera"), ("--no-battery", "--camera")):
			with self.subTest(flags=flags):
				exit_code, _, stderr, starts = self.update_with_stopped_agent(*flags)
				self.assertEqual((exit_code, stderr, starts), (0, "", 1))

	def test_settings_for_a_vm_not_in_the_config_do_not_start_the_agent(self):
		self.add_memory_size(8192)
		write_one_vm_config(self.home.name, "Other", vm={"camera": True})
		exit_code, _, stderr, starts = self.update_with_stopped_agent("--battery", "--camera")
		self.assertEqual((exit_code, stderr, starts), (0, "", 0))

	def test_other_arguments_do_not_start_the_agent(self):
		write_one_vm_config(self.home.name, vm={"camera": True})
		exit_code, _, stderr, starts = self.update_with_stopped_agent("--qmp")
		self.assertEqual((exit_code, stderr, starts), (0, "", 0))

	def test_battery_turns_battery_sync_on(self):
		self.add_memory_size(8192)
		write_one_vm_config(self.home.name, vm={"battery_sync": False})
		exit_code, stdout, stderr = self.run_cli("update-vm-args", "--bundle", self.bundle, "--battery")
		self.assertEqual(exit_code, 0, stderr)
		self.assertEqual(self.read_config()["vms"]["Windows"], {"battery_sync": True})
		self.assertIn("Set battery_sync to true in {}. Run wn agent --install so the agent starts".format(os.path.join(self.home.name, ".config", "wn", "config.json")), stdout)

	def test_no_battery_turns_battery_sync_off(self):
		write_one_vm_config(self.home.name, vm={"camera": True, "battery_sync": True})
		exit_code, stdout, stderr = self.run_cli("update-vm-args", "--bundle", self.bundle, "--no-battery")
		self.assertEqual(exit_code, 0, stderr)
		self.assertEqual(self.read_config()["vms"]["Windows"], {"battery_sync": False, "camera": True})
		self.assertIn("Set battery_sync to false", stdout)

	def test_no_battery_with_nothing_left_says_to_uninstall_the_agent(self):
		write_one_vm_config(self.home.name, vm={"battery_sync": True})
		_, stdout, _ = self.run_cli("update-vm-args", "--bundle", self.bundle, "--no-battery")
		self.assertIn("Set battery_sync to false in {}. No VM has battery_sync, camera, clipboard, or shares".format(os.path.join(self.home.name, ".config", "wn", "config.json")), stdout)

	def test_battery_for_a_vm_not_in_the_config_warns_and_leaves_the_config(self):
		self.add_memory_size(8192)
		write_one_vm_config(self.home.name, "Other")
		exit_code, stdout, stderr = self.run_cli("update-vm-args", "--bundle", self.bundle, "--battery")
		self.assertEqual(exit_code, 0, stderr)
		self.assertEqual(self.read_config(), {"default_vm": "Other", "vms": {"Other": {}}})
		self.assertIn("Warning: VM 'Windows' is not in vms in {}, so update-vm-args did not set battery_sync for it. Run wn default Windows to add it".format(
			os.path.join(self.home.name, ".config", "wn", "config.json")), stdout)

	def test_warning_quotes_a_vm_name_with_a_space(self):
		bundle = os.path.join(self.home.name, "My VM.utm")
		os.makedirs(bundle)
		with open(os.path.join(bundle, "config.plist"), "wb") as plist_file:
			plistlib.dump({"Information": {"Name": "My VM"}, "QEMU": {"AdditionalArguments": OLD_ARGUMENTS, "UEFIBoot": True}}, plist_file)
		self.backends["My VM"].state = "stopped"
		exit_code, stdout, stderr = self.run_cli("update-vm-args", "--bundle", bundle, "--camera")
		self.assertEqual(exit_code, 0, stderr)
		self.assertIn("so update-vm-args did not set camera for it. Run wn default 'My VM' to add it", stdout)

	def test_camera_for_the_configured_vm_has_no_warning(self):
		_, stdout, _ = self.run_cli("update-vm-args", "--bundle", self.bundle, "--camera")
		self.assertNotIn("Warning", stdout)

	def test_camera_flags_are_exclusive(self):
		with self.assertRaises(SystemExit):
			self.run_cli("update-vm-args", "--camera", "--no-camera")

	def test_refuses_running_vm(self):
		self.backend.state = "running"
		exit_code, _, stderr = self.run_cli("update-vm-args", "--bundle", self.bundle)
		self.assertEqual(exit_code, 1)
		self.assertIn("stop", stderr)
		self.assertEqual(self.read_plist()["QEMU"]["AdditionalArguments"], OLD_ARGUMENTS)


class DisplayCommandTests(CLITestCase):
	def setUp(self):
		super().setUp()
		directory = os.path.join(self.home.name, "Library", "Containers", "com.utmapp.UTM", "Data", "Documents")
		os.makedirs(directory)
		self.bundle = os.path.join(directory, "Windows.utm")
		os.makedirs(self.bundle)
		self.plist_path = os.path.join(self.bundle, "config.plist")
		self.write_plist([], ["-device", "ramfb", "-device", "virtio-keyboard-pci,id=vkbd"])
		self.backend.state = "stopped"

	def write_plist(self, displays, arguments):
		with open(self.plist_path, "wb") as plist_file:
			plistlib.dump({"Information": {"Name": "Windows"}, "Display": displays, "QEMU": {"AdditionalArguments": arguments}}, plist_file)

	def read_plist(self):
		with open(self.plist_path, "rb") as plist_file:
			return plistlib.load(plist_file)

	def test_show_headless(self):
		self.backend.state = "running"
		exit_code, stdout, stderr = self.run_cli("display")
		self.assertEqual(exit_code, 0, stderr)
		self.assertIn("Windows: headless", stdout)
		self.assertIn("wn display on", stdout)

	def test_on_then_off(self):
		exit_code, stdout, stderr = self.run_cli("display", "on")
		self.assertEqual(exit_code, 0, stderr)
		config = self.read_plist()
		self.assertEqual(config["Display"][0]["Hardware"], "virtio-gpu-pci")
		self.assertEqual(config["QEMU"]["AdditionalArguments"], ["-device", "virtio-keyboard-pci,id=vkbd"])
		self.assertIn("display window on (virtio-gpu-pci)", stdout)
		self.assertIn("quit UTM and open it again", stdout)
		_, stdout, _ = self.run_cli("display")
		self.assertIn("display window on (virtio-gpu-pci)", stdout)
		exit_code, stdout, stderr = self.run_cli("display", "off")
		self.assertEqual(exit_code, 0, stderr)
		config = self.read_plist()
		self.assertEqual(config["Display"], [])
		self.assertEqual(config["QEMU"]["AdditionalArguments"], ["-device", "ramfb", "-device", "virtio-keyboard-pci,id=vkbd"])
		self.assertIn("Windows: headless", stdout)

	def test_on_with_hardware(self):
		self.assertEqual(self.run_cli("display", "on", "--hardware", "ramfb")[0], 0)
		self.assertEqual(self.read_plist()["Display"][0]["Hardware"], "ramfb")

	def test_hardware_needs_on(self):
		with self.assertRaises(SystemExit):
			with mock.patch("sys.stderr", io.StringIO()):
				self.run_cli("display", "off", "--hardware", "ramfb")

	def test_already_headless(self):
		exit_code, stdout, _ = self.run_cli("display", "off")
		self.assertEqual(exit_code, 0)
		self.assertIn("already headless. Nothing changed", stdout)
		self.assertNotIn("quit UTM", stdout)

	def test_running_vm_is_refused(self):
		self.backend.state = "running"
		exit_code, _, stderr = self.run_cli("display", "on")
		self.assertEqual(exit_code, 1)
		self.assertIn("VM 'Windows' is running. Run wn stop", stderr)
		self.assertEqual(self.read_plist()["Display"], [])

	def test_missing_bundle(self):
		os.remove(self.plist_path)
		exit_code, _, stderr = self.run_cli("display")
		self.assertEqual(exit_code, 1)
		self.assertIn("cannot find the UTM bundle of VM 'Windows'", stderr)

	def test_named_vm(self):
		write_config(self.home.name, {"default_vm": "Work", "vms": {"Work": {}, "Windows": {}}})
		exit_code, stdout, stderr = self.run_cli("display", "on", "Windows")
		self.assertEqual(exit_code, 0, stderr)
		self.assertIn("wn start Windows", stdout)

	def test_lone_name_shows_that_vm(self):
		write_config(self.home.name, {"default_vm": "Work", "vms": {"Work": {}, "Windows": {}}})
		exit_code, stdout, stderr = self.run_cli("display", "Windows")
		self.assertEqual(exit_code, 0, stderr)
		self.assertIn("Windows: headless", stdout)

	def test_bad_state_with_name(self):
		with self.assertRaises(SystemExit):
			with mock.patch("sys.stderr", io.StringIO()) as stderr:
				self.run_cli("display", "Work", "Windows")
		self.assertIn("invalid choice: 'Work'", stderr.getvalue())

	def test_lone_on_is_the_state_even_with_a_vm_named_on(self):
		write_config(self.home.name, {"default_vm": "Windows", "vms": {"on": {}, "Windows": {}}})
		exit_code, stdout, stderr = self.run_cli("display", "on")
		self.assertEqual(exit_code, 0, stderr)
		self.assertIn("Windows: display window on", stdout)


class DeleteCommandTests(CLITestCase):
	def setUp(self):
		super().setUp()
		self.backend.state = "stopped"
		self.battery = default_battery_file("Windows")
		os.makedirs(os.path.dirname(self.battery), exist_ok=True)
		with open(self.battery, "w"):
			pass

	def config_values(self):
		with open(os.path.join(self.home.name, ".config", "wn", "config.json")) as config_file:
			return json.load(config_file)

	def test_yes_deletes_the_vm_its_files_and_its_settings(self):
		write_one_vm_config(self.home.name, vm={"camera": True}, shares=[share_item()])
		exit_code, stdout, stderr = self.run_cli("delete", "--yes")
		self.assertEqual(exit_code, 0, stderr)
		self.assertIn(("delete",), self.backend.calls)
		self.assertFalse(os.path.exists(self.battery))
		self.assertEqual(self.config_values(), {"vms": {}})
		self.assertIn("Removed the VM Windows in UTM, with its disk\n", stdout)

	def test_running_vm_is_refused(self):
		self.backend.state = "running"
		exit_code, _, stderr = self.run_cli("delete", "--yes")
		self.assertEqual(exit_code, 1)
		self.assertIn("Windows is running. Stop it first with wn stop", stderr)
		self.assertNotIn(("delete",), self.backend.calls)
		self.assertTrue(os.path.exists(self.battery))

	def test_running_vm_that_is_not_the_default_is_named(self):
		write_config(self.home.name, {"default_vm": "Windows", "vms": {"Windows": {}, "My VM": {}}})
		exit_code, _, stderr = self.run_cli("delete", "My VM", "--yes")
		self.assertEqual(exit_code, 1)
		self.assertEqual(stderr, "wn: error: My VM is running. Stop it first with wn stop 'My VM'\n")

	def test_no_keeps_everything(self):
		exit_code, stdout, _ = self.run_cli("delete", stdin=TerminalInput("n\n"))
		self.assertEqual(exit_code, 1)
		self.assertIn("Delete these? [y/N]: Windows: not deleted\n", stdout)
		self.assertNotIn(("delete",), self.backend.calls)
		self.assertTrue(os.path.exists(self.battery))

	def test_yes_answer_deletes(self):
		exit_code, _, stderr = self.run_cli("delete", stdin=TerminalInput("y\n"))
		self.assertEqual(exit_code, 0, stderr)
		self.assertIn(("delete",), self.backend.calls)

	def test_without_terminal_needs_yes(self):
		exit_code, _, stderr = self.run_cli("delete", stdin=io.StringIO("y\n"))
		self.assertEqual(exit_code, 1)
		self.assertIn("Add --yes", stderr)
		self.assertNotIn(("delete",), self.backend.calls)

	def test_another_vm_keeps_the_default_vm_and_other_shares(self):
		other = share_item(name="Other", vm="Other", mac_path="/Users/c/Other", vm_path="C:\\Users\\c\\Other", port=FIRST_PORT + 1)
		write_one_vm_config(self.home.name, shares=[share_item(), other])
		self.backends["Other"].state = "stopped"
		exit_code, _, stderr = self.run_cli("delete", "Other", "--yes")
		self.assertEqual(exit_code, 0, stderr)
		self.assertEqual(self.config_values(), {"default_vm": "Windows", "vms": {"Windows": {}}, "shares": [share_item()]})
		self.assertTrue(os.path.exists(self.battery))

	def test_vm_unknown_to_utm_still_removes_its_files(self):
		self.backend.in_utm = False
		exit_code, stdout, stderr = self.run_cli("delete", "--yes")
		self.assertEqual(exit_code, 0, stderr)
		self.assertIn("UTM has no VM named Windows\n", stdout)
		self.assertNotIn(("status",), self.backend.calls)
		self.assertFalse(os.path.exists(self.battery))

	def test_all_removes_every_vm_the_support_folder_and_the_config(self):
		write_config(self.home.name, {"default_vm": "Windows", "vms": {"Windows": {}, "Work": {}}})
		self.backends["Work"].state = "stopped"
		support = os.path.join(self.home.name, "Library", "Application Support", "wn")
		os.makedirs(os.path.join(support, "downloads"))
		exit_code, stdout, stderr = self.run_cli("delete", "--all", "--yes")
		self.assertEqual(exit_code, 0, stderr)
		self.assertTrue(stdout.startswith("VMs: Windows, Work\nwn delete removes:\n"))
		self.assertIn(("delete",), self.backend.calls)
		self.assertIn(("delete",), self.backends["Work"].calls)
		self.assertFalse(os.path.exists(support))
		self.assertFalse(os.path.exists(self.battery))
		self.assertFalse(os.path.exists(os.path.join(self.home.name, ".config", "wn", "config.json")))

	def test_all_leaves_vms_that_the_config_does_not_list(self):
		write_one_vm_config(self.home.name)
		lab = self.backends["Lab"]
		lab.state = "stopped"
		exit_code, stdout, stderr = self.run_cli("delete", "--all", "--yes")
		self.assertEqual(exit_code, 0, stderr)
		self.assertIn(("delete",), self.backend.calls)
		self.assertNotIn("Lab", stdout)
		self.assertEqual(lab.calls, [])
		self.assertTrue(lab.in_utm)

	def test_all_without_vms_removes_the_agent_the_folder_and_the_config(self):
		write_config(self.home.name, {"vms": {}})
		support = os.path.join(self.home.name, "Library", "Application Support", "wn")
		os.makedirs(support)
		os.makedirs(os.path.dirname(launch_agent_path()))
		with open(launch_agent_path(), "w"):
			pass
		with mock.patch("wn.vm_delete.uninstall_launch_agent") as uninstall:
			exit_code, stdout, stderr = self.run_cli("delete", "--all", "--yes")
		self.assertEqual(exit_code, 0, stderr)
		self.assertTrue(stdout.startswith("wn delete removes:\n"))
		uninstall.assert_called_once_with()
		self.assertFalse(os.path.exists(support))
		self.assertFalse(os.path.exists(os.path.join(self.home.name, ".config", "wn", "config.json")))

	def test_all_refuses_running_vms(self):
		write_config(self.home.name, {"default_vm": "Windows", "vms": {"Windows": {}, "Work": {}}})
		self.backend.state = "running"
		self.backends["Work"].state = "running"
		exit_code, _, stderr = self.run_cli("delete", "--all", "--yes")
		self.assertEqual(exit_code, 1)
		self.assertEqual(stderr, "wn: error: these VMs are running: Windows, Work. Stop each with wn stop NAME, then run wn delete --all again\n")
		self.assertNotIn(("delete",), self.backend.calls)
		self.assertTrue(os.path.exists(self.battery))

	def test_all_and_cache_reject_a_name(self):
		for argv, message in (
			(("--all", "Windows"), "--all cannot be used with NAME or --vm"),
			(("--all", "--vm", "Windows"), "--all cannot be used with NAME or --vm"),
			(("--all", "--vm", ""), "--all cannot be used with NAME or --vm"),
			(("--cache", "Windows"), "--cache cannot be used with NAME or --vm"),
			(("--cache", "--vm", "Windows"), "--cache cannot be used with NAME or --vm"),
			(("--cache", "--all"), "not allowed with argument"),
		):
			with self.subTest(argv=argv), mock.patch("sys.stderr", io.StringIO()) as stderr, self.assertRaises(SystemExit) as caught:
				self.run_cli("delete", "--yes", *argv)
			self.assertEqual(caught.exception.code, 2)
			self.assertIn(message, stderr.getvalue())
			self.assertEqual(self.backend.calls, [])

	def test_delete_of_the_default_moves_the_default(self):
		write_config(self.home.name, {"default_vm": "Windows", "vms": {"Windows": {}, "Work": {}}})
		exit_code, _, stderr = self.run_cli("delete", "--yes")
		self.assertEqual(exit_code, 0, stderr)
		self.assertEqual(self.config_values(), {"default_vm": "Work", "vms": {"Work": {}}})
		self.assertEqual(self.backends["Work"].calls, [])

	def test_a_failed_delete_keeps_the_settings_so_it_can_run_again(self):
		write_config(self.home.name, {"default_vm": "Windows", "vms": {"Windows": {}, "Work": {}}})
		self.backend.delete = mock.Mock(side_effect=OSError("busy"))
		exit_code, stdout, stderr = self.run_cli("delete", "--yes")
		self.assertEqual(exit_code, 1)
		self.assertIn("wn: error: cannot remove the VM Windows in UTM, with its disk: busy\n", stderr)
		self.assertIn("Kept the settings for Windows in {}, so that wn delete can run again\n".format(os.path.join(self.home.name, ".config", "wn", "config.json")), stdout)
		self.assertFalse(os.path.exists(self.battery))
		self.assertEqual(self.config_values(), {"default_vm": "Windows", "vms": {"Windows": {}, "Work": {}}})

	def test_cache_removes_only_the_download_cache(self):
		write_one_vm_config(self.home.name)
		cache = os.path.join(self.home.name, "Library", "Application Support", "wn", "downloads")
		os.makedirs(cache)
		exit_code, stdout, stderr = self.run_cli("delete", "--cache", "--yes")
		self.assertEqual(exit_code, 0, stderr)
		self.assertEqual(self.backend.calls, [])
		self.assertFalse(os.path.exists(cache))
		self.assertTrue(os.path.exists(self.battery))
		self.assertEqual(self.config_values(), {"default_vm": "Windows", "vms": {"Windows": {}}})
		self.assertEqual(stdout, "wn delete removes:\n  the download cache {0}\nRemoved the download cache {0}\n".format(cache))

	def test_cache_asks_first(self):
		cache = os.path.join(self.home.name, "Library", "Application Support", "wn", "downloads")
		os.makedirs(cache)
		exit_code, stdout, _ = self.run_cli("delete", "--cache", stdin=TerminalInput("n\n"))
		self.assertEqual(exit_code, 1)
		self.assertIn("Delete these? [y/N]: the download cache: not deleted\n", stdout)
		self.assertTrue(os.path.exists(cache))

	def test_cache_without_a_cache_has_nothing_to_delete(self):
		exit_code, stdout, _ = self.run_cli("delete", "--cache", "--yes")
		self.assertEqual(exit_code, 1)
		self.assertEqual(stdout, "nothing to delete for the download cache\n")
		self.assertEqual(self.backend.calls, [])

	def test_name_that_differs_only_in_case_keeps_the_other_vm(self):
		write_config(self.home.name, {"default_vm": "win", "vms": {"win": {}}})
		battery = default_battery_file("win")
		with open(battery, "w"):
			pass
		exit_code, _, stderr = self.run_cli("delete", "Win", "--yes")
		self.assertEqual((exit_code, stderr), (1, "wn: error: the VM name 'Win' differs from the VM 'win' only in letter case. VM names must differ in more than letter case\n"))
		self.assertNotIn(("delete",), self.backends["Win"].calls)
		self.assertTrue(os.path.exists(battery))
		self.assertEqual(self.config_values(), {"default_vm": "win", "vms": {"win": {}}})

	def test_nothing_to_delete(self):
		write_config(self.home.name, {"vms": {}})
		os.remove(self.battery)
		self.backend.in_utm = False
		exit_code, stdout, _ = self.run_cli("delete", "Windows", "--yes")
		self.assertEqual(exit_code, 1)
		self.assertIn("nothing to delete for Windows\n", stdout)


class RenameCommandTests(CLITestCase):
	def setUp(self):
		super().setUp()
		self.backend.state = "stopped"
		bundle = os.path.join(self.home.name, "Library", "Containers", "com.utmapp.UTM", "Data", "Documents", "Windows.utm")
		os.makedirs(bundle)
		with open(os.path.join(bundle, "config.plist"), "wb") as plist_file:
			plistlib.dump({"Information": {"Name": "Windows"}, "QEMU": {"AdditionalArguments": ["-qmp", "unix:wn-Windows.qmp,server=on,wait=off"]}}, plist_file)
		for name in ("quit_utm", "open_utm"):
			patcher = mock.patch("wn.vm_rename." + name)
			setattr(self, name, patcher.start())
			self.addCleanup(patcher.stop)

	def config_values(self):
		with open(os.path.join(self.home.name, ".config", "wn", "config.json")) as config_file:
			return json.load(config_file)

	def test_renames_the_vm(self):
		exit_code, stdout, stderr = self.run_cli("rename", "Windows", "Work")
		self.assertEqual(exit_code, 0, stderr)
		self.assertEqual(self.config_values()["default_vm"], "Work")
		self.assertIn("Opened UTM, which now lists Work\n", stdout)
		self.quit_utm.assert_called_once_with()
		self.open_utm.assert_called_once_with()

	def test_refuses_while_the_vm_runs(self):
		self.backend.state = "started"
		exit_code, _, stderr = self.run_cli("rename", "Windows", "Work")
		self.assertEqual(exit_code, 1)
		self.assertIn("Running: Windows", stderr)
		self.assertEqual(self.config_values()["default_vm"], "Windows")
		self.quit_utm.assert_not_called()

	def test_needs_both_names(self):
		with self.assertRaises(SystemExit):
			self.run_cli("rename", "Windows")


class VMResolutionTests(CLITestCase):
	def two_vms(self, default="Windows"):
		values = {"vms": {"Windows": {}, "Work": {}}}
		if default is not None:
			values["default_vm"] = default
		write_config(self.home.name, values)

	def config_values(self):
		with open(os.path.join(self.home.name, ".config", "wn", "config.json")) as config_file:
			return json.load(config_file)

	def test_vm_option_and_bare_name_pick_the_vm(self):
		self.two_vms()
		for argv in (("start", "--vm", "Work"), ("start", "Work")):
			with self.subTest(argv=argv):
				self.backends["Work"].calls = []
				self.backends["Work"].state = "stopped"
				self.assertEqual(self.run_cli(*argv)[0], 0)
				self.assertEqual(self.backends["Work"].calls, [("status",), ("start",)])
		self.assertEqual(self.backend.calls, [])

	def test_without_a_name_the_default_vm_is_used(self):
		self.two_vms()
		self.backend.state = "stopped"
		self.run_cli("start")
		self.assertEqual(self.backend.calls, [("status",), ("start",)])

	def test_key_goes_to_the_qmp_socket_of_the_named_vm(self):
		self.two_vms()
		self.backends["Work"].socket_path = "/fake/work.sock"
		self.assertEqual(self.run_cli("key", "--vm", "Work", "ret")[0], 0)
		self.assertEqual(self.qmp_log[0], ("connect", "/fake/work.sock"))
		self.qmp_log.clear()
		self.assertEqual(self.run_cli("key", "ret")[0], 0)
		self.assertEqual(self.qmp_log[0], ("connect", "/fake/qmp.sock"))

	def test_qmp_commands_reach_the_socket_of_the_named_vm(self):
		self.two_vms()
		self.backends["Work"].socket_path = "/fake/work.sock"
		for argv in (("key", "--vm", "Work", "ret"), ("type", "--vm", "Work", "x"), ("mouse", "click", "--vm", "Work"), ("screenshot", "--vm", "Work", "x.png")):
			with self.subTest(argv=argv):
				self.qmp_log.clear()
				with mock.patch("wn.cli.save_screenshot", return_value="x.png"):
					exit_code, _, stderr = self.run_cli(*argv)
				self.assertEqual(exit_code, 0, stderr)
				self.assertEqual(self.qmp_log[0], ("connect", "/fake/work.sock"))

	def test_grab_reaches_the_session_socket_of_the_named_vm(self):
		helper_path, _ = write_fake_helper(self.home.name, GRAB_LINES)
		write_config(self.home.name, {"default_vm": "Windows", "vms": {"Windows": {}, "Work": {}}, "keygrab_binary": helper_path})
		self.backends["Work"].session_socket_path = "/fake/work-session.sock"
		exit_code, _, stderr = self.run_cli("grab", "Work")
		self.assertEqual(exit_code, 0, stderr)
		self.assertEqual(self.qmp_log[0], ("connect", "/fake/work-session.sock"))

	def test_an_empty_name_is_refused(self):
		self.two_vms()
		for argv in (("start", "--vm", ""), ("start", ""), ("status", "--vm", ""), ("delete", "", "--yes"), ("default", "")):
			with self.subTest(argv=argv):
				exit_code, _, stderr = self.run_cli(*argv)
				self.assertEqual((exit_code, stderr), (1, "wn: error: the VM name '' must not be empty or contain '/'\n"))
		self.assertEqual(self.backend.calls, [])

	def test_a_duplicate_name_in_utm_does_not_stop_the_list(self):
		self.two_vms()
		self.backend.status = mock.Mock(side_effect=DuplicateVMError("Windows", 2))
		self.backends["Work"].state = "stopped"
		self.assertEqual(self.run_cli("list"), (0, "Windows: UTM has 2 VMs with this name, default\nWork: stopped\n", ""))
		self.assertEqual(self.run_cli("status"), (0, "Windows: UTM has 2 VMs with this name\nWork: stopped\n", ""))
		self.assertEqual(self.run_cli("status", "Windows"), (1, "", "wn: error: UTM has 2 VMs named 'Windows'. Rename them in UTM so that each name is used once\n"))

	def test_default_does_not_register_a_uuid(self):
		self.two_vms()
		self.backends["UUID-LAB"].machines = lambda: [("UUID-LAB", "stopped", "Lab")]
		exit_code, _, stderr = self.run_cli("default", "UUID-LAB")
		self.assertEqual((exit_code, stderr), (1, "wn: error: unknown VM 'UUID-LAB'. VMs: Windows, Work. UTM has: Lab\n"))
		self.assertEqual(self.config_values(), {"default_vm": "Windows", "vms": {"Windows": {}, "Work": {}}})

	def test_default_lists_the_names_that_utm_has(self):
		self.two_vms()
		self.backends["Nope"].machines = lambda: [("UUID-1", "stopped", "Windows"), ("UUID-2", "started", "Lab")]
		exit_code, _, stderr = self.run_cli("default", "Nope")
		self.assertEqual((exit_code, stderr), (1, "wn: error: unknown VM 'Nope'. VMs: Windows, Work. UTM has: Windows, Lab\n"))

	def test_delete_takes_a_vm_that_only_utm_knows(self):
		self.two_vms()
		self.backends["Lab"].state = "stopped"
		exit_code, _, stderr = self.run_cli("delete", "Lab", "--yes")
		self.assertEqual(exit_code, 0, stderr)
		self.assertIn(("delete",), self.backends["Lab"].calls)
		self.assertEqual(self.config_values(), {"default_vm": "Windows", "vms": {"Windows": {}, "Work": {}}})

	def test_qmp_socket_and_screen_size_come_from_the_vm_entry(self):
		write_config(self.home.name, {"default_vm": "Windows", "vms": {"Windows": {}, "Work": {"qmp_socket": "/work/qmp.sock", "screen_size": "1920x1080"}}})
		self.run_cli("mouse", "click", "--vm", "Work")
		self.assertEqual(self.qmp_log[0], ("connect", "/work/qmp.sock"))
		self.assertEqual(self.run_cli("mouse", "move", "960", "540", "--vm", "Work", "--dry-run")[1], self.run_cli("mouse", "move", "960", "540", "--screen", "1920x1080", "--dry-run")[1])

	def test_mismatched_names_are_refused(self):
		self.two_vms()
		exit_code, _, stderr = self.run_cli("start", "--vm", "Work", "Windows")
		self.assertEqual((exit_code, stderr), (1, "wn: error: --vm Work and the VM name Windows do not match. Give only one of them\n"))

	def test_every_vm_command_takes_the_name(self):
		self.two_vms()
		for argv, call in (
			(("stop", "--vm", "Work", "--no-wait"), ("stop", False)),
			(("stop", "Work", "--no-wait"), ("stop", False)),
			(("ip", "--vm", "Work"), ("ip",)),
			(("ip", "Work"), ("ip",)),
			(("status", "--vm", "Work"), ("status",)),
		):
			with self.subTest(argv=argv):
				self.backends["Work"].calls = []
				self.backends["Work"].state = "running"
				exit_code, _, stderr = self.run_cli(*argv)
				self.assertEqual(exit_code, 0, stderr)
				self.assertIn(call, self.backends["Work"].calls)
		self.assertEqual(self.backend.calls, [])

	def test_battery_writes_the_file_of_the_named_vm(self):
		path = os.path.join(self.home.name, "work-battery.bin")
		write_config(self.home.name, {"default_vm": "Windows", "vms": {"Windows": {}, "Work": {"battery_file": path}}})
		exit_code, _, stderr = self.run_cli("battery", "set", "--vm", "Work", "--percent", "50")
		self.assertEqual(exit_code, 0, stderr)
		self.assertTrue(os.path.exists(path))

	def test_update_vm_args_checks_the_named_vm(self):
		self.two_vms()
		self.backend.state = "stopped"
		exit_code, _, stderr = self.run_cli("update-vm-args", "--vm", "Work", "--qmp")
		self.assertEqual((exit_code, stderr), (1, "wn: error: VM 'Work' is running. Run wn stop Work, wait for wn status Work to say stopped, then run wn update-vm-args again\n"))

	def test_delete_takes_the_vm_option(self):
		self.two_vms()
		self.backends["Work"].state = "stopped"
		exit_code, _, stderr = self.run_cli("delete", "--vm", "Work", "--yes")
		self.assertEqual(exit_code, 0, stderr)
		self.assertIn(("delete",), self.backends["Work"].calls)
		self.assertEqual(self.config_values(), {"default_vm": "Windows", "vms": {"Windows": {}}})

	def test_delete_cache_takes_no_vm(self):
		self.two_vms()
		for argv in (("delete", "--cache", "--vm", "Work"), ("delete", "--cache", "Work")):
			with self.subTest(argv=argv):
				with mock.patch("sys.stderr", io.StringIO()) as error_output, self.assertRaises(SystemExit) as caught:
					self.run_cli(*argv)
				self.assertEqual(caught.exception.code, 2)
				self.assertIn("--cache cannot be used with NAME or --vm", error_output.getvalue())

	def test_unknown_vm_is_refused(self):
		self.two_vms()
		for argv in (
			("start", "Nope"),
			("stop", "--vm", "Nope"),
			("status", "Nope"),
			("ip", "--vm", "Nope"),
			("key", "--vm", "Nope", "ret"),
			("type", "--vm", "Nope", "x"),
			("mouse", "click", "--vm", "Nope"),
			("mouse", "scroll", "up", "--vm", "Nope"),
			("screenshot", "--vm", "Nope", "x.png"),
			("grab", "Nope", "--dry-run"),
			("battery", "status", "--vm", "Nope"),
			("battery", "sync", "--vm", "Nope"),
			("battery", "set", "--vm", "Nope", "--percent", "5"),
			("update-vm-args", "--vm", "Nope", "--qmp"),
			("share", "--vm", "Nope", "/a", "C:\\x"),
			("shares", "--vm", "Nope"),
			("unshare", "--vm", "Nope", "Projects"),
		):
			with self.subTest(argv=argv):
				exit_code, _, stderr = self.run_cli(*argv)
				self.assertEqual((exit_code, stderr), (1, "wn: error: unknown VM 'Nope'. VMs: Windows, Work\n"))

	def test_two_vms_without_a_default_need_a_name(self):
		self.two_vms(default=None)
		exit_code, _, stderr = self.run_cli("ip")
		self.assertEqual(exit_code, 1)
		self.assertEqual(stderr, "wn: error: more than one VM and no default. Name one, such as wn ip --vm Windows, or set a default with wn default NAME. VMs: Windows, Work\n")

	def test_the_only_vm_is_used_without_a_default(self):
		write_config(self.home.name, {"vms": {"Work": {}}})
		self.backends["Work"].state = "stopped"
		self.run_cli("start")
		self.assertEqual(self.backends["Work"].calls, [("status",), ("start",)])

	def test_no_vms(self):
		write_config(self.home.name, {"vms": {}})
		for argv in (("start",), ("status",)):
			with self.subTest(argv=argv):
				exit_code, _, stderr = self.run_cli(*argv)
				self.assertEqual((exit_code, stderr), (1, "wn: error: wn knows no VMs. Create one with wn setup, or add a VM from UTM with wn default NAME\n"))

	def test_status_without_a_name_shows_every_vm(self):
		write_config(self.home.name, {"default_vm": "Windows", "vms": {"Windows": {}, "Work": {}, "Gone": {}}})
		self.backends["Work"].state = "stopped"
		self.backends["Gone"].in_utm = False
		exit_code, stdout, _ = self.run_cli("status")
		self.assertEqual((exit_code, stdout), (0, "Windows: running\nWork: stopped\nGone: not in UTM\n"))

	def test_status_with_a_name_shows_one_vm(self):
		self.two_vms()
		self.backends["Work"].state = "stopped"
		self.assertEqual(self.run_cli("status", "Work")[1], "Work: stopped\n")

	def test_list(self):
		self.two_vms()
		self.backends["Work"].state = "stopped"
		self.assertEqual(self.run_cli("list"), (0, "Windows: running, default\nWork: stopped\n", ""))
		write_config(self.home.name, {"vms": {}})
		self.assertEqual(self.run_cli("list"), (0, "No VMs. Create one with wn setup\n", ""))

	def test_default_prints_the_default(self):
		self.two_vms()
		self.assertEqual(self.run_cli("default"), (0, "Windows\n", ""))
		self.two_vms(default=None)
		self.assertEqual(self.run_cli("default"), (1, "No default VM is set. Set one with wn default NAME\n", ""))

	def test_default_sets_a_vm_in_the_config(self):
		self.two_vms()
		self.assertEqual(self.run_cli("default", "Work"), (0, "Default VM: Work\n", ""))
		self.assertEqual(self.config_values()["default_vm"], "Work")

	def test_default_adds_a_vm_that_only_utm_knows(self):
		self.two_vms()
		self.assertEqual(self.run_cli("default", "Lab"), (0, "Added Lab to the config. Default VM: Lab\n", ""))
		self.assertEqual(self.config_values(), {"default_vm": "Lab", "vms": {"Windows": {}, "Work": {}, "Lab": {}}})

	def test_default_starts_a_stopped_agent_for_the_vm_it_adds(self):
		self.two_vms()
		install_agent_file()
		with mock.patch("wn.agent.subprocess.run", side_effect=stopped_launchctl) as run:
			self.assertEqual(self.run_cli("default", "Lab"), (0, "Added Lab to the config. Default VM: Lab\nStarted com.wn.agent with launchctl kickstart\n", ""))
		self.assertEqual(run.call_args.args[0][:2], ["/bin/launchctl", "kickstart"])

	def test_default_refuses_a_bad_name(self):
		self.two_vms()
		exit_code, _, stderr = self.run_cli("default", "a/b")
		self.assertEqual((exit_code, stderr), (1, "wn: error: the VM name 'a/b' must not be empty or contain '/'\n"))
		self.assertEqual(self.backends.backends.keys() - {"Windows"}, set())
		self.assertEqual(self.config_values(), {"default_vm": "Windows", "vms": {"Windows": {}, "Work": {}}})

	def test_a_session_name_is_refused(self):
		self.two_vms()
		for argv in (("default", "Work-session"), ("delete", "Work-session", "--yes")):
			with self.subTest(argv=argv):
				exit_code, _, stderr = self.run_cli(*argv)
				self.assertEqual((exit_code, stderr), (1, "wn: error: the VM name 'Work-session' must not end in '-session'\n"))
		self.assertEqual(self.backends.backends.keys() - {"Windows"}, set())
		self.assertEqual(self.config_values(), {"default_vm": "Windows", "vms": {"Windows": {}, "Work": {}}})

	def test_default_refuses_a_vm_that_nothing_knows(self):
		self.two_vms()
		self.backends["Nope"].in_utm = False
		exit_code, _, stderr = self.run_cli("default", "Nope")
		self.assertEqual((exit_code, stderr), (1, "wn: error: unknown VM 'Nope'. VMs: Windows, Work. UTM has: none\n"))

	def test_share_commands_get_the_vm(self):
		self.two_vms()
		with mock.patch("wn.cli.ShareCommands") as share_commands:
			share_commands.return_value.add_share.return_value = None
			share_commands.return_value.list_shares.return_value = None
			share_commands.return_value.remove_share.return_value = None
			self.run_cli("share", "--vm", "Work", "/a", "C:\\x")
			self.run_cli("shares")
			self.run_cli("shares", "--vm", "Work")
			self.run_cli("unshare", "Projects")
		self.assertEqual([call.args[1] for call in share_commands.call_args_list], ["Work", None, "Work", None])

	def test_update_vm_args_refuses_a_vm_that_is_not_the_bundle(self):
		self.two_vms()
		bundle = os.path.join(self.home.name, "Windows.utm")
		exit_code, _, stderr = self.run_cli("update-vm-args", "--vm", "Work", "--bundle", bundle, "--qmp")
		self.assertEqual((exit_code, stderr), (1, "wn: error: --vm Work and the bundle {} are different VMs. Give only one of them\n".format(bundle)))


if __name__ == "__main__":
	unittest.main()


class SetupCommandTests(CLITestCase):
	def setUp(self):
		super().setUp()
		os.remove(os.path.join(self.home.name, ".config", "wn", "config.json"))
		self.utm = FakeBackend(state="stopped")
		self.mac = MacHardware(cores=12, performance_cores=8, memory_mib=24576)
		self.mac_username = "macuser"

	def run_setup(self, *argv, answers="", stdin_type=io.StringIO, stdout_type=io.StringIO):
		stdout = stdout_type()
		stderr = io.StringIO()
		with mock.patch("wn.cli.Installer") as installer_class, mock.patch("wn.cli.require_utm") as self.require_utm, mock.patch("wn.cli.read_mac_hardware", return_value=self.mac), mock.patch("wn.cli.getpass.getuser", return_value=self.mac_username), mock.patch("wn.cli.getpass.getpass", return_value=""), mock.patch("wn.cli.agent.fix_battery") as self.fix_battery:
			exit_code = main(["setup"] + list(argv), backend_factory=lambda config, name: self.utm, stdout=stdout, stderr=stderr, stdin=stdin_type(answers))
		options = installer_class.call_args[0][0] if installer_class.called else None
		return exit_code, options, stdout.getvalue(), stderr.getvalue()

	def test_yes_uses_defaults(self):
		exit_code, options, _, _ = self.run_setup("--yes")
		self.assertEqual(exit_code, 0)
		self.assertEqual((options.name, options.username, options.password), ("Windows", "macuser", ""))
		self.assertEqual((options.cpus, options.memory_mib, options.disk_gib, options.headless), (8, 8192, 64, False))
		self.assertEqual((options.software, options.start_screen_reader, options.edition), (("nvda",), "nvda", "Pro"))
		self.assertEqual(options.downloads_dir, os.path.join("~", "Library", "Application Support", "wn", "downloads"))

	def test_checks_the_battery_at_the_end(self):
		self.run_setup("--yes")
		self.fix_battery.assert_called_once()

	def test_does_not_check_the_battery_with_no_battery(self):
		self.run_setup("--yes", "--no-battery")
		self.fix_battery.assert_not_called()

	def test_stops_before_the_install_when_macos_blocks_utm_files(self):
		with mock.patch("wn.battery_access.os.listdir", side_effect=PermissionError(errno.EPERM, "Operation not permitted")), mock.patch.dict(os.environ, {"TERM_PROGRAM": "Apple_Terminal"}):
			exit_code, options, _, stderr = self.run_setup("--yes")
		self.assertEqual((exit_code, options), (1, None))
		self.assertIn("macOS is blocking Terminal from UTM's files", stderr)

	def test_ctrl_c_while_macos_blocks_utm_files_cancels_setup(self):
		with mock.patch("wn.cli.require_utm_folders", side_effect=KeyboardInterrupt):
			exit_code, options, _, stderr = self.run_setup("--yes")
		self.assertEqual((exit_code, options, stderr), (1, None, "wn: error: setup was canceled. No VM was created\n"))

	def test_asks_about_utm_only_when_someone_can_answer(self):
		self.run_setup("--yes", stdin_type=TerminalInput, stdout_type=TerminalOutput)
		self.assertIsNone(self.require_utm.call_args[0][1])
		self.run_setup(answers="\n" * 10)
		self.assertIsNone(self.require_utm.call_args[0][1])
		self.run_setup_in_terminal(menu_answers=[FakeTerminalMenu.CANCEL])
		ask = self.require_utm.call_args[0][1]
		with mock.patch("wn.cli.Prompter._read", side_effect=["", "n"]):
			self.assertEqual([ask("Install?"), ask("Install?")], [True, False])

	def test_ctrl_c_at_a_question_cancels_setup(self):
		with mock.patch("wn.cli.Prompter.ask", side_effect=KeyboardInterrupt):
			exit_code, options, stdout, stderr = self.run_setup()
		self.assertEqual((exit_code, options, stdout, stderr), (1, None, "\n", "wn: error: setup was canceled. No VM was created\n"))

	def test_setup_that_stops_early_says_what_to_do_next(self):
		for error, next_steps, message in (
			(KeyboardInterrupt(), "Do this.", "setup was canceled. Do this."),
			(KeyboardInterrupt(), "", "setup was canceled. No VM was created"),
			(WnError("it failed"), "Do this.", "it failed\nDo this."),
			(WnError("it failed"), "", "it failed"),
		):
			with self.subTest(error=error, next_steps=next_steps), mock.patch("wn.cli.Installer") as installer_class, mock.patch("wn.cli.agent.fix_battery") as fix_battery:
				installer_class.return_value.run.side_effect = error
				installer_class.return_value.next_steps.return_value = next_steps
				stderr = io.StringIO()
				exit_code = main(["setup", "--yes"], backend_factory=lambda config, name: self.utm, stdout=io.StringIO(), stderr=stderr, stdin=io.StringIO())
				self.assertEqual((exit_code, stderr.getvalue()), (1, "wn: error: {}\n".format(message)))
				fix_battery.assert_not_called()

	def test_yes_with_flags(self):
		_, options, _, _ = self.run_setup("--yes", "--name", "Win", "--username", "carter", "--password", "pw", "--cpus", "4",
			"--memory-mib", "4096", "--disk-gib", "80", "--headless", "--software", "none", "--edition", "Home", "--downloads-dir", "/tmp/dl")
		self.assertEqual((options.name, options.username, options.password), ("Win", "carter", "pw"))
		self.assertEqual((options.cpus, options.memory_mib, options.disk_gib, options.headless), (4, 4096, 80, True))
		self.assertEqual((options.software, options.edition, options.downloads_dir), ((), "Home", "/tmp/dl"))

	def test_prompts_accept_defaults(self):
		exit_code, options, stdout, _ = self.run_setup(answers="\n" * 9)
		self.assertEqual(exit_code, 0)
		self.assertEqual((options.name, options.username, options.software), ("Windows", "macuser", ("nvda",)))
		self.assertIn("VM name [Windows]: ", stdout)
		self.assertIn("{}. NVDA screen reader".format(menu_numbers("nvda")), stdout)
		self.assertIn("Numbers separated by commas, 0 for none [{}]: ".format(menu_numbers("nvda")), stdout)

	def test_prompts_take_answers(self):
		answers = "\n".join(["Work", "carter", "secret", "6", "6", "100", "yes", "0", "Education"]) + "\n"
		_, options, _, _ = self.run_setup(answers=answers)
		self.assertEqual((options.name, options.username, options.password), ("Work", "carter", "secret"))
		self.assertEqual((options.cpus, options.memory_mib, options.disk_gib, options.headless), (6, 6144, 100, True))
		self.assertEqual((options.software, options.edition), ((), "Education"))

	def test_prompt_repeats_bad_number(self):
		answers = "\n".join(["", "", "many", "4", "", "", "", "", ""]) + "\n"
		_, options, stdout, _ = self.run_setup(answers=answers, stdin_type=TerminalInput)
		self.assertEqual(options.cpus, 4)
		self.assertIn("Enter a whole number", stdout)

	def test_flags_become_prompt_defaults(self):
		_, options, stdout, _ = self.run_setup("--name", "Lab", answers="\n" * 9)
		self.assertEqual(options.name, "Lab")
		self.assertIn("VM name [Lab]: ", stdout)

	def test_unknown_software(self):
		exit_code, _, _, stderr = self.run_setup("--yes", "--software", "emacs")
		self.assertEqual(exit_code, 1)
		self.assertIn("emacs", stderr)

	def test_two_task_manager_replacements_stop_setup(self):
		exit_code, options, _, stderr = self.run_setup("--yes", "--software", ",".join(RIVALS))
		self.assertEqual((exit_code, options), (1, None))
		self.assertEqual(stderr, "wn: error: {}\n".format(one_replacement_message()))

	def test_typed_software_asks_again_after_two_task_manager_replacements(self):
		answers = "\n" * 6 + menu_numbers(*RIVALS) + "\n" + menu_numbers(RIVALS[1]) + "\n\n"
		exit_code, options, stdout, stderr = self.run_setup("--software", "none", answers=answers, stdin_type=TerminalInput)
		self.assertEqual((exit_code, stderr), (0, ""))
		self.assertEqual(options.software, RIVALS[1:])
		app_list = "Install extra applications?\n" + "".join("  {}. {}\n".format(number, app.label) for number, app in enumerate(APPS, start=1))
		self.assertIn("[0]: {}\n{}Numbers separated by commas, 0 for none [0]: ".format(one_replacement_message(), app_list), stdout)

	def test_typed_edition_lists_the_editions_again_after_a_bad_answer(self):
		_, options, stdout, _ = self.run_setup(answers="\n" * 7 + "Ultimate\nHome\n\n", stdin_type=TerminalInput)
		self.assertEqual(options.edition, "Home")
		edition_list = "Windows 11 editions:\n" + "".join("  {}\n".format(edition) for edition in EDITIONS)
		self.assertIn("Choose from: {}\n{}Windows 11 edition [Pro]: ".format(", ".join(EDITIONS), edition_list), stdout)

	def test_yes_starts_the_first_screen_reader_in_catalog_order(self):
		_, options, _, _ = self.run_setup("--yes", "--software", "jaws,nvda")
		self.assertEqual((options.software, options.start_screen_reader), (("jaws", "nvda"), "nvda"))

	def test_yes_with_one_screen_reader_starts_it(self):
		_, options, _, _ = self.run_setup("--yes", "--software", "jaws,scoop")
		self.assertEqual(options.start_screen_reader, "jaws")

	def test_software_accepts_the_store(self):
		_, options, _, _ = self.run_setup("--yes", "--software", "store")
		self.assertEqual(options.software, ("store",))

	def test_yes_without_a_screen_reader_starts_none(self):
		_, options, _, _ = self.run_setup("--yes", "--software", "winget")
		self.assertIsNone(options.start_screen_reader)

	def test_start_screen_reader_flag(self):
		_, options, _, _ = self.run_setup("--yes", "--software", "nvda,jaws", "--start-screen-reader", "jaws")
		self.assertEqual(options.start_screen_reader, "jaws")

	def test_start_screen_reader_flag_ignores_case(self):
		_, options, _, _ = self.run_setup("--yes", "--software", "nvda,jaws", "--start-screen-reader", "NVDA")
		self.assertEqual(options.start_screen_reader, "nvda")

	def test_start_screen_reader_must_be_chosen(self):
		exit_code, options, _, stderr = self.run_setup("--yes", "--software", "nvda", "--start-screen-reader", "jaws")
		self.assertEqual((exit_code, options), (1, None))
		self.assertEqual(stderr, "wn: error: --start-screen-reader jaws is not a screen reader that setup installs. Chosen screen readers: nvda\n")

	def test_typed_answers_ask_which_screen_reader_starts(self):
		exit_code, options, stdout, stderr = self.run_setup("--software", "nvda,jaws", answers="\n" * 8 + "2\n\n")
		self.assertEqual((exit_code, stderr), (0, ""))
		self.assertEqual((options.software, options.start_screen_reader), (("nvda", "jaws"), "jaws"))
		self.assertIn("[{}]: Which screen reader starts at sign-in?\n  1. NVDA screen reader\n  2. JAWS screen reader\nNumber [1]: Windows 11 editions:\n".format(menu_numbers("nvda", "jaws")), stdout)

	def test_typed_screen_reader_answer_repeats_a_bad_number(self):
		_, options, stdout, _ = self.run_setup("--software", "nvda,jaws", answers="\n" * 7 + "3\n2\n\n", stdin_type=TerminalInput)
		self.assertEqual(options.start_screen_reader, "jaws")
		self.assertIn("Enter a number from 1 to 2\n", stdout)

	def test_unknown_edition(self):
		exit_code, _, _, stderr = self.run_setup("--yes", "--edition", "Ultimate")
		self.assertEqual(exit_code, 1)
		self.assertIn("Ultimate", stderr)

	def test_battery_is_on_by_default(self):
		_, options, _, _ = self.run_setup("--yes")
		self.assertTrue(options.battery)
		self.assertIsNone(options.battery_file)

	def test_no_battery(self):
		_, options, _, _ = self.run_setup("--yes", "--no-battery")
		self.assertFalse(options.battery)

	def test_camera_is_on_by_default(self):
		_, options, _, _ = self.run_setup("--yes")
		self.assertTrue(options.camera)

	def test_no_camera(self):
		_, options, _, _ = self.run_setup("--yes", "--no-camera")
		self.assertFalse(options.camera)

	def test_battery_file_is_not_taken_from_the_config(self):
		write_one_vm_config(self.home.name, "Home", vm={"battery_file": "/tmp/wn-battery.bin"})
		_, options, _, _ = self.run_setup("--yes")
		self.assertIsNone(options.battery_file)

	def test_running_vm_stops_setup_before_any_question(self):
		self.utm.state = "started"
		exit_code, options, stdout, stderr = self.run_setup(answers="\n" * 9)
		self.assertEqual(exit_code, 1)
		self.assertIsNone(options)
		self.assertEqual(stdout, "")
		self.assertEqual(stderr, "wn: error: wn setup restarts UTM, which stops every running VM. Stop all VMs first, then run wn setup again. Running: Windows\n")

	def test_name_in_the_config_stops_setup_with_yes(self):
		write_one_vm_config(self.home.name, "My VM")
		exit_code, options, _, stderr = self.run_setup("--yes", "--name", "My VM")
		self.assertEqual(exit_code, 1)
		self.assertIsNone(options)
		self.assertEqual(stderr, "wn: error: the config already has a VM named 'My VM'. Pick another name, or run wn delete 'My VM' first\n")

	def test_name_in_the_config_stops_setup_after_the_name_question(self):
		write_one_vm_config(self.home.name)
		exit_code, options, stdout, stderr = self.run_setup(answers="\n" * 9)
		self.assertEqual(exit_code, 1)
		self.assertIsNone(options)
		self.assertNotIn("Windows user name", stdout)
		self.assertIn("the config already has a VM named 'Windows'", stderr)

	def test_typed_name_in_the_config_asks_again(self):
		write_one_vm_config(self.home.name)
		exit_code, options, stdout, _ = self.run_setup(answers="\nWork\n" + "\n" * 7, stdin_type=TerminalInput)
		self.assertEqual((exit_code, options.name), (0, "Work"))
		self.assertIn("run wn delete Windows first\nVM name [Windows]: ", stdout)

	def test_name_with_a_space_and_the_battery_stops_setup_before_any_question(self):
		exit_code, options, stdout, stderr = self.run_setup("--name", "My VM", answers="\n" * 9)
		self.assertEqual(exit_code, 1)
		self.assertIsNone(options)
		self.assertEqual(stdout, "")
		self.assertEqual(stderr, "wn: error: QEMU cannot open the battery file {} because its name has a space. Pick a VM name without spaces, or add --no-battery\n".format(default_battery_file("My VM")))

	def test_name_with_a_space_and_the_battery_stops_setup_with_yes(self):
		exit_code, options, _, stderr = self.run_setup("--yes", "--name", "My VM")
		self.assertEqual(exit_code, 1)
		self.assertIsNone(options)
		self.assertIn("Pick a VM name without spaces, or add --no-battery", stderr)

	def test_name_with_a_space_and_no_battery_passes(self):
		exit_code, options, _, stderr = self.run_setup("--yes", "--name", "My VM", "--no-battery")
		self.assertEqual(exit_code, 0, stderr)
		self.assertEqual(options.name, "My VM")

	def test_typed_bad_name_asks_again(self):
		exit_code, options, stdout, _ = self.run_setup(answers="a/b\nWork\n" + "\n" * 7, stdin_type=TerminalInput)
		self.assertEqual((exit_code, options.name), (0, "Work"))
		self.assertIn("the VM name 'a/b' must not be empty or contain '/'\nVM name [Windows]: ", stdout)

	def test_refused_piped_answer_stops_setup(self):
		for answers, message in (
			("a/b\ncarter\nsecret\n", "VM name: the VM name 'a/b' must not be empty or contain '/'"),
			("Work\ncarter\nsecret\n6\n6144\n100\nyes\n0\nEducation\n", "Memory in GB: the VM cannot have 6144 GB of memory. This Mac has 24 GB of memory"),
			("\n\n\nmany\n4\n", "CPU cores: Enter a whole number"),
		):
			with self.subTest(answers=answers):
				exit_code, options, _, stderr = self.run_setup(answers=answers)
				self.assertEqual((exit_code, options, stderr), (1, None, "wn: error: {}\n".format(message)))

	def test_refused_flags_stop_setup_before_any_question(self):
		for flags, message in (
			(("--name", "a/b"), "the VM name 'a/b' must not be empty or contain '/'"),
			(("--username", "Guest"), "Windows already uses the name 'Guest'. Pick another user name"),
			(("--cpus", "13"), "the VM cannot have 13 CPU cores. This Mac has 12 CPU cores"),
			(("--memory-mib", "32768"), "the VM cannot have 32 GB of memory. This Mac has 24 GB of memory"),
			(("--disk-gib", "-1"), "the VM cannot have a -1 GB disk"),
		):
			for yes in ((), ("--yes",)):
				with self.subTest(flags=flags, yes=yes):
					self.assertEqual(self.run_setup(*flags, *yes, answers="\n" * 10), (1, None, "", "wn: error: {}\n".format(message)))

	def test_refused_typed_sizes_ask_again(self):
		exit_code, options, stdout, _ = self.run_setup(answers="\n\n-3\n4\n8192\n6\n0\n80\n" + "\n" * 5, stdin_type=TerminalInput)
		self.assertEqual((exit_code, options.cpus, options.memory_mib, options.disk_gib), (0, 4, 6144, 80))
		self.assertIn("the VM cannot have -3 CPU cores\nCPU cores [8]: ", stdout)
		self.assertIn("the VM cannot have 8192 GB of memory. This Mac has 24 GB of memory\nMemory in GB [8]: ", stdout)
		self.assertIn("the VM cannot have a 0 GB disk\nDisk size in GB [64]: ", stdout)

	def test_small_typed_size_is_used_after_yes(self):
		_, (exit_code, options, stdout, stderr) = self.run_setup_in_terminal(menu_answers=[menu_indexes("nvda"), 0], answers="\n\n\n2\ny\n" + "\n" * 4)
		self.assertEqual((exit_code, stderr, options.memory_mib), (0, "", 2048))
		self.assertEqual(stdout.count("Are you sure? [y/N]: "), 1)
		self.assertIn("With 2 GB of memory, it may not install or run.\nAre you sure? [y/N]: ", stdout)

	def test_small_typed_size_asks_again_after_no(self):
		for answer in ("n", ""):
			with self.subTest(answer=answer):
				_, (exit_code, options, stdout, stderr) = self.run_setup_in_terminal(menu_answers=[menu_indexes("nvda"), 0], answers="\n\n\n2\n" + answer + "\n6\n" + "\n" * 4)
				self.assertEqual((exit_code, stderr, options.memory_mib), (0, "", 6144))
				self.assertIn("Are you sure? [y/N]: Choose another size\nMemory in GB [8]: ", stdout)

	def test_small_size_flag_asks_for_confirmation(self):
		_, (exit_code, options, stdout, stderr) = self.run_setup_in_terminal("--cpus", "1", menu_answers=[menu_indexes("nvda"), 0], answers="\n\n\ny\n" + "\n" * 5)
		self.assertEqual((exit_code, stderr, options.cpus), (0, "", 1))
		self.assertEqual(stdout.count("Are you sure? [y/N]: "), 1)

	def test_end_of_input_at_the_confirmation_stops_setup(self):
		_, (exit_code, options, _, stderr) = self.run_setup_in_terminal("--cpus", "1", menu_answers=[], answers="")
		self.assertEqual((exit_code, options, stderr), (1, None, "wn: error: CPU cores: Choose another size\n"))

	def test_small_size_only_warns_when_nobody_can_answer(self):
		for arguments in (("--yes",), ()):
			with self.subTest(arguments=arguments):
				exit_code, options, stdout, _ = self.run_setup("--disk-gib", "40", *arguments, answers="\n" * 10)
				self.assertEqual((exit_code, options.disk_gib), (0, 40))
				self.assertIn("With a 40 GB disk, it may not install or run.\n", stdout)
				self.assertNotIn("Are you sure?", stdout)

	def test_defaults_follow_the_mac(self):
		self.mac = MacHardware(cores=8, performance_cores=4, memory_mib=8192)
		_, options, _, _ = self.run_setup("--yes")
		self.assertEqual((options.cpus, options.memory_mib), (4, 4096))
		_, options, stdout, _ = self.run_setup(answers="\n" * 10)
		self.assertEqual((options.cpus, options.memory_mib), (4, 4096))
		self.assertIn("CPU cores [4]: Memory in GB [4]: ", stdout)

	def test_typed_bad_user_name_asks_again(self):
		exit_code, options, stdout, _ = self.run_setup(answers="Work\nwork\nbob\n" + "\n" * 7, stdin_type=TerminalInput)
		self.assertEqual((exit_code, options.username), (0, "bob"))
		self.assertIn("user name 'work' must differ from the Windows computer name WORK, which comes from the VM name\nWindows user name [macuser]: ", stdout)

	def test_mac_user_name_that_windows_refuses_gets_a_new_default(self):
		self.mac_username = "guest"
		_, options, stdout, _ = self.run_setup("--yes")
		self.assertEqual(options.username, "user")
		self.assertIn("Windows cannot use your Mac user name 'guest'. The Windows user name is 'user'.\n", stdout)
		_, options, stdout, _ = self.run_setup(answers="\n" * 10)
		self.assertEqual(options.username, "user")
		self.assertIn("Windows user name [user]: ", stdout)

	def test_end_of_input_uses_defaults(self):
		exit_code, options, _, _ = self.run_setup(answers="")
		self.assertEqual(exit_code, 0)
		self.assertEqual(options.name, "Windows")

	def run_setup_in_terminal(self, *argv, menu_answers, answers="\n" * 6):
		with fake_terminal_menu(*menu_answers) as menus:
			result = self.run_setup(*argv, answers=answers, stdin_type=TerminalInput, stdout_type=TerminalOutput)
		return menus, result

	def test_menus_start_with_the_defaults(self):
		menus, (exit_code, options, stdout, stderr) = self.run_setup_in_terminal(menu_answers=[menu_indexes("nvda"), EDITIONS.index("Pro")])
		self.assertEqual(exit_code, 0, stderr)
		self.assertEqual((options.software, options.edition), (("nvda",), "Pro"))
		self.assertEqual([menu.entries for menu in menus], [[app.label for app in APPS], EDITIONS])
		self.assertEqual(menus[0].settings["title"], "Install extra applications? Press Space to select or unselect, then press Enter.")
		self.assertEqual(menus[0].settings["preselected_entries"], list(menu_indexes("nvda")))
		self.assertEqual(menus[1].settings["title"], "Windows 11 edition. Use the arrow keys, then press Enter.")
		self.assertEqual(menus[1].settings["cursor_index"], EDITIONS.index("Pro"))
		self.assertIn("[no]: Software: NVDA screen reader\nEdition: Pro\n", stdout)

	def test_menus_start_with_the_flags(self):
		menus, (_, options, stdout, _) = self.run_setup_in_terminal("--software", "none", "--edition", "Home N", menu_answers=[(), EDITIONS.index("Home N")])
		self.assertEqual((options.software, options.edition), ((), "Home N"))
		self.assertEqual(menus[0].settings["preselected_entries"], [])
		self.assertEqual(menus[1].settings["cursor_index"], EDITIONS.index("Home N"))
		self.assertIn("Software: none\nEdition: Home N\n", stdout)

	def test_menus_select_several_programs(self):
		menus, (_, options, stdout, _) = self.run_setup_in_terminal("--software", "scoop,nvda", menu_answers=[menu_indexes("winget", "notepad2"), EDITIONS.index("Home")])
		self.assertEqual(sorted(menus[0].settings["preselected_entries"]), sorted(menu_indexes("scoop", "nvda")))
		self.assertEqual((options.software, options.start_screen_reader, options.edition), (("winget", "notepad2"), None, "Home"))
		self.assertIn("Software: {}\nEdition: Home\n".format(labels("winget", "notepad2")), stdout)

	def test_menu_shows_again_after_two_task_manager_replacements(self):
		menus, (exit_code, options, stdout, stderr) = self.run_setup_in_terminal(menu_answers=[menu_indexes(*RIVALS), menu_indexes(RIVALS[1]), EDITIONS.index("Pro")])
		self.assertEqual(exit_code, 0, stderr)
		self.assertEqual(options.software, RIVALS[1:])
		self.assertEqual(menus[1].entries, menus[0].entries)
		self.assertEqual(menus[1].settings["preselected_entries"], list(menu_indexes(*RIVALS)))
		self.assertIn("[no]: {}\nSoftware: {}\n".format(one_replacement_message(), labels(RIVALS[1])), stdout)

	def test_menu_asks_which_screen_reader_starts(self):
		menus, (exit_code, options, stdout, stderr) = self.run_setup_in_terminal(menu_answers=[menu_indexes("nvda", "jaws"), 1, EDITIONS.index("Pro")])
		self.assertEqual(exit_code, 0, stderr)
		self.assertEqual((options.software, options.start_screen_reader), (("nvda", "jaws"), "jaws"))
		self.assertEqual(menus[1].entries, ["NVDA screen reader", "JAWS screen reader"])
		self.assertEqual(menus[1].settings["title"], "Which screen reader starts at sign-in? Use the arrow keys, then press Enter.")
		self.assertEqual(menus[1].settings["cursor_index"], 0)
		self.assertIn("Software: NVDA screen reader, JAWS screen reader\nStart at sign-in: JAWS screen reader\nEdition: Pro\n", stdout)

	def test_menu_skips_the_question_when_the_flag_names_the_screen_reader(self):
		menus, (_, options, _, _) = self.run_setup_in_terminal("--start-screen-reader", "jaws", menu_answers=[menu_indexes("nvda", "jaws"), EDITIONS.index("Pro")])
		self.assertEqual(len(menus), 2)
		self.assertEqual(options.start_screen_reader, "jaws")

	def test_flag_naming_a_screen_reader_unchecked_in_the_menu_stops_setup(self):
		menus, (exit_code, options, _, stderr) = self.run_setup_in_terminal("--software", "nvda,jaws", "--start-screen-reader", "jaws", menu_answers=[menu_indexes("nvda")])
		self.assertEqual((exit_code, options, len(menus)), (1, None, 1))
		self.assertIn("--start-screen-reader jaws is not a screen reader that setup installs", stderr)

	def test_cancel_in_either_menu_stops_setup(self):
		for menu_answers in ([FakeTerminalMenu.CANCEL], [menu_indexes("nvda"), FakeTerminalMenu.CANCEL]):
			with self.subTest(menu_answers=menu_answers):
				menus, (exit_code, options, _, stderr) = self.run_setup_in_terminal(menu_answers=menu_answers)
				self.assertEqual(len(menus), len(menu_answers))
				self.assertEqual((exit_code, options, stderr), (1, None, "wn: error: setup was canceled. No VM was created\n"))

	def test_terminal_that_cannot_show_menus_uses_the_text_prompts(self):
		answers = "\n".join(["Work", "carter", "6", "6", "100", "yes", "0", "Education"]) + "\n"
		for error in (
			OSError(6, "Device not configured"),
			termios.error(25, "Inappropriate ioctl for device"),
			NotImplementedError("no TERM"),
			subprocess.CalledProcessError(3, ["tput", "colors"]),
		):
			with self.subTest(error=error):
				_, (exit_code, options, stdout, stderr) = self.run_setup_in_terminal(menu_answers=[error], answers=answers)
				self.assertEqual((exit_code, stderr), (0, ""))
				self.assertEqual((options.name, options.username, options.cpus, options.memory_mib, options.disk_gib, options.headless), ("Work", "carter", 6, 6144, 100, True))
				self.assertEqual((options.software, options.edition), ((), "Education"))
				self.assertIn("[no]: Cannot show a menu: the terminal failed ({}). Type your answers instead.\nInstall extra applications?\n".format(error), stdout)
				self.assertEqual(stdout.count("VM name"), 1)

	def test_missing_menu_library_uses_the_text_prompts(self):
		with mock.patch.dict(sys.modules, {"simple_term_menu": None}):
			exit_code, options, stdout, stderr = self.run_setup(answers="\n" * 6 + "0\nEducation\n", stdin_type=TerminalInput, stdout_type=TerminalOutput)
		self.assertEqual((exit_code, stderr), (0, ""))
		self.assertEqual((options.software, options.edition), ((), "Education"))
		self.assertIn("Cannot show a menu: the simple-term-menu package is missing. Type your answers instead.\n", stdout)
		self.assertNotIn("upgrade", stdout)

	def test_second_menu_that_cannot_open_keeps_the_first_answer(self):
		_, (exit_code, options, stdout, stderr) = self.run_setup_in_terminal(menu_answers=[(), OSError(6, "Device not configured")], answers="\n" * 7 + "Education\n")
		self.assertEqual((exit_code, stderr), (0, ""))
		self.assertEqual((options.software, options.edition), ((), "Education"))
		self.assertIn("Numbers separated by commas, 0 for none [0]: ", stdout)

	def test_failure_in_an_open_menu_stops_setup(self):
		for error in (OSError(5, "Input/output error"), termios.error(5, "Input/output error")):
			for menu_answers in ([ShowError(error)], [menu_indexes("nvda"), ShowError(error)]):
				with self.subTest(error=error, menu_answers=menu_answers):
					_, (exit_code, options, stdout, stderr) = self.run_setup_in_terminal(menu_answers=menu_answers)
					self.assertEqual((exit_code, options), (1, None))
					self.assertEqual(stderr, "wn: error: the terminal failed while a menu was open ({})\n".format(error))
					self.assertNotIn("Type your answers instead", stdout)

	def test_no_menu_without_a_terminal_for_both_input_and_output(self):
		edition_list = "Windows 11 editions:\n" + "".join("  {}\n".format(edition) for edition in EDITIONS)
		for stdin_type, stdout_type in ((io.StringIO, TerminalOutput), (TerminalInput, io.StringIO), (io.StringIO, io.StringIO)):
			with self.subTest(stdin_type=stdin_type, stdout_type=stdout_type), mock.patch.dict(sys.modules, {"simple_term_menu": None}):
				exit_code, options, stdout, stderr = self.run_setup(answers="\n" * 9, stdin_type=stdin_type, stdout_type=stdout_type)
				self.assertEqual(exit_code, 0, stderr)
				self.assertEqual((options.software, options.edition), (("nvda",), "Pro"))
				self.assertIn("Numbers separated by commas, 0 for none [{}]: ".format(menu_numbers("nvda")) + edition_list + "Windows 11 edition [Pro]: ", stdout)

	def test_remap_question_defaults_to_yes(self):
		exit_code, options, stdout, _ = self.run_setup(answers="\n" * 10)
		self.assertEqual(exit_code, 0)
		self.assertTrue(options.remap_caps_lock)
		self.assertTrue(stdout.endswith("Windows 11 edition [Pro]: " + REMAP_QUESTION + " [yes]: " + PRIVACY_QUESTION + " [n]: \n"), stdout)

	def test_remap_question_takes_no(self):
		_, options, _, _ = self.run_setup(answers="\n" * 9 + "no\n")
		self.assertFalse(options.remap_caps_lock)

	def test_remap_question_is_asked_for_jaws_alone(self):
		_, options, stdout, _ = self.run_setup("--software", "jaws", answers="\n" * 10)
		self.assertTrue(options.remap_caps_lock)
		self.assertIn(REMAP_QUESTION, stdout)

	def test_remap_question_is_skipped_without_a_screen_reader(self):
		_, options, stdout, _ = self.run_setup(answers="\n" * 7 + "0\n\n")
		self.assertFalse(options.remap_caps_lock)
		self.assertNotIn(REMAP_QUESTION, stdout)

	def test_remap_question_is_skipped_when_caps_lock_is_mapped(self):
		write_config(self.home.name, {"keymap": {"caps_lock": "kp_1"}})
		_, options, stdout, _ = self.run_setup(answers="\n" * 9)
		self.assertFalse(options.remap_caps_lock)
		self.assertNotIn(REMAP_QUESTION, stdout)

	def test_existing_caps_lock_to_keypad_0_counts_as_yes(self):
		write_config(self.home.name, {"keymap": {"caps_lock": "kp_0"}})
		for arguments in ((), ("--yes",)):
			with self.subTest(arguments=arguments):
				_, options, stdout, _ = self.run_setup(*arguments, answers="\n" * 9)
				self.assertTrue(options.remap_caps_lock)
				self.assertNotIn(REMAP_QUESTION, stdout)

	def test_remap_flag_skips_the_question(self):
		_, options, stdout, _ = self.run_setup("--remap-capslock", answers="\n" * 9)
		self.assertTrue(options.remap_caps_lock)
		self.assertNotIn(REMAP_QUESTION, stdout)

	def test_yes_does_not_remap(self):
		_, options, stdout, _ = self.run_setup("--yes")
		self.assertFalse(options.remap_caps_lock)
		self.assertNotIn(REMAP_QUESTION, stdout)

	def test_yes_with_remap_flag(self):
		_, options, _, _ = self.run_setup("--yes", "--remap-capslock")
		self.assertTrue(options.remap_caps_lock)

	def test_remap_question_after_the_menus(self):
		_, (exit_code, options, stdout, stderr) = self.run_setup_in_terminal(menu_answers=[(0,), EDITIONS.index("Pro")], answers="\n" * 6 + "no\n")
		self.assertEqual((exit_code, stderr), (0, ""))
		self.assertFalse(options.remap_caps_lock)
		self.assertTrue(stdout.endswith("Edition: Pro\n" + REMAP_QUESTION + " [yes]: " + PRIVACY_QUESTION + " [n]: \n"), stdout)
		self.assertEqual(stdout.count(REMAP_QUESTION), 1)

	def test_remap_question_after_the_typed_answers_when_menus_fail(self):
		_, (exit_code, options, stdout, stderr) = self.run_setup_in_terminal(menu_answers=[OSError(6, "Device not configured")], answers="\n" * 8 + "no\n")
		self.assertEqual((exit_code, stderr), (0, ""))
		self.assertFalse(options.remap_caps_lock)
		self.assertEqual(stdout.count(REMAP_QUESTION), 1)

	def test_iot_enterprise_ltsc_is_in_the_menu_and_the_typed_list(self):
		self.assertEqual(EDITIONS[-1], LTSC)
		menus, (_, options, _, _) = self.run_setup_in_terminal(menu_answers=[menu_indexes("nvda"), EDITIONS.index(LTSC)])
		self.assertIn(LTSC, menus[1].entries)
		self.assertEqual(options.edition, LTSC)
		with mock.patch.dict(sys.modules, {"simple_term_menu": None}):
			exit_code, options, stdout, _ = self.run_setup(answers="\n" * 8 + LTSC + "\n")
		self.assertEqual((exit_code, options.edition), (0, LTSC))
		self.assertIn("  Education N\n  IoT Enterprise LTSC\nWindows 11 edition [Pro]: ", stdout)

	def test_edition_flag_takes_iot_enterprise_ltsc(self):
		_, options, _, _ = self.run_setup("--yes", "--edition", LTSC)
		self.assertEqual(options.edition, LTSC)

	def write_iso(self, data=b"my windows iso"):
		path = os.path.join(self.home.name, "my windows.iso")
		with open(path, "wb") as iso:
			iso.write(data)
		return path

	def pin_ltsc_hash(self, data):
		pinned_iso = dataclasses.replace(EDITION_TABLE[LTSC].pinned_iso, sha256=hashlib.sha256(data).hexdigest())
		return mock.patch.dict("wn.cli.EDITIONS", {LTSC: dataclasses.replace(EDITION_TABLE[LTSC], pinned_iso=pinned_iso)})

	def test_iso_for_a_consumer_edition_is_passed_without_a_hash_check(self):
		iso = self.write_iso()
		with mock.patch("wn.cli.sha256_of_file") as sha256_of_file:
			exit_code, options, stdout, stderr = self.run_setup("--yes", "--iso", iso)
		self.assertEqual((exit_code, stderr, stdout), (0, "", ""))
		self.assertEqual((options.edition, options.iso), ("Pro", iso))
		sha256_of_file.assert_not_called()

	def pin_ltsc_iso(self, data):
		pinned_iso = dataclasses.replace(EDITION_TABLE[LTSC].pinned_iso, sha256=hashlib.sha256(data).hexdigest(), size=len(data))
		return mock.patch.dict("wn.cli.EDITIONS", {LTSC: dataclasses.replace(EDITION_TABLE[LTSC], pinned_iso=pinned_iso)})

	def assert_ltsc_iso_for_pro_shown(self, iso, stdout):
		self.assertIn("Checking the SHA256 of {}\nWarning: {} is the IoT Enterprise LTSC ISO. It does not have Windows 11 Pro, so Windows Setup will fail. To install IoT Enterprise LTSC, add --edition 'IoT Enterprise LTSC'.\n".format(iso, iso), stdout)

	def test_ltsc_iso_for_the_default_edition_warns_and_continues_with_yes_flag(self):
		iso = self.write_iso()
		with self.pin_ltsc_iso(b"my windows iso"):
			exit_code, options, stdout, stderr = self.run_setup("--yes", "--iso", iso)
		self.assertEqual((exit_code, stderr), (0, ""))
		self.assertEqual((options.edition, options.iso), ("Pro", iso))
		self.assert_ltsc_iso_for_pro_shown(iso, stdout)
		self.assertNotIn("Use this ISO anyway?", stdout)

	def test_ltsc_iso_for_a_consumer_edition_stops_after_no(self):
		iso = self.write_iso()
		with self.pin_ltsc_iso(b"my windows iso"):
			exit_code, options, stdout, stderr = self.run_setup("--iso", iso, answers="\n" * 10 + "n\n", stdin_type=TerminalInput)
		self.assertEqual((exit_code, options, stderr), (1, None, ""))
		self.assert_ltsc_iso_for_pro_shown(iso, stdout)
		self.assertTrue(stdout.endswith("Use this ISO anyway? [y/N]: setup was canceled. No VM was created\n"), stdout)

	def test_ltsc_iso_for_a_consumer_edition_without_a_terminal_asks_for_yes(self):
		iso = self.write_iso()
		with self.pin_ltsc_iso(b"my windows iso"):
			exit_code, options, _, stderr = self.run_setup("--iso", iso, answers="\n" * 9, stdin_type=io.StringIO)
		self.assertEqual((exit_code, options), (1, None))
		self.assertEqual(stderr, "wn: error: cannot ask whether to use this ISO because input is not a terminal. Add --yes to use it anyway\n")

	def test_iso_with_the_ltsc_size_but_another_hash_continues_for_a_consumer_edition(self):
		iso = self.write_iso(b"other iso data")
		with self.pin_ltsc_iso(b"my windows iso"):
			exit_code, options, stdout, stderr = self.run_setup("--yes", "--iso", iso)
		self.assertEqual((exit_code, stderr, stdout), (0, "", "Checking the SHA256 of {}\n".format(iso)))
		self.assertEqual((options.edition, options.iso), ("Pro", iso))

	def assert_iso_read_error(self, iso, result):
		exit_code, options, _, stderr = result
		self.assertEqual((exit_code, options), (1, None))
		self.assertEqual(stderr, "wn: error: cannot read the ISO {}: Input/output error\n".format(iso))

	def test_iso_that_cannot_be_hashed_for_its_pinned_edition_gives_an_error(self):
		iso = self.write_iso()
		with mock.patch("wn.cli.sha256_of_file", side_effect=OSError(errno.EIO, "Input/output error")):
			self.assert_iso_read_error(iso, self.run_setup("--yes", "--edition", LTSC, "--iso", iso))

	def test_iso_that_cannot_be_hashed_for_a_consumer_edition_gives_an_error(self):
		iso = self.write_iso()
		with self.pin_ltsc_iso(b"my windows iso"), mock.patch("wn.cli.sha256_of_file", side_effect=OSError(errno.EIO, "Input/output error")):
			self.assert_iso_read_error(iso, self.run_setup("--yes", "--iso", iso))

	def test_iso_whose_size_cannot_be_read_gives_an_error(self):
		iso = self.write_iso()
		with mock.patch("wn.cli.os.path.getsize", side_effect=OSError(errno.EIO, "Input/output error")):
			self.assert_iso_read_error(iso, self.run_setup("--yes", "--iso", iso))

	def test_without_iso_the_option_is_none(self):
		_, options, _, _ = self.run_setup("--yes", "--edition", LTSC)
		self.assertIsNone(options.iso)

	def test_iso_with_the_pinned_hash_continues_without_a_question(self):
		iso = self.write_iso()
		with self.pin_ltsc_hash(b"my windows iso"):
			exit_code, options, stdout, stderr = self.run_setup("--edition", LTSC, "--iso", iso, answers="\n" * 8, stdin_type=TerminalInput)
		self.assertEqual((exit_code, stderr), (0, ""))
		self.assertEqual((options.edition, options.iso), (LTSC, iso))
		self.assertTrue(stdout.endswith("Checking the SHA256 of {}\n".format(iso)), stdout)

	def run_setup_with_wrong_iso(self, *argv, answers="\n" * 8, stdin_type=TerminalInput):
		iso = self.write_iso()
		with self.pin_ltsc_hash(b"the real iso"):
			result = self.run_setup("--edition", LTSC, "--iso", iso, *argv, answers=answers, stdin_type=stdin_type)
		return iso, result

	def assert_mismatch_shown(self, iso, stdout):
		self.assertIn("Warning: {} is not the IoT Enterprise LTSC ISO that wn expects.".format(iso), stdout)
		self.assertIn("Expected SHA256: {}\n".format(hashlib.sha256(b"the real iso").hexdigest()), stdout)
		self.assertIn("Found SHA256:    {}\n".format(hashlib.sha256(b"my windows iso").hexdigest()), stdout)

	def test_iso_with_another_hash_continues_after_yes(self):
		iso, (exit_code, options, stdout, stderr) = self.run_setup_with_wrong_iso(answers="\n" * 10 + "y\n")
		self.assertEqual((exit_code, stderr), (0, ""))
		self.assertEqual(options.iso, iso)
		self.assert_mismatch_shown(iso, stdout)
		self.assertTrue(stdout.endswith("Use this ISO anyway? [y/N]: "), stdout)

	def test_iso_with_another_hash_stops_after_no(self):
		iso, (exit_code, options, stdout, stderr) = self.run_setup_with_wrong_iso(answers="\n" * 10 + "n\n")
		self.assertEqual((exit_code, options, stderr), (1, None, ""))
		self.assert_mismatch_shown(iso, stdout)
		self.assertTrue(stdout.endswith("Use this ISO anyway? [y/N]: setup was canceled. No VM was created\n"), stdout)
		with open(iso, "rb") as file:
			self.assertEqual(file.read(), b"my windows iso")

	def test_iso_with_another_hash_continues_with_yes_flag(self):
		iso, (exit_code, options, stdout, stderr) = self.run_setup_with_wrong_iso("--yes", answers="")
		self.assertEqual((exit_code, stderr), (0, ""))
		self.assertEqual(options.iso, iso)
		self.assert_mismatch_shown(iso, stdout)
		self.assertNotIn("Use this ISO anyway?", stdout)

	def test_iso_with_another_hash_without_a_terminal_asks_for_yes(self):
		_, (exit_code, options, _, stderr) = self.run_setup_with_wrong_iso(stdin_type=io.StringIO)
		self.assertEqual((exit_code, options), (1, None))
		self.assertEqual(stderr, "wn: error: cannot ask whether to use this ISO because input is not a terminal. Add --yes to use it anyway\n")

	def test_missing_iso_stops_setup_before_any_question(self):
		missing = os.path.join(self.home.name, "missing.iso")
		exit_code, options, stdout, stderr = self.run_setup("--iso", missing, answers="\n" * 9)
		self.assertEqual((exit_code, options, stdout), (1, None, ""))
		self.assertEqual(stderr, "wn: error: cannot read the ISO {}: No such file or directory\n".format(missing))

	def test_unreadable_iso_stops_setup(self):
		exit_code, options, _, stderr = self.run_setup("--yes", "--iso", self.home.name)
		self.assertEqual((exit_code, options), (1, None))
		self.assertEqual(stderr, "wn: error: cannot read the ISO {}: Is a directory\n".format(self.home.name))

	def test_yes_shows_no_menu_in_a_terminal(self):
		with mock.patch.dict(sys.modules, {"simple_term_menu": None}):
			exit_code, options, stdout, _ = self.run_setup("--yes", stdin_type=TerminalInput, stdout_type=TerminalOutput)
		self.assertEqual((exit_code, options.software, options.edition, stdout), (0, ("nvda",), "Pro", ""))

	def test_privacy_question_defaults_to_keeping_all_on(self):
		exit_code, options, stdout, _ = self.run_setup(answers="\n" * 11)
		self.assertEqual(exit_code, 0)
		self.assertEqual(options.privacy_off, ())
		self.assertIn(REMAP_QUESTION + " [yes]: " + PRIVACY_QUESTION + " [n]: ", stdout)

	def test_privacy_question_takes_yes(self):
		_, options, _, _ = self.run_setup(answers="\n" * 10 + "y\n")
		self.assertEqual(options.privacy_off, PRIVACY_NAMES)

	def test_privacy_question_takes_no(self):
		_, options, _, _ = self.run_setup(answers="\n" * 10 + "no\n")
		self.assertEqual(options.privacy_off, ())

	def test_privacy_question_asks_again_after_a_bad_answer(self):
		_, options, stdout, _ = self.run_setup(answers="\n" * 9 + "maybe\ny\n", stdin_type=TerminalInput)
		self.assertEqual(options.privacy_off, PRIVACY_NAMES)
		self.assertIn("Answer y, n, or c\n", stdout)
		self.assertEqual(stdout.count(PRIVACY_QUESTION), 2)

	def test_privacy_question_is_asked_without_a_screen_reader(self):
		_, options, stdout, _ = self.run_setup(answers="\n" * 7 + "0\n\ny\n")
		self.assertNotIn(REMAP_QUESTION, stdout)
		self.assertEqual(options.privacy_off, PRIVACY_NAMES)

	def test_privacy_choice_by_typed_numbers(self):
		_, options, stdout, _ = self.run_setup(answers="\n" * 10 + "c\n6,1\n")
		self.assertEqual(options.privacy_off, ("location", "tailored-experiences"))
		self.assertIn("Windows tracking and data collection to turn off:\n" + "".join("  {}. {}\n".format(number, label) for number, label in enumerate(PRO_PRIVACY_LABELS, start=1)), stdout)
		self.assertIn("Numbers separated by commas, 0 for none [0]: ", stdout)

	def test_privacy_typed_numbers_ask_again_when_out_of_range(self):
		_, options, stdout, _ = self.run_setup(answers="\n" * 9 + "c\n7\n2\n", stdin_type=TerminalInput)
		self.assertEqual(options.privacy_off, ("find-my-device",))
		self.assertIn("Enter numbers from 1 to 6, separated by commas\n", stdout)

	def test_privacy_typed_zero_keeps_all_on(self):
		_, options, _, _ = self.run_setup(answers="\n" * 10 + "c\n0\n")
		self.assertEqual(options.privacy_off, ())

	def test_privacy_diagnostic_label_for_education(self):
		_, _, stdout, _ = self.run_setup(answers="\n" * 8 + "Education\n\nc\n0\n")
		self.assertIn("  3. Diagnostic data (turn off)\n", stdout)

	def test_privacy_menu(self):
		menus, (exit_code, options, stdout, stderr) = self.run_setup_in_terminal(menu_answers=[menu_indexes("nvda"), EDITIONS.index("Pro"), (0, 2)], answers="\n" * 7 + "c\n")
		self.assertEqual((exit_code, stderr), (0, ""))
		self.assertEqual(options.privacy_off, ("location", "diagnostic-data"))
		self.assertEqual(menus[2].entries, PRO_PRIVACY_LABELS)
		self.assertEqual(menus[2].settings["title"], "Windows tracking and data collection to turn off. Press Space to select or unselect, then press Enter.")
		self.assertEqual(menus[2].settings["preselected_entries"], [])
		self.assertTrue(stdout.endswith("Turn off: Location, Diagnostic data (lower to Required)\n"), stdout)

	def test_privacy_menu_with_nothing_checked(self):
		_, (exit_code, options, stdout, _) = self.run_setup_in_terminal(menu_answers=[menu_indexes("nvda"), EDITIONS.index("Pro"), ()], answers="\n" * 7 + "c\n")
		self.assertEqual((exit_code, options.privacy_off), (0, ()))
		self.assertTrue(stdout.endswith("Turn off: none\n"), stdout)

	def test_escape_in_the_privacy_menu_cancels_setup(self):
		_, (exit_code, options, _, stderr) = self.run_setup_in_terminal(menu_answers=[menu_indexes("nvda"), EDITIONS.index("Pro"), FakeTerminalMenu.CANCEL], answers="\n" * 7 + "c\n")
		self.assertEqual((exit_code, options), (1, None))
		self.assertEqual(stderr, "wn: error: setup was canceled. No VM was created\n")

	def test_privacy_menu_that_cannot_open_uses_typed_numbers(self):
		error = OSError(6, "Device not configured")
		_, (exit_code, options, stdout, stderr) = self.run_setup_in_terminal(menu_answers=[menu_indexes("nvda"), EDITIONS.index("Pro"), error], answers="\n" * 7 + "c\n2,3\n")
		self.assertEqual((exit_code, stderr), (0, ""))
		self.assertEqual(options.privacy_off, ("find-my-device", "diagnostic-data"))
		self.assertIn("Cannot show a menu: the terminal failed ({}). Type your answers instead.\nWindows tracking and data collection to turn off:\n".format(error), stdout)

	def test_privacy_flag_skips_the_question(self):
		_, options, stdout, _ = self.run_setup("--privacy-off", answers="\n" * 10)
		self.assertEqual(options.privacy_off, PRIVACY_NAMES)
		self.assertNotIn(PRIVACY_QUESTION, stdout)

	def test_yes_keeps_privacy_settings_on(self):
		_, options, stdout, _ = self.run_setup("--yes")
		self.assertEqual(options.privacy_off, ())
		self.assertNotIn(PRIVACY_QUESTION, stdout)

	def test_yes_with_privacy_flag(self):
		_, options, _, _ = self.run_setup("--yes", "--privacy-off")
		self.assertEqual(options.privacy_off, PRIVACY_NAMES)
