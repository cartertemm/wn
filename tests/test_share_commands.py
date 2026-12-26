import fcntl
import hashlib
import io
import json
import os
import subprocess
import tempfile
import unittest
from unittest import mock

from fakes import FakeBackend, FakeClock, pin_wn_command, write_one_vm_config
from wn.backends.utm import UnknownVMError, UTMCtlError
from wn.config import REMOVE_SETTING, ConfigError, VMResolutionError, agent_has_work, load_config, update_config_file, update_vm_settings
from wn.downloads import RCLONE_WINDOWS_BINARY, WINFSP_SOURCE, ShareTools
from wn.guest_runner import GuestError
from wn import share_commands
from wn.agent import AgentError, launch_agent_path, pid_file_path
from wn.share_commands import AGENT_PICKUP_TIMEOUT_SECONDS, LOCK_FILE_NAME, REMOVE_PROGRESS_SECONDS, WINFSP_NOTICE, ShareCommands, agent_is_installed, agent_is_running
from wn.share_sftp import (
	CLEANUP_SCRIPT,
	FETCH_SCRIPT,
	GUEST_CLIENT_KEY,
	GUEST_STATUS_FILE,
	GUEST_SUPERVISOR,
	PREPARE_SCRIPT,
	SHARE_PROTOCOL_VERSION,
	SUPERVISOR_SCRIPT,
	TASK_SCRIPT,
	UNPREPARE_SCRIPT,
	SharePaths,
	guest_script_bytes,
	utc_now,
)
from wn.shares import FIRST_PORT, Share, ShareError

CLIENT_KEY_TEXT = "-----BEGIN OPENSSH PRIVATE KEY-----\nsecretkeymaterial\n-----END OPENSSH PRIVATE KEY-----\n"
HOST_PUBLIC_KEY_TEXT = "ssh-ed25519 AAAAhost wn-share\n"
SHARE_NAME = "Projects"
VM_PATH = "C:\\Users\\c\\Projects"
FOLDER = "C:\\ProgramData\\wn\\shares\\Projects"
TOOLS = ShareTools("/downloads/rclone-mac.zip", "/downloads/rclone-windows.zip", "/downloads/winfsp.msi")


def setUpModule():
	pin_wn_command()


def prepare_result(**changes):
	result = {
		"winfsp": "ok",
		"rclone_sha256": RCLONE_WINDOWS_BINARY.sha256,
		"supervisor_sha256": None,
		"client_key_sha256": None,
		"parent_exists": True,
		"vm_path": "missing",
		"removing": False,
		"linked_parent": None,
		"system_folder": None,
	}
	result.update(changes)
	return result


def sha256_text(text):
	return hashlib.sha256(text.encode("utf-8")).hexdigest()


def status_text(shares, updated="2026-11-17T10:00:00Z"):
	return json.dumps({"updated": updated, "shares": shares})


def entry(state, **extra):
	return {"state": state, "detail": "", "pid": None, **extra}


def script_failure(label, output):
	return GuestError("{} failed in Windows with exit code 1:\n{}".format(label, output))


class FakeRunner:
	"""Stands in for GuestRunner. Scripts are told apart by their label, the script file name."""

	def __init__(self, results=None):
		self.calls = []
		self.files = {}
		self.on_call = None
		self.push_errors = {}
		self.results = {
			PREPARE_SCRIPT: prepare_result(),
			FETCH_SCRIPT: {"mismatch": None, "winfsp_exit": 0, "winfsp_log": []},
			TASK_SCRIPT: {},
			CLEANUP_SCRIPT: {"cleaned": True, "shares_with_cache": []},
			UNPREPARE_SCRIPT: {},
		}
		self.results.update(results or {})

	def _record(self, call):
		self.calls.append(call)
		if self.on_call is not None:
			self.on_call(call)

	def run_json(self, script, params=None, timeout=None, label=None):
		self._record(("run", label, params))
		result = self.results[label]
		if isinstance(result, Exception):
			raise result
		return result

	def push(self, guest_path, data):
		self._record(("push", guest_path))
		if guest_path in self.push_errors:
			raise self.push_errors[guest_path]
		self.files[guest_path] = data.decode("utf-8")

	def pull(self, guest_path):
		self._record(("pull", guest_path))
		value = self.files.get(guest_path)
		if callable(value):
			value = value()
		if value is None:
			raise UTMCtlError("utmctl file failed with exit code 1: Error: cannot open file")
		return value


class FakeOffer:
	def __init__(self, files, log):
		self.files = dict(files)
		self.open = False
		log.append(self)

	def __enter__(self):
		self.open = True
		return self

	def __exit__(self, *exc_info):
		self.open = False

	def url(self, name):
		return "http://offer/" + name


class ShareCommandTestCase(unittest.TestCase):
	def setUp(self):
		self.home = tempfile.TemporaryDirectory()
		self.addCleanup(self.home.cleanup)
		patcher = mock.patch.dict(os.environ, {"HOME": self.home.name})
		patcher.start()
		self.addCleanup(patcher.stop)
		self.mac_folder = self.make_mac_folder(SHARE_NAME)
		self.paths = SharePaths(os.path.join(self.home.name, "support", "shares"), os.path.join(self.home.name, "logs"))
		os.makedirs(self.paths.root)
		with open(self.paths.client_key("Windows"), "w") as handle:
			handle.write(CLIENT_KEY_TEXT)
		write_one_vm_config(self.home.name)
		self.runner = FakeRunner()
		self.backend = FakeBackend()
		self.clock = FakeClock()
		self.output = io.StringIO()
		self.offers = []
		self.installs = []
		self.started_with = []
		self.serve(SHARE_NAME)
		self.mount(SHARE_NAME)

	def reset_output(self):
		self.output.truncate(0)
		self.output.seek(0)

	def make_mac_folder(self, name):
		path = os.path.join(self.home.name, name)
		os.makedirs(path)
		return os.path.realpath(path)

	def write_agent_state(self, shares, **values):
		state = {"protocol": SHARE_PROTOCOL_VERSION, "updated": utc_now(), "shares": shares}
		state.update(values)
		with open(self.paths.state_file, "w") as handle:
			json.dump(state, handle)

	def serve(self, name, state="serving", detail="192.168.64.1:47321"):
		self.write_agent_state({name: entry(state, detail=detail, pid=1234)})

	def mount(self, name):
		self.runner.files[GUEST_STATUS_FILE] = status_text({name: entry("mounted", pid=5678)})

	def new_host_key(self, paths, name):
		for path, text in ((paths.host_key(name), "private\n"), (paths.host_public_key(name), HOST_PUBLIC_KEY_TEXT)):
			with open(path, "w") as handle:
				handle.write(text)

	def assert_no_host_key(self, name=SHARE_NAME):
		self.assertFalse(os.path.exists(self.paths.host_key(name)))
		self.assertFalse(os.path.exists(self.paths.host_public_key(name)))

	def install_agent(self):
		self.installs.append(True)
		return "/agents/com.wn.agent.plist"

	def commands(self, vm_name="Windows", backend_for=None, **changes):
		options = dict(
			runner_factory=lambda backend: self.runner,
			paths=self.paths,
			fetch_tools=lambda report, output: TOOLS,
			install_binaries=lambda tools, paths: None,
			ensure_key=lambda paths, vm_name: None,
			new_host_key=self.new_host_key,
			agent_installed=lambda: True,
			agent_running=lambda: True,
			install_agent=self.install_agent,
			start_agent=lambda output: self.started_with.append([share.name for share in load_config().shares]),
			offer_factory=lambda files: FakeOffer(files, self.offers),
			can_bind=lambda port: True,
			address_present=lambda: True,
			clock=self.clock,
			sleep=self.clock.sleep,
		)
		options.update(changes)
		return ShareCommands(load_config(), vm_name, backend_for or (lambda name: self.backend), self.output, **options)

	def add(self, mac_dir=None, vm_dir=VM_PATH, **options):
		return self.commands().add_share(mac_dir or self.mac_folder, vm_dir, **options)

	def config_text(self):
		with open(os.path.join(self.home.name, ".config", "wn", "config.json")) as handle:
			return handle.read()

	def runs(self):
		return [call[1] for call in self.runner.calls if call[0] == "run"]

	def pushes(self):
		return [call[1] for call in self.runner.calls if call[0] == "push"]

	def params_of(self, label):
		return [call[2] for call in self.runner.calls if call[0] == "run" and call[1] == label][0]

	def assert_refused_with_config_unchanged(self, message=None):
		before = self.config_text()
		with self.assertRaises(ShareError) as caught:
			self.add()
		self.assertEqual(self.config_text(), before)
		self.assertEqual(load_config().shares, ())
		if message is not None:
			self.assertEqual(str(caught.exception), message)
		return caught.exception

	def assert_rolled_back(self):
		self.assertIn(FOLDER + "\\remove", self.runner.files)
		self.assertEqual(self.runner.files[FOLDER + "\\remove"], "")
		self.assertEqual(load_config().shares, ())
		self.assert_no_host_key()

	def time_of_the_rollback(self):
		"""Return a list that gets the clock time at which the rollback asks Windows to remove the share."""
		times = []
		self.runner.on_call = lambda call: times.append(self.clock.now) if call == ("push", FOLDER + "\\remove") else None
		return times

	def hold_lock(self):
		handle = open(os.path.join(self.paths.root, LOCK_FILE_NAME), "a")
		self.addCleanup(handle.close)
		fcntl.flock(handle, fcntl.LOCK_EX | fcntl.LOCK_NB)


class VMCheckTests(ShareCommandTestCase):
	def test_stopped_vm_is_refused_before_any_guest_call(self):
		self.backend.state = "stopped"
		self.assert_refused_with_config_unchanged("VM 'Windows' is stopped. Run wn start, wait until Windows has started, then run wn share again")
		self.assertEqual(self.runner.calls, [])

	def test_guest_agent_down_is_refused(self):
		self.backend.ip_address = None
		self.assert_refused_with_config_unchanged("Windows is still starting (no answer from the guest agent). Try again in a minute. If this keeps happening, install the UTM guest tools in Windows")
		self.assertEqual(self.runner.calls, [])

	def test_guest_agent_error_is_refused(self):
		self.backend.ip = mock.Mock(side_effect=UTMCtlError("utmctl ip-address failed with exit code 1"))
		self.assert_refused_with_config_unchanged("Windows is still starting (no answer from the guest agent). Try again in a minute. If this keeps happening, install the UTM guest tools in Windows")
		self.assertEqual(self.runner.calls, [])

	def test_vm_off_the_shared_network_is_refused_before_any_work(self):
		with self.assertRaises(ShareError) as caught:
			self.commands(address_present=lambda: False).add_share(self.mac_folder, VM_PATH)
		self.assertEqual(str(caught.exception), "192.168.64.1 is not on this Mac. wn shares need the VM's network set to Shared Network in UTM. Change it in the VM's Network settings, restart the VM, then run wn share again")
		self.assertEqual(self.runner.calls, [])
		self.assertEqual(self.installs, [])
		self.assertEqual(load_config().shares, ())

	def test_duplicate_name_and_overlap_are_refused_before_the_vm_check(self):
		update_config_file({"shares": [Share(SHARE_NAME, "Windows", "mac_to_vm", "/elsewhere", "C:\\Other", False, FIRST_PORT).to_dict()]})
		with self.assertRaises(ShareError) as caught:
			self.add()
		self.assertIn("already exists", str(caught.exception))
		with self.assertRaises(ShareError) as caught:
			self.add(vm_dir="C:\\Other\\Inner", name="Other")
		self.assertIn("overlaps C:\\Other", str(caught.exception))
		update_config_file({"shares": [Share("Old", "Windows", "mac_to_vm", self.mac_folder, "C:\\Other", False, FIRST_PORT).to_dict()]})
		with self.assertRaises(ShareError) as caught:
			self.add(vm_dir="C:\\New")
		self.assertIn("the Mac folder of share 'Old'", str(caught.exception))
		self.assertNotIn(("status",), self.backend.calls)
		self.assertEqual(self.runner.calls, [])


