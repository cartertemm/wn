import argparse
import io
import json
import os
import plistlib
import select
import signal
import subprocess
import tempfile
import sys
import threading
import time
import unittest
from unittest import mock

import fakes
from fake_qmp_server import TCPFakeQMPServer, reply
from fakes import pin_wn_command, unused_port, write_config, write_one_vm_config
from wn import agent, battery_access
from wn.agent import (
	BOOTOUT_POLL_SECONDS,
	BOOTOUT_WAIT_SECONDS,
	LAUNCHD_LABEL,
	OLD_CAMERA_PID_FILE,
	AgentError,
	AgentServices,
	HelperSupervisor,
	battery_status,
	camera_pid_file_path,
	keymap_pid_file_path,
	keymap_state_file_path,
	install_launch_agent,
	launch_agent_path,
	parse_pmset,
	pid_file_path,
	power_change_waiter,
	run_agent_command,
	uninstall_launch_agent,
)
from wn.appbundle import AppBundleError, app_path, camera_executable_path, executable_path, keymap_executable_path
from wn.battery_file import BatteryFile, prepare_battery_file
from wn.battery_sync import BLOCK_SIZE, decode_block
from wn.cli import main
from wn.config import Config, VMSettings, config_path, load_config
from wn.utm_config import default_battery_file


def setUpModule():
	pin_wn_command()


UPDATED = "2026-11-11T12:00:00Z"
CHARGING_NO_ESTIMATE = (
	"Now drawing from 'AC Power'\n"
	" -InternalBattery-0 (id=22675555)\t96%; charging; (no estimate) present: true\n"
)
CHARGING_WITH_TIME = (
	"Now drawing from 'AC Power'\n"
	" -InternalBattery-0 (id=22675555)\t55%; charging; 1:23 remaining present: true\n"
)
DISCHARGING = (
	"Now drawing from 'Battery Power'\n"
	" -InternalBattery-0 (id=22675555)\t83%; discharging; 4:12 remaining present: true\n"
)
DISCHARGING_NO_ESTIMATE = (
	"Now drawing from 'Battery Power'\n"
	" -InternalBattery-0 (id=22675555)\t83%; discharging; (no estimate) present: true\n"
)
CHARGED = (
	"Now drawing from 'AC Power'\n"
	" -InternalBattery-0 (id=22675555)\t100%; charged; 0:00 remaining present: true\n"
)
NOT_CHARGING = (
	"Now drawing from 'AC Power'\n"
	" -InternalBattery-0 (id=22675555)\t80%; AC attached; not charging present: true\n"
)
FINISHING_CHARGE = (
	"Now drawing from 'AC Power'\n"
	" -InternalBattery-0 (id=22675555)\t98%; finishing charge; 0:05 remaining present: true\n"
)
DESKTOP = "Now drawing from 'AC Power'\n"
DESKTOP_WITH_UPS = (
	"Now drawing from 'AC Power'\n"
	" -Back-UPS ES 550 (id=123)\t100%; charged; 0:00 remaining present: true\n"
)
UID = os.getuid()
TARGET = "gui/{}/{}".format(UID, LAUNCHD_LABEL)
LAUNCHCTL_NOT_LOADED = 113
LAUNCHCTL_PRINT_RUNNING = (
	"gui/501/com.wn.agent = {\n"
	"\tactive count = 1\n"
	"\tstate = running\n"
	"\tpid = 4242\n"
	"\tlast exit code = (never exited)\n"
	"}\n"
)
LAUNCHCTL_PRINT_STOPPED = (
	"gui/501/com.wn.agent = {\n"
	"\tactive count = 0\n"
	"\tstate = not running\n"
	"\tlast exit code = 0\n"
	"}\n"
)


def completed(stdout="", returncode=0):
	return subprocess.CompletedProcess([], returncode, stdout=stdout, stderr="")


def stop_at_once(seconds):
	return True


FAKE_WAITER = (stop_at_once, 30)


def stub_power_change_waiter(test):
	patcher = mock.patch("wn.agent.power_change_waiter", return_value=FAKE_WAITER)
	patcher.start()
	test.addCleanup(patcher.stop)


def stub_share_supervisor(test):
	patcher = mock.patch("wn.agent.SftpServerSupervisor")
	supervisor_class = patcher.start()
	test.addCleanup(patcher.stop)
	return supervisor_class


def share_item(name="Projects", **changes):
	return fakes.share_item(name=name, mac_path="/Users/c/" + name, vm_path="C:\\Users\\c\\" + name, **changes)


class FakeLaunchctl:
	"""Stands in for subprocess.run. Records each launchctl argv and answers with canned results per verb."""

	def __init__(self, print_result=None, results=None):
		self.calls = []
		self.results = {"print": print_result or completed("", returncode=LAUNCHCTL_NOT_LOADED)}
		self.results.update(results or {})

	def __call__(self, argv, **_):
		if argv[0] == "/usr/bin/pmset":
			return completed(DISCHARGING)
		self.calls.append(argv[1:])
		return self.results.get(argv[1], completed())


def running_qmp_server():
	return TCPFakeQMPServer({"query-status": lambda request: [reply(request, {"running": True, "status": "running"})]})


class ParsePmsetTests(unittest.TestCase):
	def parse(self, text):
		return parse_pmset(text, UPDATED)

	def test_charging_without_estimate(self):
		self.assertEqual(self.parse(CHARGING_NO_ESTIMATE), {
			"present": True,
			"percent": 96,
			"charging": True,
			"on_ac": True,
			"minutes_remaining": None,
			"updated": UPDATED,
		})

	def test_charging_with_time(self):
		status = self.parse(CHARGING_WITH_TIME)
		self.assertEqual((status["percent"], status["charging"], status["minutes_remaining"]), (55, True, 83))

	def test_discharging(self):
		status = self.parse(DISCHARGING)
		self.assertEqual((status["percent"], status["charging"], status["on_ac"], status["minutes_remaining"]), (83, False, False, 252))

	def test_discharging_without_estimate(self):
		self.assertIsNone(self.parse(DISCHARGING_NO_ESTIMATE)["minutes_remaining"])

	def test_charged_has_no_time(self):
		status = self.parse(CHARGED)
		self.assertEqual((status["percent"], status["charging"], status["on_ac"], status["minutes_remaining"]), (100, False, True, None))

	def test_ac_attached_not_charging(self):
		status = self.parse(NOT_CHARGING)
		self.assertEqual((status["percent"], status["charging"], status["on_ac"], status["minutes_remaining"]), (80, False, True, None))

	def test_finishing_charge_counts_as_charging(self):
		status = self.parse(FINISHING_CHARGE)
		self.assertEqual((status["charging"], status["minutes_remaining"]), (True, 5))

	def test_desktop_without_battery(self):
		self.assertEqual(self.parse(DESKTOP), {
			"present": False,
			"percent": None,
			"charging": False,
			"on_ac": True,
			"minutes_remaining": None,
			"updated": UPDATED,
		})

	def test_ups_is_not_the_mac_battery(self):
		self.assertFalse(self.parse(DESKTOP_WITH_UPS)["present"])


class BatteryStatusTests(unittest.TestCase):
	def test_runs_pmset(self):
		run = mock.Mock(return_value=completed(DISCHARGING))
		status = battery_status(run=run)
		run.assert_called_once_with(["/usr/bin/pmset", "-g", "batt"], capture_output=True, text=True)
		self.assertEqual(status["percent"], 83)
		self.assertTrue(status["updated"].endswith("Z"))

	def test_pmset_failure(self):
		run = mock.Mock(return_value=completed("", returncode=1))
		with self.assertRaises(AgentError):
			battery_status(run=run)