class AgentStateTests(unittest.TestCase):
	def setUp(self):
		self.home = tempfile.TemporaryDirectory()
		self.addCleanup(self.home.cleanup)
		patcher = mock.patch.dict(os.environ, {"HOME": self.home.name})
		patcher.start()
		self.addCleanup(patcher.stop)

	def launchctl(self, output):
		return lambda argv, **options: subprocess.CompletedProcess(argv, 0, stdout=output, stderr="")

	def install(self):
		os.makedirs(os.path.dirname(launch_agent_path()), exist_ok=True)
		open(launch_agent_path(), "w").close()

	def test_installed_means_the_launch_agent_file_exists(self):
		self.assertFalse(agent_is_installed())
		self.install()
		self.assertTrue(agent_is_installed())

	def test_running_under_launchd(self):
		self.install()
		self.assertTrue(agent_is_running(self.launchctl("\tpid = 42\n"), uid=501))
		self.assertFalse(agent_is_running(self.launchctl("\tstate = waiting\n"), uid=501))

	def test_launchd_is_not_asked_when_not_installed(self):
		self.assertFalse(agent_is_running(mock.Mock(side_effect=AssertionError("launchctl was called")), uid=501))

	def test_running_in_the_foreground(self):
		os.makedirs(os.path.dirname(pid_file_path()), exist_ok=True)
		with open(pid_file_path(), "w") as handle:
			handle.write(str(os.getpid()))
		self.assertTrue(agent_is_running(mock.Mock(side_effect=AssertionError("launchctl was called")), uid=501))


class AgentTests(ShareCommandTestCase):
	def test_agent_is_installed_when_missing(self):
		self.commands(agent_installed=lambda: False, agent_running=lambda: False).add_share(self.mac_folder, VM_PATH)
		self.assertEqual(len(self.installs), 1)
		self.assertEqual(self.started_with, [[SHARE_NAME]])
		lines = self.output.getvalue().splitlines()
		self.assertEqual(lines[:4], [
			"Installed the wn agent and started it: /agents/com.wn.agent.plist",
			"It runs the Mac side of your shared folders.",
			"Log: {}".format(os.path.join(self.home.name, "Library", "Logs", "wn-agent.log")),
			"To remove it: wn agent --uninstall",
		])

	def test_a_stopped_agent_is_started_once_the_share_is_in_the_config(self):
		update_vm_settings("Windows", {"battery_sync": False})
		self.commands(agent_running=lambda: False).add_share(self.mac_folder, VM_PATH)
		self.assertEqual(self.installs, [])
		self.assertEqual(self.started_with, [[SHARE_NAME]])

	def add_with_stopped_agent(self, start_agent=lambda output: None, **changes):
		self.assertTrue(agent_has_work(load_config()))
		commands = self.commands(start_agent=start_agent, **dict({"agent_running": lambda: False}, **changes))
		commands.add_share(self.mac_folder, VM_PATH)

	def assert_nothing_changed(self, before):
		self.assertEqual(self.runner.calls, [])
		self.assertEqual(self.installs, [])
		self.assertEqual(load_config().shares, ())
		self.assertEqual(self.config_text(), before)
		self.assert_no_host_key()

	def test_a_stopped_agent_with_work_is_started_before_anything_changes(self):
		events = []
		before = self.config_text()

		def start(output):
			events.append(("start", self.config_text() == before))
			self.serve(SHARE_NAME)

		def fetch(report, output):
			events.append(("fetch", self.config_text() == before))
			return TOOLS

		self.runner.on_call = lambda call: events.append(call[:2])
		self.add_with_stopped_agent(start, agent_running=lambda: bool(events), fetch_tools=fetch)
		self.assertEqual(events[:3], [("start", True), ("fetch", True), ("run", PREPARE_SCRIPT)])
		self.assertEqual(self.installs, [])

	def test_a_failed_start_command_changes_nothing(self):
		before = self.config_text()
		error = AgentError("launchctl bootstrap failed with exit code 5: Input/output error")
		fetch = mock.Mock()
		with self.assertRaises(AgentError) as caught:
			self.add_with_stopped_agent(mock.Mock(side_effect=error), fetch_tools=fetch)
		self.assertIs(caught.exception, error)
		fetch.assert_not_called()
		self.assert_nothing_changed(before)

	def test_an_agent_that_does_not_stay_up_changes_nothing(self):
		cases = (
			("never runs, with a fresh state file left behind", lambda: False, lambda output: None),
			("never runs, and leaves a fresh state file after the start", lambda: False, lambda output: self.serve(SHARE_NAME)),
			("crashes and is restarted by launchd every 10 s", lambda: self.clock.now % 10 == 1, lambda output: self.serve(SHARE_NAME)),
			("is between two crashes at the deadline", lambda: self.clock.now % 10 < 5 and self.clock.now > 0, lambda output: None),
		)
		for case, running, start in cases:
			with self.subTest(case=case):
				self.clock.now = 0
				self.serve(SHARE_NAME)
				before = self.config_text()
				fetch = mock.Mock()
				with self.assertRaises(ShareError) as caught:
					self.add_with_stopped_agent(start, agent_running=running, fetch_tools=fetch)
				self.assertEqual(str(caught.exception), "the wn agent did not start and stay running, so wn share changed nothing in Windows. See {} for the cause. If you updated wn or moved its folder, run wn agent --install. Then run wn share again".format(os.path.join(self.home.name, "Library", "Logs", "wn-agent.log")))
				fetch.assert_not_called()
				self.assert_nothing_changed(before)

	def test_a_slow_agent_start_succeeds(self):
		start_seconds = AGENT_PICKUP_TIMEOUT_SECONDS - 1
		real_read = share_commands.read_mac_state

		def read(paths):
			if self.clock.now >= start_seconds:
				self.serve(SHARE_NAME)
			return real_read(paths)

		with mock.patch.object(share_commands, "read_mac_state", read):
			self.add_with_stopped_agent(agent_running=lambda: self.clock.now >= start_seconds)
		self.assertEqual(self.installs, [])
		self.assertEqual(len(load_config().shares), 1)

	def test_a_stopped_agent_that_is_too_old_is_installed_again_before_guest_work(self):
		for case, start_old_agent in (
			("another protocol", lambda: self.write_agent_state({}, protocol=1)),
			("no state file, with a fresh one left behind", lambda: None),
		):
			with self.subTest(case=case):
				self.clock.now = 0
				self.runner.calls = []
				self.reset_output()
				self.serve(SHARE_NAME)
				started = []
				calls_at_install = []

				def start(output):
					if not started:
						start_old_agent()
					started.append(True)

				def install():
					calls_at_install.append(list(self.runner.calls))
					self.serve(SHARE_NAME)
					return "/agents/com.wn.agent.plist"

				self.add_with_stopped_agent(start, agent_running=lambda: bool(started), install_agent=install)
				self.assertEqual(calls_at_install, [[]])
				self.assertIn("The running wn agent is older than this wn", self.output.getvalue())
				self.assertEqual(len(load_config().shares), 1)
				update_config_file({"shares": REMOVE_SETTING})

	def test_a_current_agent_is_not_installed_again(self):
		self.add()
		self.assertEqual(self.installs, [])
		self.assertNotIn("older than this wn", self.output.getvalue())

	def test_an_agent_that_cannot_serve_shares_is_installed_again_before_guest_work(self):
		cases = (
			("no state file", None),
			("no protocol", {"protocol": None}),
			("another protocol", {"protocol": SHARE_PROTOCOL_VERSION + 1}),
			("a stale state", {"updated": "2026-01-01T00:00:00Z"}),
			("a bad time", {"updated": "now"}),
		)
		for case, values in cases:
			with self.subTest(case=case):
				self.installs.clear()
				self.runner.calls = []
				self.reset_output()
				if values is None:
					os.remove(self.paths.state_file)
				else:
					self.write_agent_state({}, **values)
				calls_at_install = []
				commands = self.commands(install_agent=lambda: calls_at_install.append(list(self.runner.calls)) or self.serve(SHARE_NAME) or "/agents/com.wn.agent.plist")
				commands.add_share(self.mac_folder, VM_PATH)
				self.assertEqual(calls_at_install, [[]])
				self.assertEqual(self.output.getvalue().splitlines()[0], "The running wn agent is older than this wn and cannot serve shares. Installed the new agent and restarted it: /agents/com.wn.agent.plist")
				self.runner.files.pop(FOLDER + "\\remove", None)
				update_config_file({"shares": REMOVE_SETTING})

	def test_an_agent_that_speaks_protocol_1_is_installed_again(self):
		self.write_agent_state({SHARE_NAME: entry("serving", pid=1234)}, protocol=1)
		self.add()
		self.assertEqual(self.installs, [True])
		self.assertIn("The running wn agent is older than this wn", self.output.getvalue())

	def test_the_agent_check_waits_for_a_first_state_file(self):
		os.remove(self.paths.state_file)
		real_read = share_commands.read_mac_state

		def read(paths):
			if self.clock.now >= 2:
				self.serve(SHARE_NAME)
			return real_read(paths)

		with mock.patch.object(share_commands, "read_mac_state", read):
			self.add()
		self.assertEqual(self.installs, [])


class AddShareTests(ShareCommandTestCase):
	def test_steps_run_in_order(self):
		snapshots = {}

		def snapshot(call):
			snapshots[call[:2]] = tuple(share.name for share in load_config().shares)

		self.runner.on_call = snapshot
		self.add()
		self.assertEqual(self.runner.calls[0][:2], ("run", PREPARE_SCRIPT))
		self.assertEqual([call[:2] for call in self.runner.calls[1:]], [
			("push", GUEST_CLIENT_KEY),
			("push", GUEST_SUPERVISOR),
			("push", FOLDER + "\\rclone.conf"),
			("push", FOLDER + "\\known_hosts"),
			("push", FOLDER + "\\share.json"),
			("run", TASK_SCRIPT),
			("pull", GUEST_STATUS_FILE),
		])
		self.assertEqual(snapshots[("push", FOLDER + "\\share.json")], ())
		self.assertEqual(snapshots[("run", TASK_SCRIPT)], (SHARE_NAME,))
		self.assertEqual(self.params_of(PREPARE_SCRIPT), {"name": SHARE_NAME, "vm_path": VM_PATH})
		self.assertEqual(self.params_of(TASK_SCRIPT), {"restart": True})
		self.assertEqual(load_config().shares, (Share(SHARE_NAME, "Windows", "mac_to_vm", self.mac_folder, VM_PATH, False, FIRST_PORT),))

	def test_guest_files_have_the_share_contents(self):
		self.add()
		self.assertEqual(self.runner.files[GUEST_CLIENT_KEY], CLIENT_KEY_TEXT)
		self.assertEqual(self.runner.files[GUEST_SUPERVISOR], guest_script_bytes(SUPERVISOR_SCRIPT).decode("utf-8"))
		self.assertIn("port = {}\n".format(FIRST_PORT), self.runner.files[FOLDER + "\\rclone.conf"])
		self.assertEqual(self.runner.files[FOLDER + "\\known_hosts"], "192.168.64.1 ssh-ed25519 AAAAhost\n[192.168.64.1]:47321 ssh-ed25519 AAAAhost\n")
		self.assertEqual(json.loads(self.runner.files[FOLDER + "\\share.json"]), {"name": SHARE_NAME, "mount_path": VM_PATH, "read_only": False, "port": FIRST_PORT})

	def test_each_share_gets_its_own_host_key(self):
		keys = []

		def new_host_key(paths, name):
			keys.append(name)
			self.new_host_key(paths, name)
			with open(paths.host_public_key(name), "w") as handle:
				handle.write("ssh-ed25519 AAAA{} wn-share\n".format(name))

		self.commands(new_host_key=new_host_key).add_share(self.mac_folder, VM_PATH)
		other = self.make_mac_folder("Other")
		self.serve("Other")
		self.mount("Other")
		self.commands(new_host_key=new_host_key).add_share(other, "C:\\Other")
		self.assertEqual(keys, [SHARE_NAME, "Other"])
		self.assertIn("ssh-ed25519 AAAAProjects\n", self.runner.files[FOLDER + "\\known_hosts"])
		self.assertIn("[192.168.64.1]:47322 ssh-ed25519 AAAAOther\n", self.runner.files["C:\\ProgramData\\wn\\shares\\Other\\known_hosts"])

	def test_no_fetch_when_winfsp_and_rclone_are_present(self):
		self.add()
		self.assertNotIn(FETCH_SCRIPT, self.runs())
		self.assertEqual(self.offers, [])
		self.assertNotIn(WINFSP_NOTICE, self.output.getvalue())

	def test_fetch_offers_only_what_is_missing(self):
		self.runner.results[PREPARE_SCRIPT] = prepare_result(rclone_sha256="0" * 64)
		self.runner.results[FETCH_SCRIPT] = {"mismatch": None, "winfsp_exit": None, "winfsp_log": []}
		open_during_fetch = []
		self.runner.on_call = lambda call: open_during_fetch.append(self.offers[0].open) if call[:2] == ("run", FETCH_SCRIPT) else None
		self.add()
		self.assertEqual(len(self.offers), 1)
		self.assertEqual(self.offers[0].files, {"rclone.exe": self.paths.windows_rclone})
		self.assertEqual(open_during_fetch, [True])
		self.assertEqual(self.params_of(FETCH_SCRIPT), {
			"rclone_url": "http://offer/rclone.exe",
			"rclone_sha256": RCLONE_WINDOWS_BINARY.sha256,
			"winfsp_url": "",
			"winfsp_sha256": "",
			"winfsp_name": "",
		})
		self.assertNotIn(WINFSP_NOTICE, self.output.getvalue())

	def test_winfsp_install_prints_the_notice_once(self):
		self.runner.results[PREPARE_SCRIPT] = prepare_result(winfsp="missing")
		self.add()
		self.assertEqual(self.offers[0].files, {WINFSP_SOURCE.file_name: TOOLS.winfsp_msi})
		self.assertEqual(self.params_of(FETCH_SCRIPT), {
			"rclone_url": "",
			"rclone_sha256": "",
			"winfsp_url": "http://offer/" + WINFSP_SOURCE.file_name,
			"winfsp_sha256": WINFSP_SOURCE.sha256,
			"winfsp_name": WINFSP_SOURCE.file_name,
		})
		lines = self.output.getvalue().splitlines()
		self.assertEqual(lines.count(WINFSP_NOTICE), 1)
		self.assertLess(lines.index(WINFSP_NOTICE), lines.index("Projects: {} is now at {} in Windows, read and write".format(self.mac_folder, VM_PATH)))

	def test_winfsp_notice_prints_when_a_later_step_fails(self):
		self.runner.results[PREPARE_SCRIPT] = prepare_result(winfsp="missing")
		self.runner.results[TASK_SCRIPT] = script_failure(TASK_SCRIPT, "task failed")
		with self.assertRaises(GuestError):
			self.add()
		self.assertEqual(self.output.getvalue().splitlines(), [WINFSP_NOTICE])

	def test_hash_mismatch_in_windows_stops(self):
		self.runner.results[PREPARE_SCRIPT] = prepare_result(rclone_sha256=None)
		self.runner.results[FETCH_SCRIPT] = {"mismatch": "rclone.exe", "winfsp_exit": None, "winfsp_log": []}
		self.assert_refused_with_config_unchanged("the file Windows received does not match its SHA-256 (rclone.exe). Windows deleted it. Run wn share again")
		self.assertEqual(self.pushes(), [])

	def test_winfsp_restart_needed_stops(self):
		self.runner.results[PREPARE_SCRIPT] = prepare_result(winfsp="old")
		self.runner.results[FETCH_SCRIPT] = {"mismatch": None, "winfsp_exit": 3010, "winfsp_log": ["restart required"]}
		self.assert_refused_with_config_unchanged("WinFsp is installed but Windows needs a restart. Restart Windows, then run wn share again")
		self.assertEqual(self.pushes(), [])
		self.assertEqual(self.output.getvalue().splitlines(), [WINFSP_NOTICE])

	def test_winfsp_failure_shows_the_code_and_log(self):
		self.runner.results[PREPARE_SCRIPT] = prepare_result(winfsp="missing")
		self.runner.results[FETCH_SCRIPT] = {"mismatch": None, "winfsp_exit": 1603, "winfsp_log": ["line one", "line two"]}
		self.assert_refused_with_config_unchanged("WinFsp setup failed in Windows with exit code 1603:\nline one\nline two")
		self.assertEqual(self.pushes(), [])
		self.assertNotIn(WINFSP_NOTICE, self.output.getvalue())

	def test_refused_vm_paths(self):
		cases = (
			(prepare_result(vm_path="files"), VM_PATH + " has files in Windows. Pick an empty or new folder"),
			(prepare_result(vm_path="junction"), VM_PATH + " is already a mount point in Windows"),
			(prepare_result(vm_path="file"), VM_PATH + " is a file in Windows"),
			(prepare_result(parent_exists=False), "the folder that holds " + VM_PATH + " does not exist in Windows. Create it first"),
			(prepare_result(linked_parent="C:\\Users\\c"), "C:\\Users\\c in Windows is a link or mount point. Pick a path with no link in it"),
			(prepare_result(system_folder="C:\\Windows"), VM_PATH + " is inside C:\\Windows in Windows. Pick a folder outside it"),
		)
		for result, message in cases:
			with self.subTest(message=message):
				self.runner.calls = []
				self.runner.results[PREPARE_SCRIPT] = result
				self.assert_refused_with_config_unchanged(message)
				self.assertEqual(self.runs(), [PREPARE_SCRIPT, UNPREPARE_SCRIPT])
				self.assertEqual(self.params_of(UNPREPARE_SCRIPT), {"name": SHARE_NAME})
				self.assertEqual(self.pushes(), [])

	def test_share_that_windows_is_removing_starts_the_supervisor_and_is_refused(self):
		self.runner.results[PREPARE_SCRIPT] = prepare_result(removing=True)
		self.assert_refused_with_config_unchanged("Windows is still removing a share named Projects. Wait a minute and run wn share again")
		self.assertEqual(self.runs(), [PREPARE_SCRIPT, TASK_SCRIPT])
		self.assertEqual(self.params_of(TASK_SCRIPT), {"restart": False})
		self.assertEqual(self.pushes(), [])

	def test_mount_status_with_another_letter_case_counts(self):
		self.runner.files[GUEST_STATUS_FILE] = status_text({"projects": entry("mounted", pid=1)})
		self.add()
		self.assertEqual(len(load_config().shares), 1)

	def test_second_command_at_the_same_time_is_refused(self):
		self.hold_lock()
		self.assert_refused_with_config_unchanged("another wn share or wn unshare command is running. Wait for it to finish, then try again")
		self.assertEqual(self.runner.calls, [])

	def test_lock_is_released_after_a_failure(self):
		self.runner.results[TASK_SCRIPT] = script_failure(TASK_SCRIPT, "task failed")
		with self.assertRaises(GuestError):
			self.add()
		self.hold_lock()

	def test_empty_vm_folder_is_accepted(self):
		self.runner.results[PREPARE_SCRIPT] = prepare_result(vm_path="empty")
		self.add()
		self.assertEqual(len(load_config().shares), 1)

	def test_unchanged_key_and_supervisor_are_not_pushed(self):
		self.runner.results[PREPARE_SCRIPT] = prepare_result(
			client_key_sha256=sha256_text(CLIENT_KEY_TEXT),
			supervisor_sha256=sha256_text(guest_script_bytes(SUPERVISOR_SCRIPT).decode("utf-8")),
		)
		self.add()
		self.assertNotIn(GUEST_CLIENT_KEY, self.pushes())
		self.assertNotIn(GUEST_SUPERVISOR, self.pushes())
		self.assertEqual(self.params_of(TASK_SCRIPT), {"restart": False})

	def test_changed_key_is_pushed_again(self):
		self.runner.results[PREPARE_SCRIPT] = prepare_result(client_key_sha256=sha256_text("old key"))
		self.add()
		self.assertIn(GUEST_CLIENT_KEY, self.pushes())

	def test_port_skips_used_and_unbindable_ports(self):
		other = self.make_mac_folder("Other")
		update_config_file({"shares": [Share("Other", "Windows", "mac_to_vm", other, "C:\\Other", False, FIRST_PORT).to_dict()]})
		self.commands(can_bind=lambda port: port != FIRST_PORT + 1).add_share(self.mac_folder, VM_PATH)
		self.assertEqual(load_config().shares[1].port, FIRST_PORT + 2)

	def test_default_name_and_backslash_path(self):
		self.add(vm_dir="C:/Users/c/Projects/")
		share = load_config().shares[0]
		self.assertEqual(share.name, SHARE_NAME)
		self.assertEqual(share.vm_path, VM_PATH)

	def test_name_option_overrides_the_default(self):
		folder = "C:\\ProgramData\\wn\\shares\\Work"
		self.serve("Work")
		self.mount("Work")
		self.add(name="Work")
		self.assertEqual(load_config().shares[0].name, "Work")
		self.assertIn(folder + "\\share.json", self.pushes())

	def test_output_lines(self):
		self.add()
		self.assertEqual(self.output.getvalue().splitlines(), [
			"Projects: {} is now at {} in Windows, read and write".format(self.mac_folder, VM_PATH),
			"Windows writes reach the Mac about 5 s after a file is closed. See wn share --help for the limits.",
		])

	def test_folders_that_macos_protects_get_a_notice_before_the_wait(self):
		for parts in (("Desktop",), ("Documents", "Work"), ("Downloads",), ("Library", "Mobile Documents", "com~apple~CloudDocs", "Notes")):
			with self.subTest(parts=parts):
				self.reset_output()
				self.runner.calls = []
				update_config_file({"shares": REMOVE_SETTING})
				folder = self.make_mac_folder(os.path.join(*parts))
				reads = []
				self.runner.on_call = lambda call: reads.append(self.output.getvalue()) if call[:2] == ("run", TASK_SCRIPT) else None
				self.add(mac_dir=folder, name=SHARE_NAME)
				notice = "If macOS asks whether wn-agent may access {}, click Allow.".format(folder)
				self.assertEqual(self.output.getvalue().splitlines()[0], notice)
				self.assertIn(notice, reads[0])

	def test_other_folders_get_no_notice(self):
		self.add()
		self.assertNotIn("click Allow", self.output.getvalue())

	def test_the_notice_covers_volumes(self):
		self.assertTrue(share_commands.macos_may_ask("/Volumes/Backup/Photos"))
		self.assertFalse(share_commands.macos_may_ask("/VolumesOther"))

	def test_read_only_output_and_share(self):
		self.add(read_only=True)
		self.assertEqual(self.output.getvalue().splitlines()[0], "Projects: {} is now at {} in Windows, read only".format(self.mac_folder, VM_PATH))
		self.assertTrue(load_config().shares[0].read_only)
		self.assertTrue(json.loads(self.runner.files[FOLDER + "\\share.json"])["read_only"])

	def test_paths_with_special_characters_pass_as_data(self):
		mac_folder = self.make_mac_folder("My $files & 'docs' 100%")
		vm_path = "C:\\Users\\c\\My $files & 'docs' 100%"
		name = "My-files-docs-100"
		self.serve(name)
		self.mount(name)
		self.add(mac_dir=mac_folder, vm_dir=vm_path)
		self.assertEqual(self.params_of(PREPARE_SCRIPT), {"name": name, "vm_path": vm_path})
		share_json = json.loads(self.runner.files["C:\\ProgramData\\wn\\shares\\{}\\share.json".format(name)])
		self.assertEqual(share_json["mount_path"], vm_path)
		share = load_config().shares[0]
		self.assertEqual((share.mac_path, share.vm_path), (mac_folder, vm_path))
		self.assertIn("{} is now at {} in Windows".format(mac_folder, vm_path), self.output.getvalue())

	def test_private_key_goes_only_through_push(self):
		self.runner.results[PREPARE_SCRIPT] = prepare_result(winfsp="missing", rclone_sha256=None)
		self.runner.results[TASK_SCRIPT] = script_failure(TASK_SCRIPT, "task failed")
		with self.assertRaises(GuestError) as caught:
			self.add()
		secret = "secretkeymaterial"
		self.assertEqual(self.runner.files[GUEST_CLIENT_KEY], CLIENT_KEY_TEXT)
		for call in self.runner.calls:
			if call[0] == "run":
				self.assertNotIn(secret, json.dumps(call[2]))
		for offer in self.offers:
			self.assertNotIn(self.paths.client_key("Windows"), offer.files.values())
		self.assertNotIn(secret, self.output.getvalue())
		self.assertNotIn(secret, str(caught.exception))