class LaunchAgentTests(unittest.TestCase):
	def setUp(self):
		self.home = tempfile.TemporaryDirectory()
		self.addCleanup(self.home.cleanup)
		patcher = mock.patch.dict(os.environ, {"HOME": self.home.name})
		patcher.start()
		self.addCleanup(patcher.stop)
		self.run = mock.Mock(return_value=completed())
		self.path = os.path.join(self.home.name, "Library", "LaunchAgents", LAUNCHD_LABEL + ".plist")

	def test_path(self):
		self.assertEqual(launch_agent_path(), self.path)

	def test_install_writes_plist_and_loads_it(self):
		written = install_launch_agent("/usr/bin/python3", "/repo dir", run=self.run, uid=501)
		self.assertEqual(written, self.path)
		with open(self.path, "rb") as plist_file:
			plist = plistlib.load(plist_file)
		self.assertEqual(plist["Label"], LAUNCHD_LABEL)
		self.assertEqual(plist["ProgramArguments"], [executable_path(), "/usr/bin/python3", "-m", "wn", "agent", "start", "--foreground"])
		self.assertEqual(plist["WorkingDirectory"], "/repo dir")
		self.assertTrue(plist["RunAtLoad"])
		self.assertEqual(plist["KeepAlive"], {"SuccessfulExit": False})
		self.assertEqual(plist["ProcessType"], "Standard")
		self.assertEqual(plist["StandardErrorPath"], os.path.join(self.home.name, "Library", "Logs", "wn-agent.log"))
		self.assertEqual(self.run.call_args_list[-1], mock.call(["/bin/launchctl", "bootstrap", "gui/501", self.path], capture_output=True, text=True))

	def test_install_builds_the_app_before_loading_it(self):
		install_launch_agent("/usr/bin/python3", "/repo", run=self.run, uid=501)
		commands = [call.args[0][0] for call in self.run.call_args_list]
		self.assertEqual(commands, ["/usr/bin/clang", "/usr/bin/clang", "/usr/bin/clang", "/usr/bin/codesign", "/usr/bin/tccutil", "/bin/launchctl"])
		self.assertTrue(os.path.isfile(os.path.join(app_path(), "Contents", "Info.plist")))

	def test_install_reports_a_build_failure_without_loading(self):
		self.run.return_value = subprocess.CompletedProcess([], 1, stdout="", stderr="no developer tools")
		with self.assertRaises(AppBundleError):
			install_launch_agent("/usr/bin/python3", "/repo", run=self.run, uid=501)
		self.assertFalse(os.path.exists(self.path))

	def test_install_escapes_xml(self):
		install_launch_agent("/usr/bin/python3", "/a&b<c>", run=self.run, uid=501)
		with open(self.path, "rb") as plist_file:
			self.assertEqual(plistlib.load(plist_file)["WorkingDirectory"], "/a&b<c>")

	def launchctl_verbs(self):
		return [call.args[0][1] for call in self.run.call_args_list if call.args[0][0] == "/bin/launchctl"]

	def answer_print_with(self, results):
		self.run.side_effect = lambda argv, **_: results.pop(0) if argv[1:2] == ["print"] else completed()

	def test_install_replaces_a_loaded_agent(self):
		install_launch_agent("/usr/bin/python3", "/repo", run=self.run, uid=501)
		self.answer_print_with([completed("", returncode=LAUNCHCTL_NOT_LOADED)])
		install_launch_agent("/usr/bin/python3", "/repo", run=self.run, uid=501)
		self.assertEqual(self.launchctl_verbs(), ["bootstrap", "bootout", "print", "bootstrap"])

	def test_install_waits_until_the_old_agent_is_gone(self):
		install_launch_agent("/usr/bin/python3", "/repo", run=self.run, uid=501)
		self.answer_print_with([completed(), completed(), completed("", returncode=LAUNCHCTL_NOT_LOADED)])
		sleep = mock.Mock()
		install_launch_agent("/usr/bin/python3", "/repo", run=self.run, uid=501, sleep=sleep)
		self.assertEqual(self.launchctl_verbs(), ["bootstrap", "bootout", "print", "print", "print", "bootstrap"])
		sleep.assert_has_calls([mock.call(BOOTOUT_POLL_SECONDS)] * 2)
		self.assertEqual(sleep.call_count, 2)

	def test_install_stops_waiting_for_the_old_agent_after_the_limit(self):
		install_launch_agent("/usr/bin/python3", "/repo", run=self.run, uid=501)
		sleep = mock.Mock()
		install_launch_agent("/usr/bin/python3", "/repo", run=self.run, uid=501, sleep=sleep)
		self.assertEqual(sleep.call_count * BOOTOUT_POLL_SECONDS, BOOTOUT_WAIT_SECONDS)
		self.assertEqual(self.launchctl_verbs()[-1], "bootstrap")

	def test_install_reports_launchctl_failure(self):
		self.run.side_effect = [completed(), completed(), completed(), completed(), completed(), subprocess.CompletedProcess([], 5, stdout="", stderr="Bootstrap failed: 5: Input/output error")]
		with self.assertRaises(AgentError) as caught:
			install_launch_agent("/usr/bin/python3", "/repo", run=self.run, uid=501)
		self.assertIn("Input/output error", str(caught.exception))

	def test_uninstall(self):
		install_launch_agent("/usr/bin/python3", "/repo", run=self.run, uid=501)
		self.run.reset_mock()
		self.assertTrue(uninstall_launch_agent(run=self.run, uid=501))
		self.assertFalse(os.path.exists(self.path))
		self.assertFalse(os.path.exists(app_path()))
		self.run.assert_called_once_with(["/bin/launchctl", "bootout", "gui/501/" + LAUNCHD_LABEL], capture_output=True, text=True)

	def test_uninstall_when_absent(self):
		self.assertFalse(uninstall_launch_agent(run=self.run, uid=501))
		self.run.assert_not_called()


class AgentCommandTests(unittest.TestCase):
	def setUp(self):
		self.home = tempfile.TemporaryDirectory()
		self.addCleanup(self.home.cleanup)
		patcher = mock.patch.dict(os.environ, {"HOME": self.home.name})
		patcher.start()
		self.addCleanup(patcher.stop)
		stub_power_change_waiter(self)
		self.share_supervisor_class = stub_share_supervisor(self)
		write_one_vm_config(self.home.name)

	def run_cli(self, *argv):
		stdout = io.StringIO()
		stderr = io.StringIO()
		exit_code = main(["agent"] + list(argv), stdout=stdout, stderr=stderr)
		return exit_code, stdout.getvalue(), stderr.getvalue()

	def test_once_prints_json(self):
		with mock.patch("wn.agent.subprocess.run", return_value=completed(DISCHARGING)), mock.patch("wn.agent.sync_once", return_value="sync result"):
			exit_code, stdout, stderr = self.run_cli("--once")
		self.assertEqual(exit_code, 0)
		self.assertEqual(json.loads(stdout)["percent"], 83)
		self.assertEqual(stderr, "Windows: sync result\n")

	def test_once_reports_a_write_error(self):
		write_one_vm_config(self.home.name, vm={"battery_file": os.path.join(self.home.name, "missing", "wn-battery.bin")})
		with mock.patch("wn.agent.subprocess.run", return_value=completed(DISCHARGING)):
			exit_code, stdout, stderr = self.run_cli("--once")
		self.assertEqual(exit_code, 0)
		self.assertEqual(json.loads(stdout)["percent"], 83)
		self.assertIn("battery sync: cannot write the battery file", stderr)

	def test_once_writes_the_battery_file(self):
		path = os.path.join(self.home.name, "wn-battery.bin")
		write_one_vm_config(self.home.name, vm={"battery_file": path, "qmp_socket": "tcp:127.0.0.1:{}".format(unused_port())})
		with mock.patch("wn.agent.subprocess.run", return_value=completed(DISCHARGING)):
			exit_code, _, stderr = self.run_cli("--once")
		self.assertEqual(exit_code, 0)
		self.assertEqual(stderr, "Windows: battery file {} written\n".format(path))
		with open(path, "rb") as data_file:
			self.assertEqual(decode_block(data_file.read(BLOCK_SIZE))["percent"], 83)

	def test_once_skips_sync_when_turned_off(self):
		write_one_vm_config(self.home.name, vm={"battery_sync": False})
		with mock.patch("wn.agent.subprocess.run", return_value=completed(DISCHARGING)), mock.patch("wn.agent.sync_once") as sync:
			_, _, stderr = self.run_cli("--once")
		sync.assert_not_called()
		self.assertEqual(stderr, "")

	def test_install_uses_this_python_and_repo(self):
		with mock.patch("wn.agent.subprocess.run", return_value=completed()) as run, mock.patch("wn.agent.fix_battery") as fix:
			exit_code, stdout, _ = self.run_cli("--install")
		self.assertEqual(exit_code, 0)
		fix.assert_called_once()
		with open(launch_agent_path(), "rb") as plist_file:
			plist = plistlib.load(plist_file)
		self.assertEqual(plist["WorkingDirectory"], os.path.dirname(os.path.dirname(os.path.abspath(agent.__file__))))
		self.assertEqual(plist["ProgramArguments"][1], sys.executable)
		self.assertEqual(run.call_args.args[0][:2], ["/bin/launchctl", "bootstrap"])
		self.assertIn(launch_agent_path(), stdout)

	def test_uninstall(self):
		with mock.patch("wn.agent.subprocess.run", return_value=completed()):
			exit_code, stdout, _ = self.run_cli("--uninstall")
		self.assertEqual(exit_code, 0)
		self.assertIn("not installed", stdout)

	def test_options_are_exclusive(self):
		with mock.patch("sys.stderr", io.StringIO()), self.assertRaises(SystemExit):
			self.run_cli("--once", "--install")

	def test_no_action_prints_usage_and_exits_2(self):
		with mock.patch("sys.stderr", io.StringIO()) as stderr, self.assertRaises(SystemExit) as caught:
			self.run_cli()
		self.assertEqual(caught.exception.code, 2)
		self.assertIn("usage: wn agent", stderr.getvalue())

	def test_flag_and_action_together_exit_2(self):
		with mock.patch("sys.stderr", io.StringIO()), self.assertRaises(SystemExit) as caught:
			self.run_cli("--once", "status")
		self.assertEqual(caught.exception.code, 2)

	def test_foreground_flag_is_hidden(self):
		with mock.patch("sys.stdout", io.StringIO()) as stdout, self.assertRaises(SystemExit):
			self.run_cli("start", "--help")
		self.assertNotIn("--foreground", stdout.getvalue())

	def test_runs_the_sync_loop_with_the_battery_file(self):
		with mock.patch("wn.agent.run_sync_loop") as loop:
			exit_code, _, _ = self.run_cli("start")
		self.assertEqual(exit_code, 0)
		files = loop.call_args.args[0]()
		self.assertEqual(list(files), ["Windows"])
		self.assertIsInstance(files["Windows"], BatteryFile)
		self.assertEqual(files["Windows"].path, os.path.join(self.home.name, "Library", "Group Containers", "WDNLXAD4W8.com.utmapp.UTM", "wn-battery-Windows.bin"))
		self.assertIs(loop.call_args.args[1], battery_status)
		self.assertEqual(loop.call_args.args[3:], FAKE_WAITER)

	def test_uses_the_configured_battery_file(self):
		write_one_vm_config(self.home.name, vm={"battery_file": "/tmp/wn-battery.bin"})
		with mock.patch("wn.agent.run_sync_loop") as loop:
			self.run_cli("start")
		self.assertEqual(loop.call_args.args[0]()["Windows"].path, "/tmp/wn-battery.bin")

	def test_exits_0_without_battery_sync(self):
		write_one_vm_config(self.home.name, vm={"battery_sync": False})
		with mock.patch("wn.agent.run_sync_loop") as loop:
			exit_code, stdout, stderr = self.run_cli("start")
		self.assertEqual((exit_code, stderr), (0, ""))
		self.assertIn("No VM in the config has battery_sync, camera, clipboard, or shares, and the key map is empty, so the agent has nothing to do\n", stdout)
		loop.assert_not_called()

	def test_ctrl_c_stops_the_agent_with_exit_code_1(self):
		with mock.patch("wn.agent.run_sync_loop", side_effect=KeyboardInterrupt):
			exit_code, _, _ = self.run_cli("start")
		self.assertEqual(exit_code, 1)


class AgentControlTests(unittest.TestCase):
	def setUp(self):
		self.home = tempfile.TemporaryDirectory()
		self.addCleanup(self.home.cleanup)
		patcher = mock.patch.dict(os.environ, {"HOME": self.home.name})
		patcher.start()
		self.addCleanup(patcher.stop)
		stub_power_change_waiter(self)
		self.share_supervisor_class = stub_share_supervisor(self)
		write_one_vm_config(self.home.name)
		self.plist = os.path.join(self.home.name, "Library", "LaunchAgents", LAUNCHD_LABEL + ".plist")

	def run_cli(self, launchctl, *argv):
		stdout = io.StringIO()
		stderr = io.StringIO()
		with mock.patch("wn.agent.subprocess.run", launchctl):
			exit_code = main(["agent"] + list(argv), stdout=stdout, stderr=stderr)
		return exit_code, stdout.getvalue(), stderr.getvalue()

	def install(self):
		os.makedirs(os.path.dirname(self.plist), exist_ok=True)
		with open(self.plist, "w") as plist_file:
			plist_file.write("<plist/>")

	def write_pid_file(self, pid):
		os.makedirs(os.path.dirname(pid_file_path()), exist_ok=True)
		with open(pid_file_path(), "w") as pid_file:
			pid_file.write("{}\n".format(pid))

	def spawn_sleeper(self):
		process = subprocess.Popen(["/bin/sleep", "30"])
		self.addCleanup(process.wait)
		self.addCleanup(process.kill)
		return process

	def test_pid_file_path(self):
		self.assertEqual(pid_file_path(), os.path.join(self.home.name, "Library", "Application Support", "wn", "agent.pid"))

	def test_start_kickstarts_a_loaded_job(self):
		self.install()
		launchctl = FakeLaunchctl(completed(LAUNCHCTL_PRINT_STOPPED))
		with mock.patch("wn.agent.run_sync_loop") as loop:
			exit_code, stdout, _ = self.run_cli(launchctl, "start")
		self.assertEqual(exit_code, 0)
		self.assertEqual(launchctl.calls, [["print", TARGET], ["kickstart", TARGET]])
		self.assertIn("launchctl kickstart", stdout)
		loop.assert_not_called()

	def test_start_bootstraps_an_unloaded_job(self):
		self.install()
		launchctl = FakeLaunchctl()
		with mock.patch("wn.agent.run_sync_loop") as loop:
			exit_code, stdout, _ = self.run_cli(launchctl, "start")
		self.assertEqual(exit_code, 0)
		self.assertEqual(launchctl.calls, [["print", TARGET], ["bootstrap", "gui/{}".format(UID), self.plist]])
		self.assertIn("launchctl bootstrap", stdout)
		loop.assert_not_called()

	def test_start_leaves_a_running_job_alone(self):
		self.install()
		launchctl = FakeLaunchctl(completed(LAUNCHCTL_PRINT_RUNNING))
		exit_code, stdout, _ = self.run_cli(launchctl, "start")
		self.assertEqual(exit_code, 0)
		self.assertEqual(launchctl.calls, [["print", TARGET]])
		self.assertIn("already running with PID 4242", stdout)

	def test_start_reports_a_launchctl_failure(self):
		self.install()
		launchctl = FakeLaunchctl(completed(LAUNCHCTL_PRINT_STOPPED), {"kickstart": subprocess.CompletedProcess([], 5, stdout="", stderr="Could not kickstart")})
		exit_code, _, stderr = self.run_cli(launchctl, "start")
		self.assertEqual(exit_code, 1)
		self.assertIn("launchctl kickstart failed with exit code 5: Could not kickstart", stderr)

	def test_start_runs_in_the_foreground_when_not_installed(self):
		launchctl = FakeLaunchctl()
		seen = []
		def loop_body(*_, **__):
			with open(pid_file_path()) as pid_file:
				seen.append(pid_file.read())
		with mock.patch("wn.agent.run_sync_loop", side_effect=loop_body) as loop:
			exit_code, stdout, _ = self.run_cli(launchctl, "start")
		self.assertEqual(exit_code, 0)
		loop.assert_called_once()
		self.assertEqual(launchctl.calls, [])
		self.assertEqual(seen, ["{}\n".format(os.getpid())])
		self.assertFalse(os.path.exists(pid_file_path()))
		self.assertIn("foreground", stdout)

	def test_foreground_flag_skips_launchd(self):
		self.install()
		launchctl = FakeLaunchctl(completed(LAUNCHCTL_PRINT_STOPPED))
		with mock.patch("wn.agent.run_sync_loop") as loop:
			exit_code, _, _ = self.run_cli(launchctl, "start", "--foreground")
		self.assertEqual(exit_code, 0)
		loop.assert_called_once()
		self.assertEqual(launchctl.calls, [])

	def test_sigterm_stops_the_foreground_agent_with_exit_code_1_and_removes_the_pid_file(self):
		def loop(*_, **__):
			os.kill(os.getpid(), signal.SIGTERM)
			time.sleep(1)
		previous = signal.getsignal(signal.SIGTERM)
		with mock.patch("wn.agent.run_sync_loop", side_effect=loop):
			exit_code, _, _ = self.run_cli(FakeLaunchctl(), "start")
		self.assertEqual(exit_code, 1)
		self.assertFalse(os.path.exists(pid_file_path()))
		self.assertIs(signal.getsignal(signal.SIGTERM), previous)

	def test_start_refuses_a_second_foreground_agent(self):
		self.write_pid_file(os.getpid())
		with mock.patch("wn.agent.run_sync_loop") as loop:
			exit_code, _, stderr = self.run_cli(FakeLaunchctl(), "start")
		self.assertEqual(exit_code, 1)
		self.assertIn("already running with PID {}".format(os.getpid()), stderr)
		loop.assert_not_called()

	def test_start_ignores_a_stale_pid_file(self):
		process = self.spawn_sleeper()
		process.kill()
		process.wait()
		self.write_pid_file(process.pid)
		with mock.patch("wn.agent.run_sync_loop") as loop:
			exit_code, _, _ = self.run_cli(FakeLaunchctl(), "start")
		self.assertEqual(exit_code, 0)
		loop.assert_called_once()

	def test_stop_boots_out_a_loaded_job(self):
		self.install()
		launchctl = FakeLaunchctl(completed(LAUNCHCTL_PRINT_RUNNING))
		exit_code, stdout, _ = self.run_cli(launchctl, "stop")
		self.assertEqual(exit_code, 0)
		self.assertEqual(launchctl.calls, [["print", TARGET], ["bootout", TARGET]])
		self.assertIn("launchctl bootout", stdout)
		self.assertTrue(os.path.exists(self.plist))

	def test_stop_sends_sigterm_to_the_foreground_agent(self):
		process = self.spawn_sleeper()
		self.write_pid_file(process.pid)
		exit_code, stdout, _ = self.run_cli(FakeLaunchctl(), "stop")
		self.assertEqual(exit_code, 0)
		self.assertEqual(process.wait(timeout=5), -signal.SIGTERM)
		self.assertIn("SIGTERM", stdout)
		self.assertIn(str(process.pid), stdout)

	def test_stop_when_installed_but_not_loaded_checks_the_pid_file(self):
		self.install()
		process = self.spawn_sleeper()
		self.write_pid_file(process.pid)
		launchctl = FakeLaunchctl()
		self.run_cli(launchctl, "stop")
		self.assertEqual(launchctl.calls, [["print", TARGET]])
		self.assertEqual(process.wait(timeout=5), -signal.SIGTERM)

	def test_stop_when_nothing_runs(self):
		launchctl = FakeLaunchctl()
		exit_code, stdout, _ = self.run_cli(launchctl, "stop")
		self.assertEqual(exit_code, 0)
		self.assertEqual(stdout, "not running\n")
		self.assertEqual(launchctl.calls, [])

	def test_status_of_a_running_launchd_job(self):
		self.install()
		battery_path = os.path.join(self.home.name, "wn-battery.bin")
		BatteryFile(battery_path, clock=lambda: 1794398400).write(agent.battery_reading(parse_pmset(DISCHARGING, UPDATED)))
		with running_qmp_server() as qmp:
			write_one_vm_config(self.home.name, vm={"battery_file": battery_path, "qmp_socket": qmp.address})
			launchctl = FakeLaunchctl(completed(LAUNCHCTL_PRINT_RUNNING))
			exit_code, stdout, _ = self.run_cli(launchctl, "status")
		self.assertEqual(exit_code, 0)
		self.assertEqual(launchctl.calls, [["print", TARGET]])
		self.assertIn("Installed: yes ({})".format(self.plist), stdout)
		self.assertIn("Running: yes, PID 4242", stdout)
		self.assertIn("QMP: {} (reachable, VM running)".format(qmp.address), stdout)
		self.assertIn("Battery file: {} (updated 2026-11-11T12:00:00Z)".format(battery_path), stdout)

	def test_status_when_nothing_runs(self):
		address = "tcp:127.0.0.1:{}".format(unused_port())
		battery_path = os.path.join(self.home.name, "missing.bin")
		write_one_vm_config(self.home.name, vm={"battery_file": battery_path, "qmp_socket": address})
		exit_code, stdout, _ = self.run_cli(FakeLaunchctl(), "status")
		self.assertEqual(exit_code, 1)
		self.assertIn("Installed: no", stdout)
		self.assertIn("Running: no", stdout)
		self.assertIn("QMP: {} (not reachable)".format(address), stdout)
		self.assertIn("Battery file: {} (missing)".format(battery_path), stdout)

	def test_status_reads_the_pid_file(self):
		self.write_pid_file(os.getpid())
		write_one_vm_config(self.home.name, vm={"qmp_socket": "tcp:127.0.0.1:{}".format(unused_port())})
		exit_code, stdout, _ = self.run_cli(FakeLaunchctl(), "status")
		self.assertEqual(exit_code, 0)
		self.assertIn("Running: yes, PID {}".format(os.getpid()), stdout)

	def write_battery_state(self, pid, **vms):
		path = battery_access.state_path()
		os.makedirs(os.path.dirname(path), exist_ok=True)
		with open(path, "w") as state_file:
			json.dump({"pid": pid, "updated_unix": time.time() + 60, "vms": vms}, state_file)

	def test_status_says_when_macos_blocks_the_battery(self):
		self.write_pid_file(os.getpid())
		self.write_battery_state(os.getpid(), Windows={"state": "blocked", "detail": "denied"})
		write_one_vm_config(self.home.name, vm={"qmp_socket": "tcp:127.0.0.1:{}".format(unused_port())})
		_, stdout, _ = self.run_cli(FakeLaunchctl(), "status")
		self.assertIn("  Battery: blocked by macOS. Run wn agent fix\n", stdout)

	def test_status_ignores_the_battery_state_of_an_older_agent(self):
		self.write_pid_file(os.getpid())
		self.write_battery_state(1, Windows={"state": "blocked", "detail": "denied"})
		write_one_vm_config(self.home.name, vm={"qmp_socket": "tcp:127.0.0.1:{}".format(unused_port())})
		_, stdout, _ = self.run_cli(FakeLaunchctl(), "status")
		self.assertNotIn("blocked by macOS", stdout)

	def test_fix_when_the_battery_works(self):
		self.write_pid_file(os.getpid())
		self.write_battery_state(os.getpid(), Windows={"state": "written", "percent": 51})
		exit_code, stdout, _ = self.run_cli(FakeLaunchctl(), "fix")
		self.assertEqual((exit_code, stdout), (0, "Checking the battery...\nThe battery works. Windows shows 51%.\n"))

	def test_only_the_launchd_job_counts_as_started_by_launchd(self):
		for name, expected in (("com.wn.agent", True), ("0", False)):
			with mock.patch.dict(os.environ, {"XPC_SERVICE_NAME": name}):
				self.assertEqual(agent._started_by_launchd(), expected)

	def test_fix_without_an_agent(self):
		exit_code, _, stderr = self.run_cli(FakeLaunchctl(), "fix")
		self.assertEqual(exit_code, 1)
		self.assertIn("the wn agent is not installed. Run wn agent --install", stderr)

	def test_status_of_an_empty_battery_file(self):
		battery_path = os.path.join(self.home.name, "empty.bin")
		open(battery_path, "wb").close()
		write_one_vm_config(self.home.name, vm={"battery_file": battery_path, "qmp_socket": "tcp:127.0.0.1:{}".format(unused_port())})
		_, stdout, _ = self.run_cli(FakeLaunchctl(), "status")
		self.assertIn("Battery file: {} (no battery block yet)".format(battery_path), stdout)