class StatusPollTests(ShareCommandTestCase):
	def test_missing_or_unparsable_status_means_not_ready_yet(self):
		answers = [None, "{", "\ufeff" + status_text({}), "\ufeff" + status_text({SHARE_NAME: entry("mounted", pid=1)})]
		self.runner.files[GUEST_STATUS_FILE] = lambda: answers.pop(0)
		self.add()
		self.assertEqual(answers, [])
		self.assertEqual(len(load_config().shares), 1)
		self.assertIn("is now at", self.output.getvalue())

	def test_status_that_is_not_an_object_is_not_ready(self):
		answers = ["[]", json.dumps({"shares": []}), json.dumps({"shares": {SHARE_NAME: "mounted"}}), status_text({SHARE_NAME: {"state": "mounted", "detail": ""}})]
		self.runner.files[GUEST_STATUS_FILE] = lambda: answers.pop(0)
		self.add()
		self.assertEqual(answers, [])

	def test_unparsable_status_never_counts_as_mounted(self):
		self.runner.files[GUEST_STATUS_FILE] = "{"
		with self.assertRaises(ShareError) as caught:
			self.add()
		self.assertIn("Windows did not mount the share within 90 s. Windows reports: unknown.", str(caught.exception))
		self.assert_rolled_back()

	def slow_status(self, mounted_at, read_seconds=11, states=None):
		"""Make each status read take ``read_seconds`` and return the status as it was when the read began."""

		def read():
			began = self.clock.now
			self.clock.now += read_seconds
			if began >= mounted_at:
				return status_text({SHARE_NAME: entry("mounted", pid=1)})
			state = (states or (lambda now: "starting"))(began)
			return status_text({SHARE_NAME: entry(state, pid=1)} if state else {})

		self.runner.files[GUEST_STATUS_FILE] = read

	def test_slow_reads_get_a_read_that_began_after_the_deadline(self):
		self.slow_status(mounted_at=95)
		self.add()
		self.assertEqual(len(load_config().shares), 1)
		self.assertIn("is now at", self.output.getvalue())

	def test_a_stale_starting_status_times_out_after_90_s(self):
		self.slow_status(mounted_at=float("inf"))
		failed_at = self.time_of_the_rollback()
		with self.assertRaises(ShareError) as caught:
			self.add()
		self.assertIn("Windows did not mount the share within 90 s. Windows reports: starting.", str(caught.exception))
		self.assertGreaterEqual(failed_at[0], 90)
		self.assertLess(failed_at[0], 120)
		self.assert_rolled_back()

	def test_a_change_of_state_moves_the_deadline(self):
		self.slow_status(mounted_at=150, states=lambda now: None if now < 20 else "starting" if now < 80 else "waiting")
		self.add()
		self.assertEqual(len(load_config().shares), 1)

	def test_states_that_do_not_fix_themselves_fail_at_once(self):
		cases = (
			({"state": "blocked", "detail": VM_PATH + " exists as a local folder with files", "pid": None}, "blocked, " + VM_PATH + " exists as a local folder with files"),
			({"state": "error", "detail": "Access is denied", "pid": None}, "error, Access is denied"),
		)
		for entry, reported in cases:
			with self.subTest(reported=reported):
				self.runner.calls = []
				self.clock.now = 0
				self.runner.files.pop(FOLDER + "\\remove", None)
				self.runner.files[GUEST_STATUS_FILE] = status_text({SHARE_NAME: entry})
				failed_at = self.time_of_the_rollback()
				with self.assertRaises(ShareError) as caught:
					self.add()
				self.assertEqual(str(caught.exception), "Windows cannot mount the share. Windows reports: " + reported)
				self.assertLess(failed_at[0], 5)
				self.assert_rolled_back()

	def test_an_error_without_detail_is_waited_out(self):
		answers = [status_text({SHARE_NAME: entry("error")}), status_text({SHARE_NAME: entry("mounted", pid=1)})]
		self.runner.files[GUEST_STATUS_FILE] = lambda: answers.pop(0)
		self.add()
		self.assertEqual(answers, [])

	def test_the_agent_wait_gets_a_read_that_began_after_its_deadline(self):
		self.serve("Other")
		real_read = share_commands.read_mac_state

		def slow_read(paths):
			began = self.clock.now
			self.clock.now += 10
			if began >= 10 + AGENT_PICKUP_TIMEOUT_SECONDS:
				self.serve(SHARE_NAME)
			return real_read(paths)

		with mock.patch.object(share_commands, "read_mac_state", slow_read):
			self.add()
		self.assertEqual(len(load_config().shares), 1)