class PowerChangeWaiterTests(unittest.TestCase):
	def setUp(self):
		self.read_fd, self.write_fd = os.pipe()
		self.addCleanup(os.close, self.read_fd)
		self.addCleanup(os.close, self.write_fd)
		self.log = io.StringIO()

	def readable(self):
		return bool(select.select([self.read_fd], [], [], 0)[0])

	def test_returns_early_and_drains_the_tokens(self):
		wait, poll_seconds = power_change_waiter(self.log, register=lambda: self.read_fd)
		os.write(self.write_fd, b"\x00\x00\x00\x01" * 2)
		start = time.monotonic()
		self.assertFalse(wait(60))
		self.assertLess(time.monotonic() - start, 5)
		self.assertFalse(self.readable())
		self.assertEqual(poll_seconds, 30)
		self.assertEqual(self.log.getvalue(), "")

	def test_times_out_without_a_notification(self):
		wait, _ = power_change_waiter(self.log, register=lambda: self.read_fd)
		self.assertFalse(wait(0.01))

	def test_falls_back_to_polling_when_registration_fails(self):
		def register():
			raise AgentError("notify_register_file_descriptor returned status 1")
		wait, poll_seconds = power_change_waiter(self.log, register=register)
		self.assertIs(wait, time.sleep)
		self.assertEqual(poll_seconds, 5)
		self.assertEqual(self.log.getvalue(), "battery sync: no power source notifications (notify_register_file_descriptor returned status 1), polling every 5 s\n")


class AgentLoopTests(unittest.TestCase):
	def setUp(self):
		self.home = tempfile.TemporaryDirectory()
		self.addCleanup(self.home.cleanup)
		patcher = mock.patch.dict(os.environ, {"HOME": self.home.name})
		patcher.start()
		self.addCleanup(patcher.stop)
		stub_share_supervisor(self)

	def run_agent(self, config, wait):
		output = io.StringIO()
		arguments = argparse.Namespace(once=False, install=False, uninstall=False, agent_command="start", foreground=True)
		with mock.patch("wn.agent.subprocess.run", return_value=completed(DISCHARGING)):
			run_agent_command(arguments, config, output, wait=wait)
		return output.getvalue()

	def test_loop_writes_the_block(self):
		path = os.path.join(self.home.name, "wn-battery.bin")
		prepare_battery_file(path)
		self.run_agent(Config(vms={"Windows": VMSettings(battery_file=path)}), lambda seconds: True)
		with open(path, "rb") as data_file:
			self.assertEqual(decode_block(data_file.read(BLOCK_SIZE))["percent"], 83)

	def test_loop_keeps_going_when_the_write_fails(self):
		waits = []
		def wait(seconds):
			waits.append(seconds)
			return len(waits) > 1
		output = self.run_agent(Config(vms={"Windows": VMSettings(battery_file=os.path.join(self.home.name, "missing", "wn-battery.bin"))}), wait)
		self.assertIn("battery sync: cannot write the battery file", output)
		self.assertEqual(len(waits), 2)


class FakeCameraProcess:
	stdout = None

	def __init__(self, pid=4343, returncode=1):
		self.pid = pid
		self.returncode = returncode

	def wait(self, timeout=None):
		return self.returncode

	def poll(self):
		return self.returncode

	def terminate(self):
		pass

	def kill(self):
		pass


class BlockingCameraProcess:
	pid = 4343
	stdout = None

	def __init__(self):
		self.terminated = threading.Event()

	def wait(self, timeout=None):
		self.terminated.wait()
		return -signal.SIGTERM

	def terminate(self):
		self.terminated.set()

	def kill(self):
		self.terminated.set()


def camera_supervisor(vm_name, command, log, *arguments):
	return HelperSupervisor(vm_name, command, log, camera_pid_file_path(vm_name), "wn-camera", "camera: ", *arguments)