class RollbackTests(ShareCommandTestCase):
	def test_mount_timeout_rolls_back(self):
		self.runner.files[GUEST_STATUS_FILE] = status_text({SHARE_NAME: {"state": "waiting", "detail": "rclone exited with code 1; last log line: no route", "pid": None}})
		self.runner.files[FOLDER + "\\mount.log"] = "\ufeff" + "\r\n".join("log line {}".format(number) for number in range(30)) + "\r\n"
		with self.assertRaises(ShareError) as caught:
			self.add()
		message = str(caught.exception)
		self.assertTrue(message.startswith("Windows did not mount the share within 90 s. Windows reports: waiting, rclone exited with code 1; last log line: no route. Last lines of {}\\mount.log:\n".format(FOLDER)))
		self.assertIn("log line 10\nlog line 11", message)
		self.assertNotIn("log line 9\n", message)
		self.assertTrue(message.endswith("log line 29"))
		self.assertNotIn("\r", message)
		self.assert_rolled_back()
		self.assertGreaterEqual(self.clock.now, 90)

	def test_mount_timeout_without_a_log(self):
		self.runner.files[GUEST_STATUS_FILE] = status_text({})
		with self.assertRaises(ShareError) as caught:
			self.add()
		self.assertIn("Windows reports: unknown. Last lines of", str(caught.exception))
		self.assert_rolled_back()

	def test_agent_pickup_timeout_rolls_back(self):
		self.write_agent_state({})
		with self.assertRaises(ShareError) as caught:
			self.add()
		self.assertEqual(str(caught.exception), "the wn agent did not pick up the share within 30 s. Check wn agent status. If you updated wn, run wn agent --install so the agent runs the new code")
		self.assertNotIn(TASK_SCRIPT, self.runs())
		self.assert_rolled_back()

	def test_agent_problems_are_reported(self):
		macos_detail = "macOS does not allow wn-agent to read {}. Allow it in System Settings > Privacy & Security > Files and Folders > wn-agent".format(self.mac_folder)
		for state, detail, fails_at_once in (
			("error", "rclone exited with code 1: CRITICAL: bind: address already in use", True),
			("error", macos_detail, False),
			("starting", "192.168.64.1:47321", False),
			("waiting", "the VM network is not up", False),
		):
			with self.subTest(state=state, detail=detail):
				self.runner.calls = []
				self.clock.now = 0
				self.runner.files.pop(FOLDER + "\\remove", None)
				self.serve(SHARE_NAME, state, detail)
				with self.assertRaises(ShareError) as caught:
					self.add()
				self.assertEqual(str(caught.exception), "the wn agent did not start serving the share. It reports: {}, {}".format(state, detail))
				if fails_at_once:
					self.assertLess(self.clock.now, 5)
				self.assert_rolled_back()

	def test_task_script_failure_rolls_back(self):
		self.runner.results[TASK_SCRIPT] = script_failure(TASK_SCRIPT, "Register-ScheduledTask failed")
		with self.assertRaises(GuestError):
			self.add()
		self.assert_rolled_back()
		self.assertEqual(self.pushes()[-1], FOLDER + "\\remove")

	def test_failed_remove_push_does_not_hide_the_error(self):
		self.runner.results[TASK_SCRIPT] = script_failure(TASK_SCRIPT, "Register-ScheduledTask failed")
		self.runner.push_errors[FOLDER + "\\remove"] = GuestError("utmctl file push failed")
		with self.assertRaises(ShareError) as caught:
			self.add()
		message = str(caught.exception)
		self.assertTrue(message.startswith("task.ps1 failed in Windows with exit code 1:\nRegister-ScheduledTask failed"))
		self.assertTrue(message.endswith("\nAlso could not ask Windows to remove the share: utmctl file push failed. wn kept the share in the config. Run wn unshare Projects to finish"))
		self.assertEqual([share.name for share in load_config().shares], [SHARE_NAME])
		self.assertTrue(os.path.exists(self.paths.host_key(SHARE_NAME)))

	def test_failed_config_rollback_does_not_hide_the_error(self):
		self.runner.results[TASK_SCRIPT] = script_failure(TASK_SCRIPT, "Register-ScheduledTask failed")
		with mock.patch("wn.share_commands.update_config_file", side_effect=self.first_then_fail(update_config_file)):
			with self.assertRaises(ShareError) as caught:
				self.add()
		message = str(caught.exception)
		self.assertTrue(message.startswith("task.ps1 failed in Windows with exit code 1"))
		self.assertIn("Also could not remove share 'Projects' from the config: disk full", message)
		self.assertIn(FOLDER + "\\remove", self.runner.files)
		self.assertTrue(os.path.exists(self.paths.host_key(SHARE_NAME)))

	def first_then_fail(self, real_update):
		calls = []

		def update(values, path=None):
			calls.append(values)
			if len(calls) > 1:
				raise OSError("disk full")
			return real_update(values, path)

		return update

	def test_config_write_failure_asks_windows_to_remove_the_share(self):
		before = self.config_text()
		with mock.patch("wn.share_commands.update_config_file", side_effect=ConfigError("config is locked")):
			with self.assertRaises(ConfigError):
				self.add()
		self.assertEqual(self.config_text(), before)
		self.assertIn(FOLDER + "\\remove", self.runner.files)
		self.assertNotIn(TASK_SCRIPT, self.runs())
		self.assert_no_host_key()

	def test_rollback_of_the_only_share_removes_the_shares_setting(self):
		self.runner.results[TASK_SCRIPT] = script_failure(TASK_SCRIPT, "Register-ScheduledTask failed")
		with self.assertRaises(GuestError):
			self.add()
		self.assertNotIn("shares", json.loads(self.config_text()))

	def test_rollback_removes_the_server_log_of_the_share(self):
		os.makedirs(self.paths.logs)
		self.runner.results[TASK_SCRIPT] = script_failure(TASK_SCRIPT, "Register-ScheduledTask failed")
		self.runner.on_call = lambda call: open(self.paths.log_file(SHARE_NAME), "a").close() if call[:2] == ("run", TASK_SCRIPT) else None
		with self.assertRaises(GuestError):
			self.add()
		self.assertFalse(os.path.exists(self.paths.log_file(SHARE_NAME)))

	def drop_the_share_after_the_remove_marker(self, entry):
		"""Report ``entry`` for the share until the rollback pushes the remove marker, then no share."""
		self.runner.files[GUEST_STATUS_FILE] = lambda: status_text({} if FOLDER + "\\remove" in self.runner.files else {SHARE_NAME: entry})

	def blocked_mount(self):
		self.drop_the_share_after_the_remove_marker({"state": "blocked", "detail": VM_PATH + " exists as a local folder with files", "pid": None})

	def test_rollback_of_the_only_share_cleans_up_windows(self):
		self.blocked_mount()
		with self.assertRaises(ShareError) as caught:
			self.add()
		self.assertEqual(str(caught.exception), "Windows cannot mount the share. Windows reports: blocked, " + VM_PATH + " exists as a local folder with files")
		self.assertEqual(self.runs(), [PREPARE_SCRIPT, TASK_SCRIPT, CLEANUP_SCRIPT])
		self.assertEqual(self.output.getvalue(), "")
		self.assert_rolled_back()

	def test_failed_cleanup_after_a_rollback_does_not_hide_the_error(self):
		self.blocked_mount()
		self.runner.results[CLEANUP_SCRIPT] = script_failure(CLEANUP_SCRIPT, "Access is denied")
		with self.assertRaises(ShareError) as caught:
			self.add()
		message = str(caught.exception)
		self.assertTrue(message.startswith("Windows cannot mount the share. Windows reports: blocked"))
		self.assertTrue(message.endswith("\nAlso could not remove the wn share files and the wn-shares task from Windows: cleanup.ps1 failed in Windows with exit code 1:\nAccess is denied"))
		self.assert_rolled_back()

	def test_no_cleanup_after_a_rollback_while_other_shares_exist(self):
		other = self.make_mac_folder("Other")
		update_config_file({"shares": [Share("Other", "Windows", "mac_to_vm", other, "C:\\Other", False, FIRST_PORT).to_dict()]})
		self.blocked_mount()
		with self.assertRaises(ShareError):
			self.add()
		self.assertEqual(self.runs(), [PREPARE_SCRIPT, TASK_SCRIPT])

	def test_no_cleanup_after_a_rollback_while_windows_lists_another_share(self):
		blocked = {"state": "blocked", "detail": "blocked", "pid": None}
		self.runner.files[GUEST_STATUS_FILE] = lambda: status_text({"Old": entry("mounted", pid=1), "Stale": entry("incomplete"), **({} if FOLDER + "\\remove" in self.runner.files else {SHARE_NAME: blocked})})
		with self.assertRaises(ShareError):
			self.add()
		self.assertEqual(self.runs(), [PREPARE_SCRIPT, TASK_SCRIPT])

	def test_no_cleanup_after_a_rollback_while_windows_still_lists_the_share(self):
		self.runner.files[GUEST_STATUS_FILE] = status_text({SHARE_NAME: {"state": "blocked", "detail": "blocked", "pid": None}})
		failed_at = self.time_of_the_rollback()
		with self.assertRaises(ShareError):
			self.add()
		self.assertEqual(self.runs(), [PREPARE_SCRIPT, TASK_SCRIPT])
		self.assertLessEqual(self.clock.now - failed_at[0], share_commands.ROLLBACK_REMOVE_TIMEOUT_SECONDS + 5)

	def test_no_cleanup_when_the_wn_task_did_not_run(self):
		self.write_agent_state({})
		self.runner.files[GUEST_STATUS_FILE] = status_text({})
		with self.assertRaises(ShareError):
			self.add()
		self.assertEqual(self.runs(), [PREPARE_SCRIPT])

	def test_ctrl_c_while_windows_prepares_removes_the_empty_share_folder(self):
		def interrupt(call):
			if call[:2] == ("run", PREPARE_SCRIPT):
				raise KeyboardInterrupt

		self.runner.on_call = interrupt
		with self.assertRaises(KeyboardInterrupt):
			self.add()
		self.assertEqual(self.runs(), [PREPARE_SCRIPT, UNPREPARE_SCRIPT])
		self.assertEqual(load_config().shares, ())

	def test_a_failed_prepare_is_not_followed_by_another_guest_script(self):
		self.runner.results[PREPARE_SCRIPT] = GuestError("Windows did not confirm C:\\ProgramData\\wn\\exec within 30 s")
		with self.assertRaises(GuestError):
			self.add()
		self.assertEqual(self.runs(), [PREPARE_SCRIPT])

	def test_a_failed_folder_removal_does_not_hide_the_refusal(self):
		self.runner.results[PREPARE_SCRIPT] = prepare_result(parent_exists=False)
		self.runner.results[UNPREPARE_SCRIPT] = script_failure(UNPREPARE_SCRIPT, "Access is denied")
		with self.assertRaises(ShareError) as caught:
			self.add()
		self.assertEqual(str(caught.exception), "the folder that holds {} does not exist in Windows. Create it first\nAlso could not remove the empty share folder {} from Windows: unprepare.ps1 failed in Windows with exit code 1:\nAccess is denied".format(VM_PATH, FOLDER))

	def test_failure_before_the_share_file_leaves_no_remove_marker(self):
		self.runner.push_errors[FOLDER + "\\known_hosts"] = GuestError("utmctl file push failed")
		before = self.config_text()
		with self.assertRaises(GuestError):
			self.add()
		self.assertEqual(self.config_text(), before)
		self.assertNotIn(FOLDER + "\\remove", self.pushes())
		self.assert_no_host_key()

	def test_failure_before_the_host_key_leaves_no_host_key_of_another_share(self):
		self.new_host_key(self.paths, "Other")
		self.runner.results[PREPARE_SCRIPT] = prepare_result(vm_path="files")
		with self.assertRaises(ShareError):
			self.add()
		self.assertTrue(os.path.exists(self.paths.host_key("Other")))
		self.assert_no_host_key()


class SavedShareTestCase(ShareCommandTestCase):
	def share(self, name=SHARE_NAME, vm="Windows", mac_path=None, vm_path=VM_PATH, read_only=False, port=FIRST_PORT):
		return Share(name, vm, "mac_to_vm", mac_path or self.mac_folder, vm_path, read_only, port)

	def save(self, *shares):
		update_config_file({"shares": [share.to_dict() for share in shares]})

	def guest_reports(self, shares):
		self.runner.files[GUEST_STATUS_FILE] = status_text(shares)

	def pulls(self):
		return [call[1] for call in self.runner.calls if call[0] == "pull"]

	def remove(self, name=SHARE_NAME, discard=False, **changes):
		return self.commands(**changes).remove_share(name, discard)

	def answer_in_turn(self, *answers):
		answers = list(answers)
		self.runner.files[GUEST_STATUS_FILE] = lambda: answers.pop(0) if len(answers) > 1 else answers[0]
		return answers