class CameraSupervisorTests(unittest.TestCase):
	def setUp(self):
		self.home = tempfile.TemporaryDirectory()
		self.addCleanup(self.home.cleanup)
		patcher = mock.patch.dict(os.environ, {"HOME": self.home.name})
		patcher.start()
		self.addCleanup(patcher.stop)
		self.log = io.StringIO()

	def test_restarts_wn_camera_5_s_after_it_exits(self):
		spawned = []
		waits = []

		def popen(command, **_):
			spawned.append(command)
			return FakeCameraProcess()

		supervisor = camera_supervisor("Windows", ["/app/wn-camera", "--socket", "/s.sock"], self.log, popen)

		def wait(seconds):
			waits.append(seconds)
			if len(waits) == 2:
				supervisor.stopping.set()

		supervisor.wait = wait
		supervisor.run()
		self.assertEqual(spawned, [["/app/wn-camera", "--socket", "/s.sock"]] * 2)
		self.assertEqual(waits, [5, 5])
		self.assertIn("camera: wn-camera exited with code 1. Starting it again in 5 s", self.log.getvalue())
		self.assertFalse(os.path.exists(camera_pid_file_path("Windows")))

	def test_reports_a_missing_binary_and_tries_again(self):
		supervisor = camera_supervisor("Windows", ["/missing/wn-camera"], self.log, mock.Mock(side_effect=FileNotFoundError(2, "No such file or directory")))
		supervisor.wait = lambda seconds: supervisor.stopping.set()
		supervisor.run()
		self.assertIn("camera: cannot start /missing/wn-camera", self.log.getvalue())

	def test_reports_a_missing_binary_once(self):
		supervisor = camera_supervisor("Windows", ["/missing/wn-camera"], self.log, mock.Mock(side_effect=FileNotFoundError(2, "No such file or directory")))
		waits = []

		def wait(seconds):
			waits.append(seconds)
			if len(waits) == 3:
				supervisor.stopping.set()

		supervisor.wait = wait
		supervisor.run()
		self.assertEqual(self.log.getvalue().count("cannot start"), 1)

	def test_reports_a_missing_binary_again_after_it_ran(self):
		results = [FileNotFoundError(2, "No such file or directory"), FakeCameraProcess(), FileNotFoundError(2, "No such file or directory")]
		supervisor = camera_supervisor("Windows", ["/missing/wn-camera"], self.log, mock.Mock(side_effect=results))
		waits = []

		def wait(seconds):
			waits.append(seconds)
			if len(waits) == 3:
				supervisor.stopping.set()

		supervisor.wait = wait
		supervisor.run()
		self.assertEqual(self.log.getvalue().count("cannot start"), 2)

	def test_stop_sends_sigterm_and_waits(self):
		supervisor = camera_supervisor("Windows", ["/bin/sleep", "30"], self.log)
		supervisor.start()
		deadline = time.monotonic() + 5
		while agent.camera_pid("Windows") is None and time.monotonic() < deadline:
			time.sleep(0.01)
		pid = agent.camera_pid("Windows")
		self.assertIsNotNone(pid)
		supervisor.stop()
		self.assertEqual(supervisor.process.returncode, -signal.SIGTERM)
		self.assertFalse(supervisor.thread.is_alive())
		self.assertFalse(os.path.exists(camera_pid_file_path("Windows")))
		self.assertNotIn("exited", self.log.getvalue())

	def test_pid_file_is_named_after_the_vm(self):
		self.assertEqual(os.path.basename(camera_pid_file_path("Windows")), "camera-Windows.pid")

	def test_wn_camera_output_lands_in_the_log_with_the_vm_name(self):
		supervisor = camera_supervisor("Work", [sys.executable, "-c", "import sys; sys.stderr.write('wn-camera: access: allowed\\n')"], self.log)
		supervisor.wait = lambda seconds: supervisor.stopping.set()
		supervisor.run()
		deadline = time.monotonic() + 5
		while "Work: wn-camera: access: allowed\n" not in self.log.getvalue() and time.monotonic() < deadline:
			time.sleep(0.01)
		self.assertIn("Work: wn-camera: access: allowed\n", self.log.getvalue())
		self.assertIn("Work: camera: wn-camera exited with code 0", self.log.getvalue())

	def test_stop_kills_wn_camera_when_sigterm_is_ignored(self):
		ready = os.path.join(self.home.name, "ready")
		script = "import signal, time\nsignal.signal(signal.SIGTERM, signal.SIG_IGN)\nopen({!r}, 'w').close()\ntime.sleep(30)\n".format(ready)
		supervisor = camera_supervisor("Windows", [sys.executable, "-c", script], self.log)
		supervisor.start()
		deadline = time.monotonic() + 10
		while not os.path.exists(ready) and time.monotonic() < deadline:
			time.sleep(0.01)
		with mock.patch("wn.agent.CAMERA_STOP_SECONDS", 0.2):
			supervisor.stop()
		self.assertEqual(supervisor.process.returncode, -signal.SIGKILL)

	def test_stop_does_not_fail_when_wn_camera_exits_before_the_signal(self):
		supervisor = camera_supervisor("Windows", ["/app/wn-camera"], self.log)
		supervisor.process = FakeCameraProcess(returncode=None)
		with mock.patch("wn.agent.os.kill", side_effect=ProcessLookupError(3, "No such process")):
			supervisor.stop()
		self.assertTrue(supervisor.stopping.is_set())

	def test_wn_keymap_lines_use_its_label_and_name(self):
		supervisor = HelperSupervisor("keymap", [sys.executable, "-c", "print('wn-keymap: map on')"], self.log, keymap_pid_file_path(), "wn-keymap")
		supervisor.wait = lambda seconds: supervisor.stopping.set()
		supervisor.run()
		deadline = time.monotonic() + 5
		while "keymap: wn-keymap: map on\n" not in self.log.getvalue() and time.monotonic() < deadline:
			time.sleep(0.01)
		self.assertIn("keymap: wn-keymap: map on\n", self.log.getvalue())
		self.assertIn("keymap: wn-keymap exited with code 0. Starting it again in 5 s\n", self.log.getvalue())
		self.assertFalse(os.path.exists(keymap_pid_file_path()))


class AgentCameraTests(unittest.TestCase):
	def setUp(self):
		self.home = tempfile.TemporaryDirectory()
		self.addCleanup(self.home.cleanup)
		patcher = mock.patch.dict(os.environ, {"HOME": self.home.name})
		patcher.start()
		self.addCleanup(patcher.stop)
		stub_power_change_waiter(self)
		self.share_supervisor_class = stub_share_supervisor(self)
		write_one_vm_config(self.home.name)

	def run_cli(self, *argv):
		stdout = io.StringIO()
		stderr = io.StringIO()
		exit_code = main(["agent"] + list(argv), stdout=stdout, stderr=stderr)
		return exit_code, stdout.getvalue(), stderr.getvalue()

	def test_starts_wn_camera_with_the_vm_camera_socket(self):
		write_one_vm_config(self.home.name, "Win11", vm={"camera": True})
		with mock.patch("wn.agent.HelperSupervisor") as supervisor_class, mock.patch("wn.agent.run_sync_loop"):
			exit_code, _, _ = self.run_cli("start", "--foreground")
		self.assertEqual(exit_code, 0)
		socket_path = os.path.join(self.home.name, "Library", "Group Containers", "WDNLXAD4W8.com.utmapp.UTM", "wn-Win11-camera.sock")
		self.assertEqual(supervisor_class.call_args.args[:2], ("Win11", [camera_executable_path(), "--socket", socket_path]))
		supervisor_class.return_value.start.assert_called_once_with()
		supervisor_class.return_value.stop.assert_called_once_with()

	def test_no_wn_camera_when_the_camera_is_off(self):
		with mock.patch("wn.agent.HelperSupervisor") as supervisor_class, mock.patch("wn.agent.run_sync_loop"):
			self.run_cli("start", "--foreground")
		supervisor_class.assert_not_called()

	def test_camera_only_agent_runs_the_loop_with_no_battery_files(self):
		write_one_vm_config(self.home.name, vm={"camera": True, "battery_sync": False})
		with mock.patch("wn.agent.HelperSupervisor") as supervisor_class, mock.patch("wn.agent.run_sync_loop") as loop:
			exit_code, _, _ = self.run_cli("start", "--foreground")
		self.assertEqual(exit_code, 0)
		self.assertEqual(loop.call_args.args[0](), {})
		supervisor_class.return_value.stop.assert_called_once_with()

	def test_exits_0_when_battery_and_camera_are_off(self):
		write_one_vm_config(self.home.name, vm={"camera": False, "battery_sync": False})
		exit_code, stdout, _ = self.run_cli("start", "--foreground")
		self.assertEqual(exit_code, 0)
		self.assertIn("so the agent has nothing to do", stdout)

	def write_log(self, text):
		path = os.path.join(self.home.name, "Library", "Logs", "wn-agent.log")
		os.makedirs(os.path.dirname(path), exist_ok=True)
		with open(path, "w") as log_file:
			log_file.write(text)

	def status(self):
		write_one_vm_config(self.home.name, vm={"camera": True, "qmp_socket": "tcp:127.0.0.1:{}".format(unused_port())})
		with mock.patch("wn.agent.subprocess.run", FakeLaunchctl()):
			return self.run_cli("status")[1]

	def test_status_shows_the_running_camera_helper(self):
		os.makedirs(os.path.dirname(camera_pid_file_path("Windows")), exist_ok=True)
		with open(camera_pid_file_path("Windows"), "w") as pid_file:
			pid_file.write("{}\n".format(os.getpid()))
		self.write_log("Windows: wn-camera: access: allowed\n")
		stdout = self.status()
		self.assertIn("Camera: running, PID {}".format(os.getpid()), stdout)
		self.assertNotIn("Camera access", stdout)

	def test_status_shows_the_last_access_problem(self):
		self.write_log("Windows: wn-camera: access: not decided yet. Click Allow\nWindows: wn-camera: access: denied. Allow wn-agent in System Settings > Privacy & Security > Camera\nWork: wn-camera: access: allowed\n")
		stdout = self.status()
		self.assertIn("Camera: stopped", stdout)
		self.assertIn("Camera access: denied. Allow wn-agent in System Settings > Privacy & Security > Camera", stdout)

	def test_status_when_the_camera_is_off_in_the_config(self):
		write_one_vm_config(self.home.name, vm={"qmp_socket": "tcp:127.0.0.1:{}".format(unused_port())})
		with mock.patch("wn.agent.subprocess.run", FakeLaunchctl()):
			stdout = self.run_cli("status")[1]
		self.assertIn("Camera: off in the config", stdout)

	def test_status_says_why_the_agent_has_nothing_to_do(self):
		write_one_vm_config(self.home.name, vm={"battery_sync": False, "qmp_socket": "tcp:127.0.0.1:{}".format(unused_port())})
		with mock.patch("wn.agent.subprocess.run", FakeLaunchctl()):
			stdout = self.run_cli("status")[1]
		self.assertIn("Running: no\nNo VM in the config has battery_sync, camera, clipboard, or shares, and the key map is empty, so the agent has nothing to do\n", stdout)


class AgentShareTests(unittest.TestCase):
	def setUp(self):
		self.home = tempfile.TemporaryDirectory()
		self.addCleanup(self.home.cleanup)
		patcher = mock.patch.dict(os.environ, {"HOME": self.home.name})
		patcher.start()
		self.addCleanup(patcher.stop)
		stub_power_change_waiter(self)
		self.share_supervisor_class = stub_share_supervisor(self)
		write_one_vm_config(self.home.name)

	def run_cli(self, *argv):
		stdout = io.StringIO()
		stderr = io.StringIO()
		exit_code = main(["agent"] + list(argv), stdout=stdout, stderr=stderr)
		return exit_code, stdout.getvalue(), stderr.getvalue()

	def test_shares_only_agent_runs(self):
		write_one_vm_config(self.home.name, vm={"camera": False, "battery_sync": False}, shares=[share_item()])
		with mock.patch("wn.agent.run_sync_loop") as loop:
			exit_code, _, _ = self.run_cli("start", "--foreground")
		self.assertEqual(exit_code, 0)
		self.assertEqual(loop.call_args.args[0](), {})
		self.share_supervisor_class.return_value.start.assert_called_once_with()
		self.share_supervisor_class.return_value.stop.assert_called_once_with()

	def test_exits_0_when_shares_belong_to_another_vm(self):
		write_one_vm_config(self.home.name, vm={"camera": False, "battery_sync": False}, shares=[share_item(vm="Other")])
		exit_code, stdout, _ = self.run_cli("start", "--foreground")
		self.assertEqual(exit_code, 0)
		self.assertIn("so the agent has nothing to do", stdout)
		self.share_supervisor_class.assert_not_called()

	def test_share_supervisor_runs_with_no_shares(self):
		with mock.patch("wn.agent.run_sync_loop"):
			exit_code, stdout, _ = self.run_cli("start", "--foreground")
		self.assertEqual(exit_code, 0)
		self.assertEqual(self.share_supervisor_class.call_args.args, (mock.ANY,))
		self.assertEqual(self.share_supervisor_class.call_args.kwargs, {"popen": subprocess.Popen, "load": mock.ANY})
		self.share_supervisor_class.return_value.start.assert_called_once_with()

	def test_invalid_share_does_not_stop_battery_sync_or_the_camera(self):
		write_one_vm_config(self.home.name, vm={"camera": True}, shares=[share_item(), share_item(name="Bad", port=1)])
		with mock.patch("wn.agent.run_sync_loop") as loop, mock.patch("wn.agent.HelperSupervisor") as camera:
			exit_code, _, stderr = self.run_cli("start", "--foreground")
		self.assertEqual(exit_code, 0, stderr)
		loop.assert_called_once()
		camera.return_value.start.assert_called_once_with()
		self.share_supervisor_class.return_value.start.assert_called_once_with()

	def test_share_supervisor_loads_only_the_valid_shares_and_logs_the_rest(self):
		write_one_vm_config(self.home.name, shares=[share_item(), share_item(name="Bad", port=1)])
		with mock.patch("wn.agent.run_sync_loop"):
			self.run_cli("start", "--foreground")
		log = self.share_supervisor_class.call_args.args[0]
		config = self.share_supervisor_class.call_args.kwargs["load"](config_path())
		self.assertEqual([share.name for share in config.shares], ["Projects"])
		self.assertIn("config: ignoring an invalid entry until it is fixed: {}: shares[1]: port must be a whole number from 47321 to 47420\n".format(config_path()), log.getvalue())

	def test_invalid_vm_does_not_stop_the_other_vms(self):
		write_config(self.home.name, {"default_vm": "Work", "vms": {"Windows": {"camera": True}, "Work": {"camara": True}}})
		with mock.patch("wn.agent.run_sync_loop") as loop, mock.patch("wn.agent.HelperSupervisor") as camera:
			exit_code, _, stderr = self.run_cli("start", "--foreground")
		self.assertEqual(exit_code, 0, stderr)
		self.assertEqual(camera.call_args.args[0], "Windows")
		self.assertEqual(list(loop.call_args.args[0]()), ["Windows"])
		log = self.share_supervisor_class.call_args.args[0]
		config = self.share_supervisor_class.call_args.kwargs["load"](config_path())
		self.assertEqual(list(config.vms), ["Windows"])
		self.assertIn("config: ignoring an invalid entry until it is fixed: {}: vms.Work: unknown setting 'camara'".format(config_path()), log.getvalue())

	def test_invalid_share_still_fails_other_commands(self):
		write_one_vm_config(self.home.name, shares=[share_item(port=1)])
		exit_code, _, stderr = self.run_cli("status")
		self.assertEqual(exit_code, 1)
		self.assertIn("wn: error: {}: shares[0]: port must be".format(config_path()), stderr)

	def test_sigterm_stops_the_share_servers_before_the_camera(self):
		write_one_vm_config(self.home.name, vm={"camera": True})
		calls = mock.Mock()
		self.share_supervisor_class.return_value.stop.side_effect = lambda: calls.share_stop()
		def loop(*_, **__):
			os.kill(os.getpid(), signal.SIGTERM)
			time.sleep(1)
		with mock.patch("wn.agent.HelperSupervisor") as camera_class, mock.patch("wn.agent.run_sync_loop", side_effect=loop):
			camera_class.return_value.stop.side_effect = lambda: calls.camera_stop()
			exit_code, _, _ = self.run_cli("start", "--foreground")
		self.assertEqual(exit_code, 1)
		self.assertEqual(calls.mock_calls, [mock.call.share_stop(), mock.call.camera_stop()])

	def status(self, shares, running=False):
		write_one_vm_config(self.home.name, vm={"qmp_socket": "tcp:127.0.0.1:{}".format(unused_port())}, shares=shares)
		if running:
			os.makedirs(os.path.dirname(pid_file_path()), exist_ok=True)
			with open(pid_file_path(), "w") as pid_file:
				pid_file.write("{}\n".format(os.getpid()))
		with mock.patch("wn.agent.subprocess.run", FakeLaunchctl()):
			return self.run_cli("status")[1]

	def write_share_state(self, entry):
		directory = os.path.join(self.home.name, "Library", "Application Support", "wn", "shares")
		os.makedirs(directory, exist_ok=True)
		with open(os.path.join(directory, "state.json"), "w") as state_file:
			json.dump({"updated": UPDATED, "shares": {"Projects": entry}}, state_file)

	def test_status_with_no_shares(self):
		self.assertIn("Shares: none in the config\n", self.status([]))

	def test_status_shows_a_serving_share(self):
		self.write_share_state({"state": "serving", "detail": "192.168.64.1:47321", "pid": 4242})
		stdout = self.status([share_item()], running=True)
		self.assertIn("Shares: 1 (1 Mac to Windows)\n", stdout)
		self.assertIn("Share Projects: serving /Users/c/Projects on 192.168.64.1:47321, PID 4242\n", stdout)

	def test_status_shows_a_waiting_share(self):
		self.write_share_state({"state": "waiting", "detail": "the VM network is not up", "pid": None})
		self.assertIn("Share Projects: waiting, the VM network is not up\n", self.status([share_item()], running=True))

	def test_status_of_a_share_with_no_state(self):
		self.assertIn("Share Projects: no state yet\n", self.status([share_item()], running=True))

	def test_status_when_the_agent_is_not_running(self):
		self.write_share_state({"state": "serving", "detail": "192.168.64.1:47321", "pid": 4242})
		self.assertIn("Share Projects: not served, the agent is not running\n", self.status([share_item()]))

	def test_status_leaves_out_shares_of_another_vm(self):
		self.assertIn("Shares: none in the config\n", self.status([share_item(vm="Other")]))

	def uninstall(self, shares, installed=True, vms=None, keymap=None):
		extra = {"keymap": keymap} if keymap else {}
		if vms is None:
			write_one_vm_config(self.home.name, shares=shares, **extra)
		else:
			write_config(self.home.name, dict(extra, shares=shares, default_vm=next(iter(vms)), vms=vms))
		os.makedirs(os.path.dirname(launch_agent_path()))
		if installed:
			open(launch_agent_path(), "w").close()
		with mock.patch("wn.agent.uninstall_launch_agent", return_value=installed) as uninstall:
			exit_code, stdout, _ = self.run_cli("--uninstall")
		self.assertEqual(exit_code, 0)
		uninstall.assert_called_once_with()
		return stdout

	def test_uninstall_warns_about_one_share(self):
		stdout = self.uninstall([share_item()])
		self.assertTrue(stdout.startswith("1 share is still in the config. It stops working until you install the agent again. To remove it for good, run wn unshare NAME before you uninstall.\n"))

	def test_uninstall_warns_about_shares(self):
		stdout = self.uninstall([share_item(), share_item(name="Music", port=47322)])
		self.assertTrue(stdout.startswith("2 shares are still in the config. They stop working until you install the agent again. To remove them for good, run wn unshare NAME for each before you uninstall.\n"))

	def test_uninstall_without_shares_does_not_warn(self):
		self.assertNotIn("still in the config", self.uninstall([]))

	def test_uninstall_does_not_count_shares_of_a_vm_not_in_the_config(self):
		stdout = self.uninstall([share_item(), share_item(name="Music", vm="Other", port=47322)])
		self.assertTrue(stdout.startswith("1 share is still in the config."))

	def test_uninstall_counts_the_shares_of_every_vm(self):
		stdout = self.uninstall([share_item(), share_item(name="Music", vm="Work", port=47322)], vms={"Windows": {}, "Work": {}})
		self.assertTrue(stdout.startswith("2 shares are still in the config."))

	def test_uninstall_with_only_shares_of_another_vm_does_not_warn(self):
		self.assertNotIn("still in the config", self.uninstall([share_item(vm="Other")]))

	def test_uninstall_when_not_installed_does_not_warn(self):
		self.assertEqual(self.uninstall([share_item()], installed=False), "The launch agent is not installed\n")

	def test_uninstall_warns_about_the_key_map(self):
		stdout = self.uninstall([], keymap={"caps_lock": "kp_0"})
		self.assertTrue(stdout.startswith("The key map is still in the config. It stops working in the UTM window until you install the agent again. To remove it for good, run wn keymap unset FROM for each mapping before you uninstall.\n"))

	def test_uninstall_warns_about_shares_and_the_key_map(self):
		stdout = self.uninstall([share_item()], keymap={"caps_lock": "kp_0"})
		self.assertTrue(stdout.startswith("1 share is still in the config."))
		self.assertIn("The key map is still in the config.", stdout)

	def test_uninstall_without_a_key_map_does_not_warn_about_it(self):
		self.assertNotIn("key map", self.uninstall([]))

	def test_uninstall_when_not_installed_does_not_warn_about_the_key_map(self):
		self.assertEqual(self.uninstall([], installed=False, keymap={"caps_lock": "kp_0"}), "The launch agent is not installed\n")