class ListTests(SavedShareTestCase):
	def list_lines(self, **changes):
		self.assertIsNone(self.commands(vm_name=None, **changes).list_shares())
		return self.output.getvalue().splitlines()

	def test_no_shares(self):
		self.guest_reports({"Stale": {"state": "incomplete", "detail": "the share folder has no share.json", "pid": None}})
		self.assertEqual(self.list_lines(), ["No shares. Add one with wn share <dir-on-mac> <dir-on-vm>"])

	def test_no_shares_while_windows_cannot_be_asked(self):
		self.backend.state = "stopped"
		self.assertEqual(self.list_lines(), ["No shares. Add one with wn share <dir-on-mac> <dir-on-vm>"])
		self.assertEqual(self.runner.calls, [])

	def test_share_of_another_vm(self):
		self.save(self.share("Archive", vm="Test"))
		self.guest_reports({})
		self.assertEqual(self.list_lines(), ["Archive (Test): VM 'Test' is not in the config, so the agent does not serve this share. Run wn unshare Archive to remove it."])

	def test_shares_that_exist_only_in_windows_are_listed_after_the_others(self):
		self.save(self.share())
		self.guest_reports({
			"projects": entry("mounted", pid=1, path=VM_PATH),
			"Old": entry("mounted", pid=2, path="C:\\wn-test\\Old"),
			"NoPath": entry("waiting"),
			"Stale": {"state": "incomplete", "detail": "the share folder has no share.json", "pid": None},
		})
		self.assertEqual(self.list_lines()[1:], [
			"NoPath (Windows): exists only in Windows. The Mac has no share by this name, so this folder does not work in Windows. Run wn unshare NoPath --vm Windows to remove it from Windows.",
			"Old (Windows): exists only in Windows, at C:\\wn-test\\Old. The Mac has no share by this name, so this folder does not work in Windows. Run wn unshare Old --vm Windows to remove it from Windows.",
		])

	def test_a_share_only_in_windows_is_listed_when_the_config_has_none(self):
		self.guest_reports({"Old": entry("mounted", pid=2, path="C:\\Old")})
		self.assertEqual(self.list_lines(), [
			"Old (Windows): exists only in Windows, at C:\\Old. The Mac has no share by this name, so this folder does not work in Windows. Run wn unshare Old --vm Windows to remove it from Windows.",
		])

	def test_a_windows_only_folder_hint_quotes_a_vm_name_with_a_space(self):
		write_one_vm_config(self.home.name, "My VM")
		self.guest_reports({"Old": entry("mounted", pid=2, path="C:\\Old")})
		self.assertEqual(self.list_lines(), [
			"Old (My VM): exists only in Windows, at C:\\Old. The Mac has no share by this name, so this folder does not work in Windows. Run wn unshare Old --vm 'My VM' to remove it from Windows.",
		])

	def test_agent_not_running(self):
		self.save(self.share())
		self.assertEqual(self.list_lines(agent_running=lambda: False), [
			"Projects (Windows): Mac folder {} in Windows at {}, read and write. Mac: the agent is not running. Run wn agent start. Windows: mounted.".format(self.mac_folder, VM_PATH),
		])

	def test_agent_not_installed(self):
		self.save(self.share())
		self.assertIn("Mac: the agent is not installed. Run wn agent --install. Windows: mounted.", self.list_lines(agent_installed=lambda: False, agent_running=lambda: False)[0])

	def test_list_names_the_command_that_started_wn(self):
		self.save(self.share())
		with mock.patch("wn.invocation._command", "python3 -m wn"):
			line = self.list_lines(agent_installed=lambda: False, agent_running=lambda: False)[0]
		self.assertIn("Mac: the agent is not installed. Run python3 -m wn agent --install.", line)

	def test_serving_and_mounted(self):
		self.save(self.share(mac_path="/Users/carter/Projects", vm_path="C:\\Users\\carter\\Projects"))
		self.assertEqual(self.list_lines(), [
			"Projects (Windows): Mac folder /Users/carter/Projects in Windows at C:\\Users\\carter\\Projects, read and write. Mac: serving on port 47321. Windows: mounted.",
		])

	def test_mounted_share_with_refused_uploads_shows_the_detail(self):
		self.save(self.share(mac_path="/Users/carter/Projects", vm_path="C:\\Projects"))
		self.guest_reports({SHARE_NAME: {"state": "mounted", "detail": "1 file cannot be uploaded to the Mac: locked.txt: operation not permitted", "pid": 1, "failed": 1}})
		self.assertEqual(self.list_lines(), [
			"Projects (Windows): Mac folder /Users/carter/Projects in Windows at C:\\Projects, read and write. Mac: serving on port 47321. Windows: mounted, 1 file cannot be uploaded to the Mac: locked.txt: operation not permitted.",
		])

	def test_waiting_and_stopped_vm(self):
		self.save(self.share("Old", mac_path="/Users/carter/Old", vm_path="C:\\Old", read_only=True))
		self.serve("Old", "waiting", "the VM network is not up")
		self.backend.state = "stopped"
		self.assertEqual(self.list_lines(), [
			"Old (Windows): Mac folder /Users/carter/Old in Windows at C:\\Old, read only. Mac: waiting, the VM network is not up. Windows: unknown, the VM is stopped.",
		])
		self.assertEqual(self.runner.calls, [])

	def test_guest_agent_down(self):
		self.save(self.share())
		self.backend.ip_address = None
		self.assertTrue(self.list_lines()[0].endswith("Windows: unknown, no answer from the guest agent."))
		self.reset_output()
		self.backend.ip = mock.Mock(side_effect=UTMCtlError("utmctl ip-address failed with exit code 1"))
		self.assertTrue(self.list_lines()[0].endswith("Windows: unknown, no answer from the guest agent."))
		self.assertEqual(self.runner.calls, [])

	def test_unknown_vm(self):
		self.save(self.share())
		self.backend.status = mock.Mock(side_effect=UnknownVMError("UTM has no VM named 'Windows'. Known VMs: none"))
		self.assertTrue(self.list_lines()[0].endswith("Windows: unknown, VM 'Windows' is not in UTM."))

	def test_other_backend_error(self):
		self.save(self.share())
		self.backend.status = mock.Mock(side_effect=UTMCtlError("utmctl status timed out"))
		self.assertTrue(self.list_lines()[0].endswith("Windows: unknown, utmctl status timed out."))

	def test_guest_status_missing_or_unparsable(self):
		self.save(self.share())
		for answer in (None, "{"):
			with self.subTest(answer=answer):
				self.reset_output()
				self.runner.files[GUEST_STATUS_FILE] = answer
				self.assertTrue(self.list_lines()[0].endswith("Windows: unknown, Windows has no share status yet."))

	def test_missing_entries(self):
		self.save(self.share())
		os.remove(self.paths.state_file)
		self.guest_reports({})
		self.assertTrue(self.list_lines()[0].endswith("Mac: no state yet. Windows: not set up."))

	def test_windows_state_with_detail(self):
		self.save(self.share())
		self.guest_reports({SHARE_NAME: {"state": "blocked", "detail": "C:\\Users\\c\\Projects exists as a local folder with files", "pid": None}})
		self.assertTrue(self.list_lines()[0].endswith("Windows: blocked, C:\\Users\\c\\Projects exists as a local folder with files."))

	def test_windows_entry_with_another_letter_case(self):
		self.save(self.share())
		self.guest_reports({"projects": entry("mounted", pid=1)})
		self.assertTrue(self.list_lines()[0].endswith("Windows: mounted."))

	def test_list_does_not_take_the_lock(self):
		self.save(self.share())
		self.hold_lock()
		self.assertTrue(self.list_lines()[0].endswith("Windows: mounted."))

	def test_incomplete_and_error_states_are_shown_as_they_are(self):
		other = self.make_mac_folder("Other")
		self.save(self.share(), self.share("Other", mac_path=other, vm_path="C:\\Other", port=FIRST_PORT + 1))
		self.guest_reports({SHARE_NAME: {"state": "incomplete", "detail": "the share folder has no share.json", "pid": None}, "Other": {"state": "error", "detail": "Access is denied", "pid": None}})
		lines = self.list_lines()
		self.assertTrue(lines[0].endswith("Windows: incomplete, the share folder has no share.json."))
		self.assertTrue(lines[1].endswith("Windows: error, Access is denied."))

	def test_read_only_wording(self):
		self.save(self.share(read_only=True))
		self.assertIn(", read only. Mac:", self.list_lines()[0])

	def test_list_pulls_the_guest_status_once(self):
		other = self.make_mac_folder("Other")
		self.save(self.share(), self.share("Other", mac_path=other, vm_path="C:\\Other", port=FIRST_PORT + 1), self.share("Archive", vm="Test", mac_path="/Archive", vm_path="C:\\Archive", port=FIRST_PORT + 2))
		self.write_agent_state({SHARE_NAME: entry("serving", pid=1), "Other": {"state": "error", "detail": "cannot start rclone", "pid": None}})
		self.guest_reports({SHARE_NAME: entry("mounted", pid=2), "Other": entry("starting", pid=3)})
		self.assertEqual(self.list_lines(), [
			"Projects (Windows): Mac folder {} in Windows at {}, read and write. Mac: serving on port {}. Windows: mounted.".format(self.mac_folder, VM_PATH, FIRST_PORT),
			"Other (Windows): Mac folder {} in Windows at C:\\Other, read and write. Mac: error, cannot start rclone. Windows: starting.".format(other),
			"Archive (Test): VM 'Test' is not in the config, so the agent does not serve this share. Run wn unshare Archive to remove it.",
		])
		self.assertEqual(self.pulls(), [GUEST_STATUS_FILE])