class AgentTwoVMTests(unittest.TestCase):
	def setUp(self):
		self.home = tempfile.TemporaryDirectory()
		self.addCleanup(self.home.cleanup)
		patcher = mock.patch.dict(os.environ, {"HOME": self.home.name})
		patcher.start()
		self.addCleanup(patcher.stop)
		stub_power_change_waiter(self)
		self.share_supervisor_class = stub_share_supervisor(self)

	def run_cli(self, *argv):
		stdout = io.StringIO()
		stderr = io.StringIO()
		exit_code = main(["agent"] + list(argv), stdout=stdout, stderr=stderr)
		return exit_code, stdout.getvalue(), stderr.getvalue()

	def write_vms(self, vms):
		write_config(self.home.name, {"default_vm": next(iter(vms)), "vms": vms})
		path = config_path()
		stat = os.stat(path)
		self.mtime = getattr(self, "mtime", stat.st_mtime_ns) + 10 ** 9
		os.utime(path, ns=(self.mtime, self.mtime))

	def test_serves_the_battery_file_of_each_vm_with_battery_sync(self):
		self.write_vms({"Windows": {}, "Work": {}, "Lab": {"battery_sync": False}})
		with mock.patch("wn.agent.run_sync_loop") as loop:
			self.run_cli("start", "--foreground")
		files = loop.call_args.args[0]()
		self.assertEqual(list(files), ["Windows", "Work"])
		self.assertEqual(files["Work"].path, default_battery_file("Work"))

	def test_runs_one_camera_helper_per_vm(self):
		self.write_vms({"Windows": {"camera": True}, "Work": {"camera": True}, "Lab": {}})
		with mock.patch("wn.agent.HelperSupervisor") as camera_class, mock.patch("wn.agent.run_sync_loop"):
			self.run_cli("start", "--foreground")
		self.assertEqual([call.args[0] for call in camera_class.call_args_list], ["Windows", "Work"])
		self.assertEqual(camera_class.return_value.stop.call_count, 2)

	def test_picks_up_a_vm_added_while_it_runs(self):
		self.write_vms({"Windows": {}})
		seen = []

		def loop(battery_files, *_, **__):
			seen.append(list(battery_files()))
			self.write_vms({"Windows": {}, "Work": {"camera": True}})
			seen.append(list(battery_files()))
		with mock.patch("wn.agent.run_sync_loop", side_effect=loop), mock.patch("wn.agent.HelperSupervisor") as camera_class:
			self.run_cli("start", "--foreground")
		self.assertEqual(seen, [["Windows"], ["Windows", "Work"]])
		self.assertEqual(camera_class.call_args.args[0], "Work")
		camera_class.return_value.start.assert_called_once_with()

	def test_stops_the_camera_of_a_removed_vm(self):
		self.write_vms({"Windows": {}, "Work": {"camera": True}})
		stops = []

		def loop(battery_files, *_, **__):
			self.write_vms({"Windows": {}})
			battery_files()
			stops.append(camera_class.return_value.stop.call_count)
		with mock.patch("wn.agent.run_sync_loop", side_effect=loop), mock.patch("wn.agent.HelperSupervisor") as camera_class:
			self.run_cli("start", "--foreground")
		self.assertEqual(stops, [1])

	def write_bytes(self, data):
		with open(config_path(), "wb") as config_file:
			config_file.write(data)
		self.mtime += 10 ** 9
		os.utime(config_path(), ns=(self.mtime, self.mtime))

	def keeps_the_last_good_config(self, data):
		self.write_vms({"Windows": {}})
		seen = []

		def loop(battery_files, *_, **__):
			self.write_bytes(data)
			seen.append(list(battery_files()))
			seen.append(list(battery_files()))
		with mock.patch("wn.agent.run_sync_loop", side_effect=loop):
			_, stdout, _ = self.run_cli("start", "--foreground")
		self.assertEqual(seen, [["Windows"], ["Windows"]])
		self.assertEqual(stdout.count("config: cannot read the config, keeping the last good one:"), 1)
		self.assertNotIn("battery sync:", stdout)

	def test_a_bad_config_keeps_the_last_good_one(self):
		self.keeps_the_last_good_config(b"{")

	def test_a_config_that_is_not_utf_8_keeps_the_last_good_one(self):
		self.keeps_the_last_good_config(b'{"vms": {"\xff": {}}}')

	def test_a_failed_apply_is_tried_again(self):
		self.write_vms({"Windows": {}})
		output = io.StringIO()
		services = AgentServices(output)
		services.start(load_config())
		self.write_vms({"Windows": {}, "Work": {"camera": True}})
		camera = mock.Mock()
		with mock.patch("wn.agent.HelperSupervisor", side_effect=[OSError("boom"), camera]) as camera_class:
			for _ in range(3):
				services.refresh()
		self.assertEqual(output.getvalue(), "config: cannot apply the config, trying again: boom\n")
		self.assertEqual(camera_class.call_count, 2)
		self.assertEqual(services.cameras, {"Work": camera})
		camera.start.assert_called_once_with()

	def test_camera_turned_off_for_a_vm_that_stays(self):
		self.write_vms({"Windows": {}, "Work": {"camera": True}})
		processes = []

		def popen(command, **_):
			processes.append(BlockingCameraProcess())
			return processes[-1]
		services = AgentServices(io.StringIO(), popen)
		services.start(load_config())
		self.addCleanup(services.stop)
		deadline = time.monotonic() + 5
		while not os.path.exists(camera_pid_file_path("Work")) and time.monotonic() < deadline:
			time.sleep(0.01)
		self.assertTrue(os.path.exists(camera_pid_file_path("Work")))
		self.write_vms({"Windows": {}, "Work": {"camera": False}})
		services.refresh()
		self.assertEqual(services.cameras, {})
		self.assertTrue(processes[0].terminated.is_set())
		self.assertFalse(os.path.exists(camera_pid_file_path("Work")))

	def test_the_config_file_removed_while_it_runs(self):
		self.write_vms({"Windows": {"camera": True}})
		seen = []

		def loop(battery_files, *_, **__):
			os.remove(config_path())
			seen.append(battery_files())
			seen.append(camera_class.return_value.stop.call_count)
			seen.append(battery_files())
		with mock.patch("wn.agent.run_sync_loop", side_effect=loop), mock.patch("wn.agent.HelperSupervisor") as camera_class:
			exit_code, _, stderr = self.run_cli("start", "--foreground")
		self.assertEqual((exit_code, stderr), (0, ""))
		self.assertEqual(seen, [{}, 1, {}])

	def test_keeps_running_when_a_reload_leaves_nothing_to_do(self):
		self.write_vms({"Windows": {}})
		seen = []

		def loop(battery_files, *_, **__):
			self.write_vms({"Windows": {"battery_sync": False}})
			seen.append(battery_files())
			seen.append(battery_files())
		with mock.patch("wn.agent.run_sync_loop", side_effect=loop):
			exit_code, stdout, stderr = self.run_cli("start", "--foreground")
		self.assertEqual((exit_code, stderr), (0, ""))
		self.assertEqual(seen, [{}, {}])
		self.assertNotIn("nothing to do", stdout)

	def test_does_not_create_a_missing_battery_file(self):
		path = os.path.join(self.home.name, "wn-battery.bin")
		output = io.StringIO()
		arguments = argparse.Namespace(once=False, install=False, uninstall=False, agent_command="start", foreground=True)
		with mock.patch("wn.agent.subprocess.run", return_value=completed(DISCHARGING)):
			run_agent_command(arguments, Config(vms={"Windows": VMSettings(battery_file=path)}), output, wait=lambda seconds: True)
		self.assertFalse(os.path.exists(path))
		self.assertIn("Windows: battery sync: cannot write the battery file {}".format(path), output.getvalue())

	def test_deletes_a_leftover_camera_pid_file(self):
		self.write_vms({"Windows": {}})
		old = os.path.expanduser(OLD_CAMERA_PID_FILE)
		os.makedirs(os.path.dirname(old), exist_ok=True)
		open(old, "w").close()
		with mock.patch("wn.agent.run_sync_loop"):
			self.run_cli("start", "--foreground")
		self.assertFalse(os.path.exists(old))

	def test_once_writes_every_vm_with_battery_sync(self):
		windows = os.path.join(self.home.name, "windows.bin")
		work = os.path.join(self.home.name, "work.bin")
		self.write_vms({"Windows": {"battery_file": windows}, "Work": {"battery_file": work}, "Lab": {"battery_sync": False}})
		with mock.patch("wn.agent.subprocess.run", return_value=completed(DISCHARGING)):
			exit_code, _, stderr = self.run_cli("--once")
		self.assertEqual(exit_code, 0)
		self.assertEqual(stderr, "Windows: battery file {} written\nWork: battery file {} written\n".format(windows, work))

	def status(self, *argv):
		with mock.patch("wn.agent.subprocess.run", FakeLaunchctl()):
			return self.run_cli("status", *argv)[1]

	def test_status_reports_each_vm(self):
		self.write_vms({"Windows": {"qmp_socket": "tcp:127.0.0.1:{}".format(unused_port())}, "Work": {"battery_sync": False, "qmp_socket": "tcp:127.0.0.1:{}".format(unused_port())}})
		stdout = self.status()
		self.assertLess(stdout.index("\nWindows:\n"), stdout.index("\nWork:\n"))
		self.assertIn("\nWork:\n  QMP: ", stdout)
		self.assertIn("  Battery file: off in the config\n", stdout)

	def test_status_with_vm_reports_one_vm(self):
		self.write_vms({"Windows": {}, "Work": {"qmp_socket": "tcp:127.0.0.1:{}".format(unused_port())}})
		stdout = self.status("--vm", "Work")
		self.assertIn("\nWork:\n", stdout)
		self.assertNotIn("\nWindows:\n", stdout)

	def test_status_with_no_vms(self):
		write_config(self.home.name, {"vms": {}})
		self.assertIn("VMs: none in the config\n", self.status())


class AgentKeymapTests(unittest.TestCase):
	def setUp(self):
		self.home = tempfile.TemporaryDirectory()
		self.addCleanup(self.home.cleanup)
		patcher = mock.patch.dict(os.environ, {"HOME": self.home.name})
		patcher.start()
		self.addCleanup(patcher.stop)
		patcher = mock.patch("wn.agent.HelperSupervisor", side_effect=lambda *arguments, **_: mock.Mock(arguments=arguments))
		self.supervisor_class = patcher.start()
		self.addCleanup(patcher.stop)
		self.services = AgentServices(io.StringIO())

	def apply(self, keymap):
		self.services.apply(Config(keymap=keymap))
		return self.services.keymap

	def test_starts_wn_keymap_with_the_map(self):
		keymap = self.apply({"caps_lock": "kp_0"})
		self.assertEqual(keymap.arguments[:2], ("keymap", [keymap_executable_path(), "--state", keymap_state_file_path(), "--map", "0x700000039:0x700000062"]))
		self.assertEqual(keymap.arguments[3], keymap_pid_file_path())
		keymap.start.assert_called_once_with()

	def test_no_wn_keymap_when_the_map_is_empty(self):
		self.assertIsNone(self.apply({}))
		self.supervisor_class.assert_not_called()

	def test_stops_wn_keymap_when_the_map_becomes_empty(self):
		keymap = self.apply({"caps_lock": "kp_0"})
		self.assertIsNone(self.apply({}))
		keymap.stop.assert_called_once_with()

	def test_starts_wn_keymap_again_when_the_map_changes(self):
		old = self.apply({"caps_lock": "kp_0"})
		new = self.apply({"caps_lock": "kp_1"})
		old.stop.assert_called_once_with()
		self.assertEqual(new.arguments[1], [keymap_executable_path(), "--state", keymap_state_file_path(), "--map", "0x700000039:0x700000059"])
		new.start.assert_called_once_with()

	def test_leaves_wn_keymap_alone_when_the_map_does_not_change(self):
		keymap = self.apply({"caps_lock": "kp_0"})
		self.assertIs(self.apply({"caps_lock": "kp_0"}), keymap)
		keymap.stop.assert_not_called()
		self.assertEqual(self.supervisor_class.call_count, 1)

	def test_stop_stops_wn_keymap(self):
		keymap = self.apply({"caps_lock": "kp_0"})
		self.services.stop()
		keymap.stop.assert_called_once_with()
		self.assertIsNone(self.services.keymap)

	def test_pid_file(self):
		self.assertEqual(keymap_pid_file_path(), os.path.join(self.home.name, "Library", "Application Support", "wn", "keymap.pid"))

	def test_state_file(self):
		self.assertEqual(keymap_state_file_path(), os.path.join(self.home.name, "Library", "Application Support", "wn", "keymap-applied.txt"))

	def make_file(self, path):
		os.makedirs(os.path.dirname(path), exist_ok=True)
		open(path, "w").close()

	def test_an_empty_map_removes_mappings_a_killed_wn_keymap_left_on(self):
		self.make_file(keymap_state_file_path())
		self.make_file(keymap_executable_path())
		popen = mock.Mock()
		self.services.popen = popen
		self.apply({})
		popen.assert_called_once_with([keymap_executable_path(), "--state", keymap_state_file_path()])
		popen.return_value.wait.assert_called_once_with()

	def test_an_empty_map_runs_nothing_without_left_over_mappings(self):
		self.make_file(keymap_executable_path())
		popen = mock.Mock()
		self.services.popen = popen
		self.apply({})
		popen.assert_not_called()

	def test_an_empty_map_runs_nothing_without_wn_keymap(self):
		self.make_file(keymap_state_file_path())
		popen = mock.Mock()
		self.services.popen = popen
		self.apply({})
		popen.assert_not_called()

	def test_a_map_leaves_the_cleanup_to_wn_keymap(self):
		self.make_file(keymap_state_file_path())
		self.make_file(keymap_executable_path())
		popen = mock.Mock()
		self.services.popen = popen
		self.apply({"caps_lock": "kp_0"})
		popen.assert_not_called()


class AgentKeymapStatusTests(unittest.TestCase):
	def setUp(self):
		self.home = tempfile.TemporaryDirectory()
		self.addCleanup(self.home.cleanup)
		patcher = mock.patch.dict(os.environ, {"HOME": self.home.name})
		patcher.start()
		self.addCleanup(patcher.stop)

	def status(self, keymap):
		write_config(self.home.name, {"default_vm": "Windows", "vms": {"Windows": {"qmp_socket": "tcp:127.0.0.1:{}".format(unused_port())}}, "keymap": keymap})
		stdout = io.StringIO()
		with mock.patch("wn.agent.subprocess.run", FakeLaunchctl()):
			main(["agent", "status"], stdout=stdout, stderr=io.StringIO())
		return stdout.getvalue()

	def test_no_key_map(self):
		self.assertIn("Running: no\nKey map: none in the config\nWindows:\n", self.status({}))

	def test_running_wn_keymap(self):
		os.makedirs(os.path.dirname(keymap_pid_file_path()), exist_ok=True)
		with open(keymap_pid_file_path(), "w") as pid_file:
			pid_file.write("{}\n".format(os.getpid()))
		self.assertIn("Key map: 1 mapping, wn-keymap running, PID {}\nWindows:\n".format(os.getpid()), self.status({"caps_lock": "kp_0"}))

	def test_stopped_wn_keymap(self):
		self.assertIn("Key map: 2 mappings, wn-keymap stopped\n", self.status({"caps_lock": "kp_0", "pause": "kp_1"}))


if __name__ == "__main__":
	unittest.main()