class RemoveTests(SavedShareTestCase):
	def setUp(self):
		super().setUp()
		os.makedirs(self.paths.logs)
		with open(self.paths.log_file(SHARE_NAME), "w") as handle:
			handle.write("rclone log\n")
		self.new_host_key(self.paths, SHARE_NAME)

	def assert_refused_with_everything_kept(self, message, name=SHARE_NAME):
		before = self.config_text()
		with self.assertRaises(ShareError) as caught:
			self.remove(name)
		self.assertEqual(str(caught.exception), message)
		self.assertEqual(self.config_text(), before)
		self.assertTrue(os.path.exists(self.paths.log_file(SHARE_NAME)))
		self.assertTrue(os.path.exists(self.paths.host_key(SHARE_NAME)))
		self.assertNotIn(CLEANUP_SCRIPT, self.runs())

	def test_unknown_name_lists_the_names(self):
		other = self.make_mac_folder("Other")
		self.save(self.share(), self.share("Other", mac_path=other, vm_path="C:\\Other", port=FIRST_PORT + 1))
		self.guest_reports({SHARE_NAME: entry("mounted", pid=1), "Stale": entry("incomplete")})
		self.assert_refused_with_everything_kept("no share named 'Missing'. Shares: Projects, Other", "Missing")
		self.save()
		self.assert_refused_with_everything_kept("no share named 'Missing'. There are no shares", "Missing")
		self.assert_refused_with_everything_kept("no share named 'Stale'. There are no shares", "Stale")
		self.assertEqual(self.pushes(), [])
		self.assertEqual(self.runs(), [])

	def test_unknown_name_while_windows_cannot_be_asked(self):
		self.backend.state = "stopped"
		self.assert_refused_with_everything_kept("no share named 'Missing'. There are no shares", "Missing")
		self.assertEqual(self.runner.calls, [])

	def test_name_ignores_case(self):
		self.save(self.share())
		self.guest_reports({})
		self.remove("projects")
		self.assertEqual(self.pushes(), [FOLDER + "\\remove"])
		self.assertEqual(load_config().shares, ())

	def test_share_of_another_vm_is_refused(self):
		self.save(self.share(vm="Test"))
		self.assert_refused_with_everything_kept("share 'Projects' belongs to VM 'Test', not 'Windows'")
		self.assertEqual(self.runner.calls, [])

	def test_unknown_vm_removes_only_the_mac_side(self):
		self.save(self.share())
		self.backend.status = mock.Mock(side_effect=UnknownVMError("UTM has no VM named 'Windows'. Known VMs: none"))
		self.assertIsNone(self.remove())
		self.assertEqual(load_config().shares, ())
		self.assertFalse(os.path.exists(self.paths.log_file(SHARE_NAME)))
		self.assert_no_host_key()
		self.assertEqual(self.output.getvalue(), "VM 'Windows' no longer exists in UTM, so only the Mac side was removed\n")
		self.assertEqual(self.runner.calls, [])

	def test_unknown_vm_without_a_log_file(self):
		self.save(self.share())
		os.remove(self.paths.log_file(SHARE_NAME))
		self.backend.status = mock.Mock(side_effect=UnknownVMError("UTM has no VM named 'Windows'. Known VMs: none"))
		self.remove()
		self.assertEqual(load_config().shares, ())

	def test_stopped_vm_keeps_everything(self):
		self.save(self.share())
		self.backend.state = "stopped"
		self.assert_refused_with_everything_kept("VM 'Windows' is stopped. Start it with wn start and run wn unshare again, so wn can remove the share from Windows too")
		self.assertEqual(self.runner.calls, [])

	def test_guest_agent_down_keeps_everything(self):
		self.save(self.share())
		self.backend.ip_address = None
		self.assert_refused_with_everything_kept("Windows is still starting (no answer from the guest agent). Try again in a minute. If this keeps happening, install the UTM guest tools in Windows")
		self.assertEqual(self.runner.calls, [])

	def test_removes_after_windows_drops_the_share(self):
		self.save(self.share())
		removing = {SHARE_NAME: {"state": "removing", "detail": "waiting for rclone to report its uploads", "pid": 5678}}
		self.answer_in_turn(status_text({SHARE_NAME: entry("mounted", pid=5678)}), status_text(removing), status_text(removing), status_text({}))
		configs = []
		self.runner.on_call = lambda call: configs.append(tuple(share.name for share in load_config().shares)) if call[0] == "pull" else None
		self.assertIsNone(self.remove())
		self.assertEqual(self.pushes(), [FOLDER + "\\remove"])
		self.assertEqual(self.runner.files[FOLDER + "\\remove"], "")
		self.assertEqual(len(self.pulls()), 4)
		self.assertEqual(configs, [(SHARE_NAME,)] * 4)
		self.assertEqual(load_config().shares, ())
		self.assertFalse(os.path.exists(self.paths.log_file(SHARE_NAME)))
		self.assert_no_host_key()
		self.assertEqual(self.runs(), [TASK_SCRIPT, CLEANUP_SCRIPT])
		self.assertEqual(self.params_of(TASK_SCRIPT), {"restart": False})
		self.assertEqual([call[:2] for call in self.runner.calls[:3]], [("push", FOLDER + "\\remove"), ("run", TASK_SCRIPT), ("pull", GUEST_STATUS_FILE)])
		self.assertEqual(self.output.getvalue().splitlines(), [
			"Waiting for Windows to finish its uploads to the Mac (waiting for rclone to report its uploads). Press Ctrl+C to stop waiting. If you stop, Windows still removes the share after its uploads. Run wn unshare Projects again to remove it from the Mac.",
			"Removed Projects. {} is gone from Windows. The files stay in {} on the Mac.".format(VM_PATH, self.mac_folder),
			"Removed the wn share files and the wn-shares task from Windows. WinFsp stays installed. To remove it, open Settings > Apps in Windows.",
		])

	def test_missing_or_half_written_status_is_not_gone(self):
		self.save(self.share())
		answers = self.answer_in_turn(None, "", "{\"updated\": \"2026", "\ufeff" + status_text({SHARE_NAME: entry("removing", pid=1)}), status_text({}))
		self.remove()
		self.assertEqual(len(self.pulls()), 5)
		self.assertEqual(answers, [status_text({})])
		self.assertEqual(load_config().shares, ())

	def test_unparsable_status_never_counts_as_gone(self):
		self.save(self.share())
		self.runner.files[GUEST_STATUS_FILE] = "{"
		self.assert_refused_with_everything_kept("Windows did not remove the share within 180 s. Windows reports: unknown. Run wn unshare Projects again later")
		self.assertGreaterEqual(self.clock.now, 180)

	def test_other_state_at_the_timeout_raises(self):
		self.save(self.share())
		self.assert_refused_with_everything_kept("Windows did not remove the share within 180 s. Windows reports: mounted. Run wn unshare Projects again later")

	def test_pending_uploads_wait_without_a_time_limit(self):
		self.save(self.share())
		pending = {SHARE_NAME: {"state": "removing", "detail": "3 files to upload to the Mac", "pid": 1, "pending": 3}}
		self.runner.files[GUEST_STATUS_FILE] = lambda: status_text({}) if self.clock.now >= 600 else status_text(pending, str(self.clock.now))
		configs = []
		self.runner.on_call = lambda call: configs.append(len(load_config().shares)) if call[0] == "pull" else None
		self.assertIsNone(self.remove())
		self.assertGreaterEqual(self.clock.now, 600)
		self.assertEqual(set(configs), {1})
		self.assertEqual(load_config().shares, ())
		lines = self.output.getvalue().splitlines()
		progress = "Waiting for Windows to upload 3 files to the Mac. Press Ctrl+C to stop waiting. If you stop, Windows still removes the share after its uploads. Run wn unshare Projects again to remove it from the Mac."
		self.assertEqual(lines.count(progress), 600 // REMOVE_PROGRESS_SECONDS)
		self.assertEqual(lines[0], progress)

	def test_removing_without_a_count_waits_without_a_time_limit(self):
		self.save(self.share())
		removing = {SHARE_NAME: entry("removing", pid=1)}
		self.runner.files[GUEST_STATUS_FILE] = lambda: status_text({}) if self.clock.now >= 600 else status_text(removing, str(self.clock.now))
		self.assertIsNone(self.remove())
		self.assertGreaterEqual(self.clock.now, 600)
		self.assertEqual(load_config().shares, ())
		self.assertIn("Waiting for Windows to finish its uploads to the Mac. Press Ctrl+C to stop waiting.", self.output.getvalue())

	def test_one_pending_file_is_singular(self):
		self.save(self.share())
		pending = {SHARE_NAME: entry("removing", pid=1, pending=1)}
		self.answer_in_turn(status_text(pending), status_text({}))
		self.remove()
		self.assertTrue(self.output.getvalue().startswith("Waiting for Windows to upload 1 file to the Mac. "))

	def test_stale_removing_status_reaches_the_time_limit(self):
		self.save(self.share())
		self.guest_reports({SHARE_NAME: {"state": "removing", "detail": "3 files to upload to the Mac", "pid": 1, "pending": 3}})
		self.assert_refused_with_everything_kept("Windows did not remove the share within 180 s. Windows reports: removing, 3 files to upload to the Mac. Run wn unshare Projects again later")
		self.assertGreaterEqual(self.clock.now, 180)
		self.assertLess(self.clock.now, 200)

	def test_blocked_share_that_windows_cannot_remove_stops_at_once(self):
		self.save(self.share())
		detail = "C:\\Projects exists as a local folder with files. Move them out and delete the folder"
		before_request = {SHARE_NAME: {"state": "blocked", "detail": detail, "pid": None}}
		after_request = {SHARE_NAME: {"state": "blocked", "detail": detail, "pid": None, "remove_requested": True}}
		self.answer_in_turn(status_text(before_request), status_text(after_request))
		self.assert_refused_with_everything_kept("Windows cannot remove the share: {}. Windows must mount the share once more to upload the files in its cache to the Mac. Fix that, then run wn unshare Projects again".format(detail))
		self.assertEqual(len(self.pulls()), 2)
		self.assertLess(self.clock.now, REMOVE_PROGRESS_SECONDS)

	def test_uploads_that_the_mac_refuses_stop_the_wait(self):
		self.save(self.share())
		detail = "2 files to upload to the Mac. 2 files cannot be uploaded to the Mac: locked.txt: operation not permitted"
		refused = {SHARE_NAME: {"state": "removing", "detail": detail, "pid": 1, "failed": 2, "to_upload": 2}}
		self.answer_in_turn(status_text({SHARE_NAME: entry("mounted", pid=1)}), status_text(refused))
		self.assert_refused_with_everything_kept("Windows cannot upload some files to the Mac, so wn did not remove the share. Windows reports: {}. Fix the cause on the Mac (a locked file, permissions, or a full disk), then run wn unshare Projects again. Windows keeps the files and uploads them when it can, which can take a few minutes after the fix".format(detail))
		self.assertEqual(len(self.pulls()), 2)
		self.assertNotIn("Waiting", self.output.getvalue())

	def test_other_uploads_next_to_refused_ones_keep_the_wait(self):
		self.save(self.share())
		waiting = {SHARE_NAME: {"state": "removing", "detail": "3 files to upload to the Mac. 1 file cannot be uploaded to the Mac: locked.txt: operation not permitted", "pid": 1, "failed": 1, "to_upload": 3}}
		self.answer_in_turn(status_text(waiting), status_text({}))
		self.assertIsNone(self.remove())
		self.assertEqual(load_config().shares, ())
		self.assertIn("Waiting for Windows to finish its uploads to the Mac (3 files to upload", self.output.getvalue())

	def test_blocked_status_from_before_the_remove_request_waits(self):
		self.save(self.share())
		self.answer_in_turn(status_text({SHARE_NAME: {"state": "blocked", "detail": "C:\\Projects is a link or mount point", "pid": None}}), status_text({}))
		self.assertIsNone(self.remove())
		self.assertEqual(load_config().shares, ())

	def test_status_entry_with_another_letter_case_is_not_gone(self):
		self.save(self.share())
		self.guest_reports({"projects": entry("mounted", pid=1)})
		self.assert_refused_with_everything_kept("Windows did not remove the share within 180 s. Windows reports: mounted. Run wn unshare Projects again later")

	def test_failed_push_with_an_entry_in_another_letter_case_keeps_everything(self):
		self.save(self.share())
		self.runner.push_errors[FOLDER + "\\remove"] = UTMCtlError("utmctl file failed with exit code 1: Error: cannot open file")
		self.guest_reports({"projects": entry("mounted", pid=1)})
		before = self.config_text()
		with self.assertRaises(UTMCtlError):
			self.remove()
		self.assertEqual(self.config_text(), before)

	def test_agent_not_running_is_refused_before_guest_changes(self):
		self.save(self.share())
		before = self.config_text()
		with self.assertRaises(ShareError) as caught:
			self.remove(agent_running=lambda: False)
		self.assertEqual(str(caught.exception), "the wn agent is not running, so Windows cannot upload its last changes to the Mac. Run wn agent start, then run wn unshare Projects again")
		self.assertEqual(self.config_text(), before)
		self.assertEqual(self.runner.calls, [])

	def test_agent_not_installed_is_refused_with_the_install_command(self):
		self.save(self.share())
		before = self.config_text()
		with self.assertRaises(ShareError) as caught:
			self.remove(agent_installed=lambda: False, agent_running=lambda: False)
		self.assertEqual(str(caught.exception), "the wn agent is not installed, so Windows cannot upload its last changes to the Mac. Run wn agent --install, then run wn unshare Projects again")
		self.assertEqual(self.config_text(), before)
		self.assertEqual(self.runner.calls, [])

	def test_second_command_at_the_same_time_is_refused(self):
		self.save(self.share())
		self.hold_lock()
		self.assert_refused_with_everything_kept("another wn share or wn unshare command is running. Wait for it to finish, then try again")
		self.assertEqual(self.runner.calls, [])

	def test_ctrl_c_while_waiting_keeps_the_mac_side(self):
		self.save(self.share())
		self.guest_reports({SHARE_NAME: {"state": "removing", "detail": "3 files to upload to the Mac", "pid": 1, "pending": 3}})
		before = self.config_text()

		def interrupt(seconds):
			raise KeyboardInterrupt

		with self.assertRaises(KeyboardInterrupt):
			self.remove(sleep=interrupt)
		self.assertEqual(self.config_text(), before)
		self.assertTrue(os.path.exists(self.paths.log_file(SHARE_NAME)))

	def test_share_already_gone_from_windows(self):
		self.save(self.share())
		self.runner.push_errors[FOLDER + "\\remove"] = UTMCtlError("utmctl file failed with exit code 1: Error: cannot open file")
		self.guest_reports({})
		self.remove()
		self.assertEqual(load_config().shares, ())

	def test_failed_push_with_no_good_status_keeps_everything(self):
		self.save(self.share())
		self.runner.push_errors[FOLDER + "\\remove"] = UTMCtlError("utmctl file failed with exit code 1: Error: cannot open file")
		for answer in (None, "{", status_text({SHARE_NAME: entry("mounted", pid=1)})):
			with self.subTest(answer=answer):
				self.runner.files[GUEST_STATUS_FILE] = answer
				before = self.config_text()
				with self.assertRaises(UTMCtlError):
					self.remove()
				self.assertEqual(self.config_text(), before)

	def test_the_last_unshare_removes_the_shares_setting(self):
		other = self.make_mac_folder("Other")
		update_vm_settings("Windows", {"battery_sync": False})
		self.save(self.share(), self.share("Other", mac_path=other, vm_path="C:\\Other", port=FIRST_PORT + 1))
		self.guest_reports({})
		self.remove()
		self.assertEqual([item["name"] for item in json.loads(self.config_text())["shares"]], ["Other"])
		self.remove("Other")
		self.assertEqual(json.loads(self.config_text()), {"default_vm": "Windows", "vms": {"Windows": {"battery_sync": False}}})

	def test_cleanup_runs_only_after_the_last_share(self):
		other = self.make_mac_folder("Other")
		self.save(self.share(), self.share("Other", mac_path=other, vm_path="C:\\Other", port=FIRST_PORT + 1), self.share("Archive", vm="Test", mac_path="/Archive", vm_path="C:\\Archive", port=FIRST_PORT + 2))
		self.guest_reports({})
		self.remove()
		self.assertEqual(self.runs(), [TASK_SCRIPT])
		self.assertEqual([share.name for share in load_config().shares], ["Other", "Archive"])
		self.remove("Other")
		self.assertEqual(self.runs(), [TASK_SCRIPT, TASK_SCRIPT, CLEANUP_SCRIPT])
		self.assertEqual([share.name for share in load_config().shares], ["Archive"])


	def test_discard_is_refused_for_a_share_on_the_mac(self):
		self.save(self.share())
		before = self.config_text()
		with self.assertRaises(ShareError) as caught:
			self.remove(discard=True)
		self.assertEqual(str(caught.exception), "--discard only applies to a share that exists only in Windows. Projects is shared from the Mac, so run wn unshare Projects without --discard")
		self.assertEqual(self.config_text(), before)
		self.assertEqual(self.runner.calls, [])

	def test_error_entry_is_not_gone(self):
		self.save(self.share())
		self.guest_reports({SHARE_NAME: {"state": "error", "detail": "could not delete " + FOLDER, "pid": None}})
		self.assert_refused_with_everything_kept("Windows did not remove the share within 180 s. Windows reports: error, could not delete {}. Run wn unshare Projects again later".format(FOLDER))

	def test_cleanup_ignores_incomplete_folders(self):
		self.save(self.share())
		self.guest_reports({"Stale": {"state": "incomplete", "detail": "the share folder has no share.json", "pid": None}})
		self.remove()
		self.assertEqual(self.runs(), [TASK_SCRIPT, CLEANUP_SCRIPT])
		self.assertTrue(self.output.getvalue().splitlines()[-1].startswith("Removed the wn share files"))

	def test_refused_cleanup_keeps_the_guest_files_and_says_why(self):
		self.save(self.share())
		self.guest_reports({})
		self.runner.results[CLEANUP_SCRIPT] = {"cleaned": False, "shares_with_cache": ["Old", "Stale"]}
		self.assertIsNone(self.remove())
		self.assertEqual(load_config().shares, ())
		self.assertEqual(self.output.getvalue().splitlines()[1:], [
			"Windows still has files to upload to the Mac in Old, Stale, so wn kept its share files and the wn-shares task in Windows.",
		])

	def test_cleanup_waits_while_windows_lists_other_shares(self):
		self.save(self.share())
		self.guest_reports({"Leftover": entry("removing", pid=1), "Stale": entry("incomplete")})
		self.remove()
		self.assertEqual(load_config().shares, ())
		self.assertEqual(self.runs(), [TASK_SCRIPT])
		self.assertEqual(self.output.getvalue().splitlines()[-1], "Windows still lists other wn shares (Leftover), so wn kept its share files and the wn-shares task in Windows.")


class WindowsOnlyRemoveTests(SavedShareTestCase):
	OLD_FOLDER = "C:\\ProgramData\\wn\\shares\\Old"

	def old_entry(self, **changes):
		entry = {"state": "mounted", "detail": "", "pid": 1, "path": "C:\\wn-test\\Old"}
		entry.update(changes)
		return entry

	def test_a_share_only_in_windows_is_removed_from_windows(self):
		self.answer_in_turn(status_text({"Old": self.old_entry()}), status_text({"Old": self.old_entry(state="removing", detail="")}), status_text({}))
		self.new_host_key(self.paths, "Old")
		os.makedirs(self.paths.logs)
		open(self.paths.log_file("Old"), "w").close()
		before = self.config_text()
		self.assertIsNone(self.remove("old"))
		self.assert_no_host_key("Old")
		self.assertFalse(os.path.exists(self.paths.log_file("Old")))
		self.assertEqual(self.pushes(), [self.OLD_FOLDER + "\\orphan", self.OLD_FOLDER + "\\remove"])
		self.assertEqual(self.runs(), [TASK_SCRIPT, CLEANUP_SCRIPT])
		self.assertEqual(self.params_of(TASK_SCRIPT), {"restart": False})
		self.assertEqual(self.config_text(), before)
		self.assertEqual(self.output.getvalue().splitlines(), [
			"Removed Old from Windows. C:\\wn-test\\Old is gone from Windows.",
			"Removed the wn share files and the wn-shares task from Windows. WinFsp stays installed. To remove it, open Settings > Apps in Windows.",
		])

	def test_a_share_only_in_windows_next_to_a_healthy_share_keeps_the_task(self):
		self.save(self.share())
		self.answer_in_turn(status_text({SHARE_NAME: entry("mounted", pid=2), "Old": self.old_entry()}), status_text({SHARE_NAME: entry("mounted", pid=2)}))
		before = self.config_text()
		self.remove("Old")
		self.assertEqual(self.pushes(), [self.OLD_FOLDER + "\\orphan", self.OLD_FOLDER + "\\remove"])
		self.assertEqual(self.runs(), [TASK_SCRIPT])
		self.assertEqual(self.config_text(), before)
		self.assertEqual(self.output.getvalue().splitlines(), ["Removed Old from Windows. C:\\wn-test\\Old is gone from Windows."])

	def test_files_that_never_reached_the_mac_stop_the_removal(self):
		self.answer_in_turn(status_text({"Old": self.old_entry()}), status_text({"Old": self.old_entry(state="removing", detail="2 files in the cache never reached the Mac", unsaved=2)}))
		self.new_host_key(self.paths, "Old")
		with self.assertRaises(ShareError) as caught:
			self.remove("Old")
		self.assertTrue(os.path.exists(self.paths.host_key("Old")))
		self.assertEqual(str(caught.exception), "Windows has 2 files in the cache of share Old that never reached the Mac. The Mac has no share named Old, so these files cannot be uploaded, and wn did not remove the share. To keep them, copy them in Windows as an administrator from C:\\ProgramData\\wn\\shares\\Old\\cache\\vfs\\share. Then run wn unshare Old --discard, which removes the share and deletes these files from Windows.")
		self.assertNotIn(CLEANUP_SCRIPT, self.runs())
		self.assertLess(self.clock.now, REMOVE_PROGRESS_SECONDS)

	def test_one_file_that_never_reached_the_mac_is_singular(self):
		self.guest_reports({"Old": self.old_entry(state="removing", unsaved=1)})
		with self.assertRaises(ShareError) as caught:
			self.remove("Old")
		self.assertTrue(str(caught.exception).startswith("Windows has 1 file in the cache of share Old that never reached the Mac."))

	def test_discard_removes_the_share_and_ignores_an_older_count(self):
		self.answer_in_turn(status_text({"Old": self.old_entry(state="removing", unsaved=2)}), status_text({}))
		self.remove("Old", discard=True)
		self.assertEqual(self.pushes(), [self.OLD_FOLDER + "\\discard", self.OLD_FOLDER + "\\orphan", self.OLD_FOLDER + "\\remove"])
		self.assertEqual(self.runs(), [TASK_SCRIPT, CLEANUP_SCRIPT])

	def test_hints_for_a_share_only_in_windows_name_a_vm_that_is_not_the_default(self):
		update_config_file({"default_vm": "Home", "vms": {"Home": {}, "Windows": {}}})
		self.guest_reports({"Old": self.old_entry(state="removing", unsaved=2)})
		with self.assertRaises(ShareError) as caught:
			self.remove("Old")
		self.assertTrue(str(caught.exception).endswith("Then run wn unshare Old --vm Windows --discard, which removes the share and deletes these files from Windows."))

	def test_a_share_only_in_windows_without_a_path(self):
		self.answer_in_turn(status_text({"Old": entry("waiting")}), status_text({}))
		self.remove("Old")
		self.assertEqual(self.output.getvalue().splitlines()[0], "Removed Old from Windows.")


class TwoVMShareTests(SavedShareTestCase):
	def setUp(self):
		super().setUp()
		update_vm_settings("Work", {})
		with open(self.paths.client_key("Work"), "w") as handle:
			handle.write(CLIENT_KEY_TEXT)
		self.work = FakeBackend(name="Work")
		self.work_runner = FakeRunner()
		self.work_runner.files[GUEST_STATUS_FILE] = status_text({SHARE_NAME: entry("mounted", pid=5678)})
		self.backends = {"Windows": self.backend, "Work": self.work}

	def commands(self, vm_name="Windows", **changes):
		return super().commands(vm_name, self.backends.__getitem__, runner_factory=lambda backend: self.work_runner if backend is self.work else self.runner, **changes)

	def test_stopped_vm_that_is_not_the_default_is_named_in_the_share_hint(self):
		self.work.state = "stopped"
		with self.assertRaises(ShareError) as caught:
			self.commands(vm_name="Work").add_share(self.mac_folder, VM_PATH)
		self.assertEqual(str(caught.exception), "VM 'Work' is stopped. Run wn start Work, wait until Windows has started, then run wn share again")

	def test_stopped_vm_that_is_not_the_default_is_named_in_the_unshare_hint(self):
		self.save(self.share(vm="Work"))
		self.work.state = "stopped"
		with self.assertRaises(ShareError) as caught:
			self.commands(vm_name=None).remove_share(SHARE_NAME)
		self.assertEqual(str(caught.exception), "VM 'Work' is stopped. Start it with wn start Work and run wn unshare again, so wn can remove the share from Windows too")

	def test_share_pushes_the_key_of_its_own_vm(self):
		with open(self.paths.client_key("Work"), "w") as handle:
			handle.write("work key\n")
		keyed = []
		self.commands(vm_name="Work", ensure_key=lambda paths, vm_name: keyed.append(vm_name)).add_share(self.mac_folder, VM_PATH)
		self.assertEqual(keyed, ["Work"])
		self.assertEqual(self.work_runner.files[GUEST_CLIENT_KEY], "work key\n")

	def test_share_goes_to_the_named_vm(self):
		self.commands(vm_name="Work").add_share(self.mac_folder, VM_PATH)
		self.assertEqual([share.vm for share in load_config().shares], ["Work"])
		self.assertEqual(self.work_runner.calls[0][:2], ("run", PREPARE_SCRIPT))
		self.assertEqual(self.runner.calls, [])

	def test_list_shows_the_shares_of_every_vm(self):
		other = self.make_mac_folder("Other")
		self.save(self.share(), self.share("Other", vm="Work", mac_path=other, vm_path="C:\\Other", port=FIRST_PORT + 1))
		self.guest_reports({SHARE_NAME: entry("mounted", pid=1)})
		self.work_runner.files[GUEST_STATUS_FILE] = status_text({"Other": entry("mounted", pid=2)})
		self.commands(vm_name=None).list_shares()
		lines = self.output.getvalue().splitlines()
		self.assertTrue(lines[0].startswith("Projects (Windows): Mac folder"))
		self.assertTrue(lines[1].startswith("Other (Work): Mac folder"))
		self.assertEqual(len(lines), 2)

	def test_list_with_a_vm_shows_only_that_vm(self):
		other = self.make_mac_folder("Other")
		self.save(self.share(), self.share("Other", vm="Work", mac_path=other, vm_path="C:\\Other", port=FIRST_PORT + 1))
		self.work_runner.files[GUEST_STATUS_FILE] = status_text({"Other": entry("mounted", pid=2)})
		self.commands(vm_name="Work").list_shares()
		self.assertEqual([line.split(":")[0] for line in self.output.getvalue().splitlines()], ["Other (Work)"])
		self.assertEqual(self.runner.calls, [])

	def test_unshare_uses_the_vm_of_the_share(self):
		self.save(self.share(vm="Work"))
		self.work_runner.files[GUEST_STATUS_FILE] = status_text({})
		self.commands(vm_name=None).remove_share(SHARE_NAME)
		self.assertIn(("push", FOLDER + "\\remove"), self.work_runner.calls)
		self.assertEqual(self.runner.calls, [])
		self.assertEqual(load_config().shares, ())

	def test_unshare_with_another_vm_is_refused(self):
		self.save(self.share(vm="Work"))
		with self.assertRaises(ShareError) as caught:
			self.commands(vm_name="Windows").remove_share(SHARE_NAME)
		self.assertEqual(str(caught.exception), "share 'Projects' belongs to VM 'Work', not 'Windows'")

	def test_a_windows_only_folder_on_the_second_vm(self):
		self.guest_reports({})
		self.work_runner.files[GUEST_STATUS_FILE] = status_text({"Old": entry("mounted", pid=2, path="C:\\Old")})
		self.commands(vm_name=None).list_shares()
		self.assertEqual(self.output.getvalue().splitlines(), [
			"Old (Work): exists only in Windows, at C:\\Old. The Mac has no share by this name, so this folder does not work in Windows. Run wn unshare Old --vm Work to remove it from Windows.",
		])

	def test_list_with_one_vm_stopped(self):
		other = self.make_mac_folder("Other")
		self.save(self.share(), self.share("Other", vm="Work", mac_path=other, vm_path="C:\\Other", port=FIRST_PORT + 1))
		self.guest_reports({SHARE_NAME: entry("mounted", pid=1)})
		self.work.state = "stopped"
		self.assertIsNone(self.commands(vm_name=None).list_shares())
		lines = self.output.getvalue().splitlines()
		self.assertEqual(len(lines), 2)
		self.assertTrue(lines[0].endswith("Windows: mounted."))
		self.assertTrue(lines[1].startswith("Other (Work): Mac folder"))
		self.assertTrue(lines[1].endswith("Windows: unknown, the VM is stopped."))
		self.assertEqual(self.work_runner.calls, [])

	def test_windows_only_unshare_needs_a_vm_without_a_default(self):
		update_config_file({"default_vm": REMOVE_SETTING})
		self.guest_reports({"Old": entry("mounted", pid=2)})
		with self.assertRaises(VMResolutionError) as caught:
			self.commands(vm_name=None).remove_share("Old")
		self.assertEqual(str(caught.exception), "more than one VM and no default. Name one, such as wn unshare --vm Windows, or set a default with wn default NAME. VMs: Windows, Work")
		self.assertEqual(self.runner.calls, [])
		self.assertEqual(self.work_runner.calls, [])


if __name__ == "__main__":
	unittest.main()
