import io
import json
import os
import shutil
import signal
import socket
import stat
import subprocess
import tempfile
import threading
import time
import unittest
from unittest import mock

from fakes import FakeClock, share_item, write_config, write_one_vm_config
from wn import share_sftp
from wn.downloads import RCLONE_MAC_BINARY, RCLONE_WINDOWS_BINARY, ShareTools
from wn.share_sftp import (
	COMMON_SCRIPT,
	PREPARE_SCRIPT,
	SHARE_PROTOCOL_VERSION,
	SftpServerSupervisor,
	SharePaths,
	can_bind,
	ensure_vm_key,
	guest_script_bytes,
	host_address_present,
	can_connect,
	check_folder,
	install_binaries,
	last_log_line,
	new_host_key,
	load_guest_script,
	public_host_key,
	read_mac_state,
	remove_host_key,
	remove_old_client_key,
	render_known_hosts,
	render_rclone_conf,
	render_share_json,
	server_command,
	share_paths,
)
from wn.shares import Share, ShareError

FORBIDDEN_FLAGS = ("--pass", "--links", "-L", "--rc", "--sftp-chunk-size")
PORT = 47321
LOOPBACK = "127.0.0.1"
DOCUMENTATION_ADDRESS = "192.0.2.1"
HOST_KEY_TEXT = "ssh-ed25519 AAAAkey"
OPEN_UMASK = 0o000
KEYGEN_DELAY_SECONDS = 0.05


def assert_safe_rclone_arguments(test, arguments):
	for flag in FORBIDDEN_FLAGS:
		test.assertFalse(any(argument == flag or argument.startswith(flag + "=") for argument in arguments), flag)
	for index, argument in enumerate(arguments):
		test.assertFalse(argument.startswith("--vfs-write-back=0"))
		if argument == "--vfs-write-back":
			test.assertNotEqual(arguments[index + 1], "0s")


def make_share(read_only=False, vm_path="C:\\Users\\c\\Projects"):
	return Share("Projects", "Windows", "mac_to_vm", "/Users/c/Projects", vm_path, read_only, PORT)


def file_mode(path):
	return stat.S_IMODE(os.stat(path).st_mode)


class FakeKeygen:
	"""Acts like ssh-keygen. Like the real one with no input, it refuses to overwrite a key that exists."""

	def __init__(self, returncode=0, stderr="", delay=0):
		self.calls = []
		self.stdins = []
		self.returncode = returncode
		self.stderr = stderr
		self.delay = delay

	def __call__(self, argv, capture_output, text, stdin):
		self.calls.append(argv)
		self.stdins.append(stdin)
		if self.returncode == 0 and "-y" in argv:
			return subprocess.CompletedProcess(argv, 0, "ssh-ed25519 AAAA wn-share\n", "")
		if self.returncode == 0:
			key_path = argv[argv.index("-f") + 1]
			if os.path.exists(key_path):
				return subprocess.CompletedProcess(argv, 1, "", key_path + " already exists.")
			time.sleep(self.delay)
			with open(key_path, "w") as handle:
				handle.write("private {}\n".format(len(self.calls)))
			with open(key_path + ".pub", "w") as handle:
				handle.write("ssh-ed25519 AAAA{} wn-share\n".format(len(self.calls)))
		return subprocess.CompletedProcess(argv, self.returncode, "", self.stderr)


class SharePathsTestCase(unittest.TestCase):
	def setUp(self):
		self.home = tempfile.TemporaryDirectory()
		self.addCleanup(self.home.cleanup)
		patcher = mock.patch.dict(os.environ, {"HOME": self.home.name})
		patcher.start()
		self.addCleanup(patcher.stop)
		self.root = os.path.join(self.home.name, "shares")
		self.logs = os.path.join(self.home.name, "Logs")
		self.paths = SharePaths(self.root, self.logs)


class ServerCommandTest(SharePathsTestCase):
	def test_server_command(self):
		self.assertEqual(server_command(make_share(), self.paths), [
			os.path.join(self.root, "bin", "rclone"), "serve", "sftp", "/Users/c/Projects",
			"--config", "",
			"--addr", "192.168.64.1:47321",
			"--key", os.path.join(self.root, "host_ed25519-Projects"),
			"--authorized-keys", os.path.join(self.root, "client_ed25519-Windows.key.pub"),
			"--dir-cache-time", "1s",
			"-v",
			"--log-file", os.path.join(self.logs, "wn-share-Projects.log"),
		])

	def test_read_only_server_command_ends_with_read_only(self):
		command = server_command(make_share(read_only=True), self.paths)
		self.assertEqual(command[-1], "--read-only")
		self.assertEqual(command[:-1], server_command(make_share(), self.paths))

	def test_server_command_has_no_forbidden_flag(self):
		for read_only in (False, True):
			assert_safe_rclone_arguments(self, server_command(make_share(read_only=read_only), self.paths))

	def test_server_command_reads_no_rclone_config(self):
		command = server_command(make_share(), self.paths)
		self.assertEqual(command.count("--config"), 1)
		self.assertEqual(command[command.index("--config") + 1], "")

	def test_share_paths_live_in_the_support_folder(self):
		paths = share_paths()
		self.assertEqual(paths.root, os.path.join(self.home.name, "Library", "Application Support", "wn", "shares"))
		self.assertEqual(paths.logs, os.path.join(self.home.name, "Library", "Logs"))
		self.assertEqual(paths.state_file, os.path.join(paths.root, "state.json"))
		self.assertEqual(paths.windows_rclone, os.path.join(paths.root, "bin", "rclone.exe"))


class GuestFilesTest(unittest.TestCase):
	def test_rclone_conf(self):
		self.assertEqual(render_rclone_conf(make_share()), (
			"[share]\n"
			"type = sftp\n"
			"host = 192.168.64.1\n"
			"port = 47321\n"
			"user = wn\n"
			"key_file = C:\\ProgramData\\wn\\keys\\client_ed25519\n"
			"known_hosts_file = C:\\ProgramData\\wn\\shares\\Projects\\known_hosts\n"
			"shell_type = unix\n"
			"md5sum_command = md5sum\n"
			"sha1sum_command = sha1sum\n"
		))

	def test_rclone_conf_has_no_forbidden_key(self):
		keys = [line.split(" = ")[0] for line in render_rclone_conf(make_share()).splitlines()[1:]]
		self.assertNotIn("pass", keys)
		self.assertNotIn("chunk_size", keys)

	def test_known_hosts_has_both_lines(self):
		self.assertEqual(render_known_hosts(make_share(), HOST_KEY_TEXT), "192.168.64.1 ssh-ed25519 AAAAkey\n[192.168.64.1]:47321 ssh-ed25519 AAAAkey\n")

	def test_share_json(self):
		self.assertEqual(json.loads(render_share_json(make_share(read_only=True))), {
			"name": "Projects",
			"mount_path": "C:\\Users\\c\\Projects",
			"read_only": True,
			"port": PORT,
		})

	def test_share_json_keeps_control_characters_inside_the_value(self):
		vm_path = "C:\\Users\\c\\a\n\"port\": 1\r\x00"
		text = render_share_json(make_share(vm_path=vm_path))
		self.assertNotIn("\n", text)
		self.assertNotIn("\r", text)
		self.assertNotIn("\x00", text)
		values = json.loads(text)
		self.assertEqual(values["mount_path"], vm_path)
		self.assertEqual(values["port"], PORT)

	def test_share_json_is_ascii_and_round_trips_a_non_ascii_path(self):
		vm_path = "C:\\Users\\Zoë\\Документы\\写真"
		text = render_share_json(make_share(vm_path=vm_path))
		self.assertTrue(text.isascii())
		self.assertEqual(json.loads(text)["mount_path"], vm_path)


class KeysTest(SharePathsTestCase):
	def setUp(self):
		super().setUp()
		previous = os.umask(OPEN_UMASK)
		self.addCleanup(os.umask, previous)

	def keygen_argv(self, key_path):
		return ["/usr/bin/ssh-keygen", "-q", "-t", "ed25519", "-N", "", "-C", "wn-share", "-f", key_path]

	def test_ensure_vm_key_makes_only_the_client_key_once(self):
		run = FakeKeygen()
		ensure_vm_key(self.paths, "Windows", run=run)
		self.assertEqual(run.calls, [self.keygen_argv(self.paths.client_key("Windows"))])
		self.assertEqual(file_mode(self.root), 0o700)
		self.assertEqual(file_mode(self.paths.client_key("Windows")), 0o600)
		self.assertEqual(file_mode(self.paths.client_public_key("Windows")), 0o644)
		second = FakeKeygen()
		ensure_vm_key(self.paths, "Windows", run=second)
		self.assertEqual(second.calls, [])

	def test_ensure_vm_key_tightens_an_existing_folder(self):
		os.makedirs(self.root, 0o755)
		ensure_vm_key(self.paths, "Windows", run=FakeKeygen())
		self.assertEqual(file_mode(self.root), 0o700)

	def test_ensure_vm_key_keeps_an_existing_key(self):
		ensure_vm_key(self.paths, "Windows", run=FakeKeygen())
		with open(self.paths.client_key("Windows"), "w") as handle:
			handle.write("kept\n")
		ensure_vm_key(self.paths, "Windows", run=FakeKeygen())
		with open(self.paths.client_key("Windows")) as handle:
			self.assertEqual(handle.read(), "kept\n")

	def test_ensure_vm_key_recreates_a_missing_public_key(self):
		ensure_vm_key(self.paths, "Windows", run=FakeKeygen())
		os.remove(self.paths.client_public_key("Windows"))
		run = FakeKeygen()
		ensure_vm_key(self.paths, "Windows", run=run)
		self.assertEqual(run.calls, [["/usr/bin/ssh-keygen", "-y", "-f", self.paths.client_key("Windows")]])
		with open(self.paths.client_public_key("Windows")) as handle:
			self.assertEqual(handle.read(), "ssh-ed25519 AAAA wn-share\n")
		self.assertEqual(file_mode(self.paths.client_public_key("Windows")), 0o644)
		with open(self.paths.client_key("Windows")) as handle:
			self.assertEqual(handle.read(), "private 1\n")

	def test_ensure_vm_key_makes_one_key_for_two_callers_at_once(self):
		run = FakeKeygen(delay=KEYGEN_DELAY_SECONDS)
		errors = []

		def ensure():
			try:
				ensure_vm_key(self.paths, "Windows", run=run)
			except Exception as error:
				errors.append(error)

		threads = [threading.Thread(target=ensure) for _ in range(2)]
		for thread in threads:
			thread.start()
		for thread in threads:
			thread.join()
		self.assertEqual(errors, [])
		self.assertEqual(run.calls, [self.keygen_argv(self.paths.client_key("Windows"))])
		with open(self.paths.client_key("Windows")) as private, open(self.paths.client_public_key("Windows")) as public:
			self.assertEqual((private.read(), public.read()), ("private 1\n", "ssh-ed25519 AAAA1 wn-share\n"))

	def test_ssh_keygen_gets_no_input(self):
		run = FakeKeygen()
		ensure_vm_key(self.paths, "Windows", run=run)
		os.remove(self.paths.client_public_key("Windows"))
		ensure_vm_key(self.paths, "Windows", run=run)
		self.assertEqual(run.stdins, [subprocess.DEVNULL, subprocess.DEVNULL])

	def test_vm_names_that_end_in_pub_get_their_own_key_files(self):
		paths = {self.paths.client_key("Windows"), self.paths.client_public_key("Windows"), self.paths.client_key("Windows.pub"), self.paths.client_public_key("Windows.pub")}
		self.assertEqual(len(paths), 4)

	def test_ensure_vm_key_reports_a_failure(self):
		with self.assertRaises(ShareError) as caught:
			ensure_vm_key(self.paths, "Windows", run=FakeKeygen(returncode=1, stderr="no entropy"))
		self.assertEqual(str(caught.exception), "ssh-keygen failed with exit code 1: no entropy")

	def test_new_host_key_makes_a_key_named_after_the_share(self):
		run = FakeKeygen()
		new_host_key(self.paths, "Projects", run=run)
		key_path = os.path.join(self.root, "host_ed25519-Projects")
		self.assertEqual(self.paths.host_key("Projects"), key_path)
		self.assertEqual(self.paths.host_public_key("Projects"), key_path + ".pub")
		self.assertEqual(run.calls, [self.keygen_argv(key_path)])
		self.assertEqual(file_mode(self.root), 0o700)
		self.assertEqual(file_mode(key_path), 0o600)
		self.assertEqual(file_mode(key_path + ".pub"), 0o644)

	def test_new_host_key_replaces_a_leftover_key(self):
		os.makedirs(self.root)
		for path in (self.paths.host_key("Projects"), self.paths.host_public_key("Projects")):
			with open(path, "w") as handle:
				handle.write("old\n")
		new_host_key(self.paths, "Projects", run=FakeKeygen())
		with open(self.paths.host_key("Projects")) as handle:
			self.assertEqual(handle.read(), "private 1\n")

	def test_remove_host_key_removes_both_files_and_tolerates_missing_ones(self):
		new_host_key(self.paths, "Projects", run=FakeKeygen())
		new_host_key(self.paths, "Photos", run=FakeKeygen())
		remove_host_key(self.paths, "Projects")
		self.assertFalse(os.path.exists(self.paths.host_key("Projects")))
		self.assertFalse(os.path.exists(self.paths.host_public_key("Projects")))
		self.assertTrue(os.path.exists(self.paths.host_key("Photos")))
		remove_host_key(self.paths, "Projects")

	@unittest.skipUnless(os.path.exists("/usr/bin/ssh-keygen"), "needs /usr/bin/ssh-keygen")
	def test_keys_with_the_real_ssh_keygen(self):
		ensure_vm_key(self.paths, "Windows")
		new_host_key(self.paths, "Projects")
		new_host_key(self.paths, "Photos")
		self.assertEqual(file_mode(self.paths.client_key("Windows")), 0o600)
		self.assertEqual(file_mode(self.paths.host_key("Projects")), 0o600)
		self.assertTrue(public_host_key(self.paths, "Projects").startswith("ssh-ed25519 AAAA"))
		self.assertNotEqual(public_host_key(self.paths, "Projects"), public_host_key(self.paths, "Photos"))

	@unittest.skipUnless(os.path.exists("/usr/bin/ssh-keygen"), "needs /usr/bin/ssh-keygen")
	def test_ensure_vm_key_recreates_the_public_key_with_the_real_ssh_keygen(self):
		ensure_vm_key(self.paths, "Windows")
		with open(self.paths.client_key("Windows")) as private, open(self.paths.client_public_key("Windows")) as public:
			private_text, public_fields = private.read(), public.read().split()[:2]
		os.remove(self.paths.client_public_key("Windows"))
		ensure_vm_key(self.paths, "Windows")
		with open(self.paths.client_key("Windows")) as private, open(self.paths.client_public_key("Windows")) as public:
			self.assertEqual(private.read(), private_text)
			self.assertEqual(public.read().split()[:2], public_fields)
		self.assertEqual(file_mode(self.paths.client_public_key("Windows")), 0o644)

	def test_each_vm_gets_its_own_client_key(self):
		run = FakeKeygen()
		ensure_vm_key(self.paths, "Windows", run=run)
		ensure_vm_key(self.paths, "Work", run=run)
		self.assertEqual(run.calls, [self.keygen_argv(os.path.join(self.root, "client_ed25519-Windows.key")), self.keygen_argv(os.path.join(self.root, "client_ed25519-Work.key"))])
		self.assertEqual(self.paths.client_public_key("Work"), os.path.join(self.root, "client_ed25519-Work.key.pub"))

	def test_a_vm_name_with_spaces_and_dots_names_its_key_file(self):
		ensure_vm_key(self.paths, "Work VM 2.1", run=FakeKeygen())
		key_path = os.path.join(self.root, "client_ed25519-Work VM 2.1.key")
		self.assertEqual(self.paths.client_key("Work VM 2.1"), key_path)
		self.assertEqual(file_mode(key_path), 0o600)
		self.assertEqual(file_mode(key_path + ".pub"), 0o644)

	def test_remove_old_client_key(self):
		os.makedirs(self.root)
		for path in (self.paths.old_client_key, self.paths.old_client_key + ".pub"):
			open(path, "w").close()
		self.assertEqual(self.paths.old_client_key, os.path.join(self.root, "client_ed25519"))
		remove_old_client_key(self.paths)
		self.assertEqual(os.listdir(self.root), [])
		remove_old_client_key(self.paths)

	def test_protocol_version(self):
		self.assertEqual(SHARE_PROTOCOL_VERSION, 2)


class BinariesTest(SharePathsTestCase):
	def test_install_binaries_extracts_both_with_their_modes(self):
		tools = ShareTools("/d/mac.zip", "/d/windows.zip", "/d/winfsp.msi")
		with mock.patch.object(share_sftp, "extract_verified_member") as extract:
			install_binaries(tools, self.paths)
		self.assertEqual(extract.call_args_list, [
			mock.call("/d/mac.zip", RCLONE_MAC_BINARY, self.paths.mac_rclone, 0o755),
			mock.call("/d/windows.zip", RCLONE_WINDOWS_BINARY, self.paths.windows_rclone, 0o644),
		])


class HostKeyTest(SharePathsTestCase):
	def test_public_host_key_drops_the_comment(self):
		os.makedirs(self.root)
		with open(self.paths.host_public_key("Projects"), "w") as handle:
			handle.write("ssh-ed25519 AAAAkey wn-share\n")
		self.assertEqual(public_host_key(self.paths, "Projects"), HOST_KEY_TEXT)


class AddressTest(unittest.TestCase):
	def test_can_bind_is_false_for_a_port_in_use(self):
		with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as taken:
			taken.bind((LOOPBACK, 0))
			port = taken.getsockname()[1]
			self.assertFalse(can_bind(port, LOOPBACK))

	def test_can_bind_is_true_for_a_free_port(self):
		self.assertTrue(can_bind(0, LOOPBACK))

	def test_host_address_present(self):
		self.assertTrue(host_address_present(LOOPBACK))
		self.assertFalse(host_address_present(DOCUMENTATION_ADDRESS))


class ConnectTest(unittest.TestCase):
	def test_can_connect_to_a_listening_port(self):
		with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as server:
			server.bind((LOOPBACK, 0))
			server.listen()
			self.assertTrue(can_connect(server.getsockname()[1], LOOPBACK))

	def test_cannot_connect_to_a_closed_port(self):
		with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as unused:
			unused.bind((LOOPBACK, 0))
			port = unused.getsockname()[1]
		self.assertFalse(can_connect(port, LOOPBACK))


class LastLogLineTest(SharePathsTestCase):
	def write_log(self, data):
		path = os.path.join(self.home.name, "share.log")
		with open(path, "wb") as handle:
			handle.write(data)
		return path

	def test_last_line_that_is_not_blank_without_its_time(self):
		path = self.write_log(b"2026/11/17 10:00:00 NOTICE: starting\n2026/11/17 10:00:01 CRITICAL: listen tcp 192.168.64.1:47321: bind: address already in use\n\n  \n")
		self.assertEqual(last_log_line(path), "CRITICAL: listen tcp 192.168.64.1:47321: bind: address already in use")

	def test_bad_bytes_are_replaced(self):
		path = self.write_log(b"bad \xff\xfe bytes\n")
		self.assertEqual(last_log_line(path), "bad \ufffd\ufffd bytes")

	def test_reads_only_the_end_of_a_large_log(self):
		path = self.write_log(b"x" * (share_sftp.LOG_TAIL_BYTES * 4) + b"\nlast\n")
		self.assertEqual(last_log_line(path), "last")
		path = self.write_log(b"far back\n" + b"\n" * SHORT_LOG_LIMIT)
		with mock.patch.object(share_sftp, "LOG_TAIL_BYTES", SHORT_LOG_LIMIT):
			self.assertIsNone(last_log_line(path))

	def test_lines_before_the_offset_are_ignored(self):
		path = self.write_log(b"old run\n")
		self.assertIsNone(last_log_line(path, os.path.getsize(path)))
		with open(path, "ab") as handle:
			handle.write(b"new run\n")
		self.assertEqual(last_log_line(path, len(b"old run\n")), "new run")

	def test_missing_log(self):
		self.assertIsNone(last_log_line(os.path.join(self.home.name, "missing.log")))


class CheckFolderTest(SharePathsTestCase):
	def test_a_readable_folder_has_no_problem(self):
		os.makedirs(self.root)
		self.assertIsNone(check_folder(self.root))

	def test_a_missing_folder_waits(self):
		missing = os.path.join(self.home.name, "Gone")
		self.assertEqual(check_folder(missing), ("waiting", missing + " is missing"))

	def test_a_folder_that_macos_does_not_allow_names_the_fix(self):
		os.makedirs(self.root)
		with mock.patch.object(share_sftp.os, "scandir", side_effect=PermissionError(1, "Operation not permitted")):
			self.assertEqual(check_folder(self.root), ("error", "macOS does not allow wn-agent to read {}. Allow it in System Settings > Privacy & Security > Files and Folders > wn-agent".format(self.root)))

	def test_a_folder_without_read_permission_is_refused(self):
		os.makedirs(self.root)
		os.chmod(self.root, 0)
		self.addCleanup(os.chmod, self.root, 0o700)
		self.assertEqual(check_folder(self.root)[0], "error")

	def test_another_read_error_waits(self):
		os.makedirs(self.root)
		with mock.patch.object(share_sftp.os, "scandir", side_effect=OSError(5, "Input/output error")):
			self.assertEqual(check_folder(self.root), ("waiting", "cannot read {}: Input/output error".format(self.root)))


class GuestScriptTest(unittest.TestCase):
	def test_load_guest_script_reads_the_file(self):
		self.assertIn("wn-result: ", load_guest_script(PREPARE_SCRIPT))

	def test_guest_script_bytes_matches_the_text(self):
		self.assertEqual(guest_script_bytes(PREPARE_SCRIPT).decode("utf-8"), load_guest_script(PREPARE_SCRIPT))

	def test_guest_scripts_start_with_the_common_script(self):
		directory = tempfile.TemporaryDirectory()
		self.addCleanup(directory.cleanup)
		for name, text in ((COMMON_SCRIPT, b"common\n"), (PREPARE_SCRIPT, b"prepare\n")):
			with open(os.path.join(directory.name, name), "wb") as handle:
				handle.write(text)
		with mock.patch.object(share_sftp, "GUEST_SCRIPTS_DIRECTORY", directory.name):
			self.assertEqual(guest_script_bytes(PREPARE_SCRIPT), b"common\nprepare\n")
			self.assertEqual(load_guest_script(PREPARE_SCRIPT), "common\nprepare\n")
			self.assertEqual(guest_script_bytes(COMMON_SCRIPT), b"common\n")


class MacStateTest(SharePathsTestCase):
	def write_state(self, text):
		os.makedirs(self.root, exist_ok=True)
		with open(self.paths.state_file, "w") as handle:
			handle.write(text)

	def test_read_mac_state_tolerates_missing_and_bad_files(self):
		self.assertEqual(read_mac_state(self.paths), {"shares": {}})
		for text in ("not json", "[]", "{}", '{"shares": []}', '{"shares": 3}'):
			self.write_state(text)
			self.assertEqual(read_mac_state(self.paths), {"shares": {}}, text)

	def test_read_mac_state_returns_a_good_file(self):
		state = {"shares": {"Projects": {"state": "running"}}}
		self.write_state(json.dumps(state))
		self.assertEqual(read_mac_state(self.paths), state)


VM_NAME = "Windows"
SECOND_PORT = 47322
FIRST_PID = 5000
START_TIME = 1000.0
WALL_START = 1700000000.0
FIRST_MTIME_NS = 10 ** 18
SLEEP_SECONDS = 600
SUPERVISOR_TICK = 2
SHORT_LOG_LIMIT = 10


class FakeServerProcess:
	def __init__(self, pid, ignores_sigterm=False):
		self.pid = pid
		self.returncode = None
		self.ignores_sigterm = ignores_sigterm
		self.terminated = False
		self.killed = False
		self.wait_timeouts = []

	def poll(self):
		return self.returncode

	def wait(self, timeout=None):
		self.wait_timeouts.append(timeout)
		if self.returncode is None:
			raise subprocess.TimeoutExpired("rclone", timeout)
		return self.returncode

	def terminate(self):
		self.terminated = True
		if not self.ignores_sigterm:
			self.returncode = -signal.SIGTERM

	def kill(self):
		self.killed = True
		self.returncode = -signal.SIGKILL


class FakePopen:
	def __init__(self):
		self.commands = []
		self.processes = []
		self.error = None
		self.options = {}

	def __call__(self, command):
		if self.error is not None:
			raise self.error
		self.commands.append(command)
		process = FakeServerProcess(FIRST_PID + len(self.processes), **self.options)
		self.processes.append(process)
		return process


class SftpServerSupervisorTests(SharePathsTestCase):
	def setUp(self):
		super().setUp()
		os.makedirs(self.root)
		os.makedirs(self.logs)
		self.config_file = os.path.join(self.home.name, ".config", "wn", "config.json")
		self.mtime = FIRST_MTIME_NS
		self.log = io.StringIO()
		self.popen = FakePopen()
		self.present = True
		self.accepting = True
		self.clock = FakeClock(START_TIME)
		self.wall = FakeClock(WALL_START)
		self.projects = self.make_folder("Projects")
		self.photos = self.make_folder("Photos")
		for name in ("Projects", "Photos"):
			open(self.paths.host_key(name), "w").close()
		for vm_name in (VM_NAME, "Work"):
			for path in (self.paths.client_key(vm_name), self.paths.client_public_key(vm_name)):
				open(path, "w").close()

	def make_folder(self, name):
		path = os.path.join(self.home.name, name)
		os.makedirs(path)
		return path

	def share_item(self, name="Projects", port=PORT, mac_path=None, **changes):
		mac_path = mac_path or (self.projects if name == "Projects" else self.photos)
		return share_item(name=name, port=port, mac_path=mac_path, vm_path="C:\\Users\\c\\" + name, **changes)

	def write_shares(self, *items):
		write_one_vm_config(self.home.name, VM_NAME, shares=list(items))
		self.bump_mtime()

	def write_text(self, text):
		with open(self.config_file, "w") as handle:
			handle.write(text)
		self.bump_mtime()

	def bump_mtime(self):
		self.mtime += 1
		os.utime(self.config_file, ns=(self.mtime, self.mtime))

	def supervisor(self, **options):
		values = {"paths": self.paths, "config_file": self.config_file, "popen": self.popen, "address_present": lambda: self.present, "connect": lambda port: self.accepting,
			"start_thread": lambda target: target(), "monotonic": self.clock, "wall_clock": self.wall}
		values.update(options)
		return SftpServerSupervisor(self.log, **values)

	def advance(self, seconds):
		self.clock.advance(seconds)
		self.wall.advance(seconds)

	def state(self):
		with open(self.paths.state_file) as handle:
			return json.load(handle)["shares"]

	def test_starts_a_server_when_the_address_is_present(self):
		item = self.share_item()
		self.write_shares(item)
		supervisor = self.supervisor()
		supervisor.tick()
		self.assertEqual(self.popen.commands, [server_command(Share(**item), self.paths)])
		self.assertEqual(self.state(), {"Projects": {"state": "starting", "detail": "192.168.64.1:47321", "pid": FIRST_PID}})
		supervisor.tick()
		self.assertEqual(self.state(), {"Projects": {"state": "serving", "detail": "192.168.64.1:47321", "pid": FIRST_PID}})
		self.assertIn("share Projects: serving, 192.168.64.1:47321\n", self.log.getvalue())

	def test_serves_the_shares_of_every_vm_in_the_config(self):
		write_config(self.home.name, {"default_vm": VM_NAME, "vms": {VM_NAME: {}, "Work": {}}, "shares": [self.share_item(), self.share_item("Photos", SECOND_PORT, vm="Work"), self.share_item("Gone", SECOND_PORT + 1, mac_path=self.photos, vm="Old")]})
		self.bump_mtime()
		self.supervisor().tick()
		self.assertEqual(sorted(self.state()), ["Photos", "Projects"])

	def test_each_vm_serves_with_its_own_client_key(self):
		open(self.paths.host_key("Gone"), "w").close()
		write_config(self.home.name, {"default_vm": VM_NAME, "vms": {VM_NAME: {}, "Work": {}}, "shares": [self.share_item(), self.share_item("Photos", SECOND_PORT, vm="Work"), self.share_item("Gone", SECOND_PORT + 1, mac_path=self.photos, vm="Old")]})
		self.bump_mtime()
		keygen = FakeKeygen()
		self.supervisor(keygen=keygen).tick()
		keys = {command[command.index("--addr") + 1]: command[command.index("--authorized-keys") + 1] for command in self.popen.commands}
		self.assertEqual(keys, {"192.168.64.1:{}".format(PORT): self.paths.client_public_key(VM_NAME), "192.168.64.1:{}".format(SECOND_PORT): self.paths.client_public_key("Work")})
		self.assertNotEqual(self.paths.client_public_key(VM_NAME), self.paths.client_public_key("Work"))
		self.assertEqual(keygen.calls, [])
		self.assertFalse(os.path.exists(self.paths.client_key("Old")))

	def test_a_vm_without_a_client_key_gets_one_before_its_server_starts(self):
		os.remove(self.paths.client_key(VM_NAME))
		os.remove(self.paths.client_public_key(VM_NAME))
		self.write_shares(self.share_item())
		keygen = FakeKeygen()
		self.supervisor(keygen=keygen).tick()
		self.assertEqual(keygen.calls[0][-1], self.paths.client_key(VM_NAME))
		self.assertEqual(len(self.popen.commands), 1)
		self.assertIn(self.paths.client_public_key(VM_NAME), self.popen.commands[0])

	def test_a_key_failure_is_an_error_and_starts_nothing(self):
		os.remove(self.paths.client_key(VM_NAME))
		self.write_shares(self.share_item())
		self.supervisor(keygen=FakeKeygen(returncode=1, stderr="no entropy")).tick()
		self.assertEqual(self.state()["Projects"], {"state": "error", "detail": "cannot start rclone: ssh-keygen failed with exit code 1: no entropy", "pid": None})
		self.assertEqual(self.popen.commands, [])

	def test_start_removes_the_old_shared_client_key(self):
		for path in (self.paths.old_client_key, self.paths.old_client_key + ".pub"):
			open(path, "w").close()
		supervisor = self.supervisor()
		supervisor.start()
		supervisor.stop()
		self.assertFalse(os.path.exists(self.paths.old_client_key))
		self.assertFalse(os.path.exists(self.paths.old_client_key + ".pub"))

	def test_an_old_client_key_that_cannot_be_removed_is_logged(self):
		os.makedirs(self.paths.old_client_key)
		supervisor = self.supervisor()
		supervisor.start()
		supervisor.stop()
		self.assertIn("shares: cannot remove the old client key: ", self.log.getvalue())
		self.assertTrue(os.path.isdir(self.paths.old_client_key))

	def test_serving_only_after_the_port_accepts_a_connection(self):
		self.write_shares(self.share_item())
		self.accepting = False
		ports = []
		supervisor = self.supervisor(connect=lambda port: ports.append(port) or self.accepting)
		for _ in range(3):
			supervisor.tick()
			self.assertEqual(self.state()["Projects"]["state"], "starting")
		self.assertEqual(ports, [PORT, PORT])
		self.accepting = True
		supervisor.tick()
		self.assertEqual(self.state()["Projects"]["state"], "serving")
		supervisor.tick()
		self.assertEqual(len(ports), 3)

	def test_a_server_that_exits_before_it_serves_reports_its_last_log_line(self):
		self.write_shares(self.share_item())
		with open(self.paths.log_file("Projects"), "w") as handle:
			handle.write("2026/11/17 09:00:00 NOTICE: an older run\n")
		supervisor = self.supervisor()
		states = []
		for _ in range(4):
			supervisor.tick()
			states.append(self.state()["Projects"]["state"])
			with open(self.paths.log_file("Projects"), "a") as handle:
				handle.write("2026/11/17 10:00:00 CRITICAL: listen tcp 192.168.64.1:47321: bind: address already in use\n")
			self.popen.processes[-1].returncode = 1
			supervisor.tick()
			states.append(self.state()["Projects"]["state"])
			self.advance(5)
		detail = "rclone exited with code 1: CRITICAL: listen tcp 192.168.64.1:47321: bind: address already in use"
		self.assertEqual(self.state()["Projects"], {"state": "error", "detail": detail, "pid": None})
		self.assertEqual(states, ["starting"] + ["error"] * 7)
		self.assertEqual(len(self.popen.commands), 4)

	def test_an_exit_without_a_new_log_line_reports_only_the_code(self):
		self.write_shares(self.share_item())
		with open(self.paths.log_file("Projects"), "w") as handle:
			handle.write("an older run\n")
		supervisor = self.supervisor()
		supervisor.tick()
		self.popen.processes[0].returncode = 2
		supervisor.tick()
		self.assertEqual(self.state()["Projects"]["detail"], "rclone exited with code 2")

	def test_started_commands_have_no_forbidden_flag(self):
		self.write_shares(self.share_item(), self.share_item("Photos", SECOND_PORT, read_only=True))
		self.supervisor().tick()
		self.assertEqual(len(self.popen.commands), 2)
		for command in self.popen.commands:
			assert_safe_rclone_arguments(self, command)

	def test_waits_while_the_address_is_absent(self):
		self.write_shares(self.share_item())
		self.present = False
		self.supervisor().tick()
		self.assertEqual(self.popen.commands, [])
		self.assertEqual(self.state(), {"Projects": {"state": "waiting", "detail": "the VM network is not up", "pid": None}})

	def test_stops_servers_when_the_address_goes(self):
		self.write_shares(self.share_item())
		supervisor = self.supervisor()
		supervisor.tick()
		self.present = False
		self.advance(SUPERVISOR_TICK)
		supervisor.tick()
		self.assertTrue(self.popen.processes[0].terminated)
		self.assertEqual(self.state()["Projects"]["state"], "waiting")
		self.present = True
		self.advance(SUPERVISOR_TICK)
		supervisor.tick()
		self.assertEqual(len(self.popen.commands), 2)

	def test_restarts_5_s_after_an_exit(self):
		self.write_shares(self.share_item())
		supervisor = self.supervisor()
		supervisor.tick()
		supervisor.tick()
		self.popen.processes[0].returncode = 1
		supervisor.tick()
		self.assertIn("share Projects: rclone exited with code 1. Starting it again in 5 s\n", self.log.getvalue())
		self.assertEqual(self.state()["Projects"], {"state": "restarting", "detail": "rclone exited with code 1", "pid": None})
		self.advance(4)
		supervisor.tick()
		self.assertEqual(len(self.popen.commands), 1)
		self.advance(1)
		supervisor.tick()
		self.assertEqual(len(self.popen.commands), 2)

	def test_a_server_that_exits_at_once_is_retried_every_5_s_and_logged_once(self):
		self.write_shares(self.share_item())
		supervisor = self.supervisor()
		for _ in range(4):
			supervisor.tick()
			self.popen.processes[-1].returncode = 1
			self.advance(SUPERVISOR_TICK)
			supervisor.tick()
			self.advance(5)
		self.assertEqual(len(self.popen.commands), 4)
		self.assertEqual(self.log.getvalue().count("rclone exited with code 1. Starting"), 1)
		self.assertEqual(self.log.getvalue().count("serving"), 0)

	def test_an_exit_after_a_server_ran_is_logged_again(self):
		self.write_shares(self.share_item())
		supervisor = self.supervisor()
		for _ in range(2):
			supervisor.tick()
			self.advance(SUPERVISOR_TICK)
			supervisor.tick()
			self.popen.processes[-1].returncode = 1
			supervisor.tick()
			self.advance(5)
		self.assertEqual(self.log.getvalue().count("rclone exited with code 1. Starting"), 2)

	def test_restarts_every_server_after_a_wake_gap(self):
		self.write_shares(self.share_item(), self.share_item("Photos", SECOND_PORT))
		supervisor = self.supervisor()
		supervisor.tick()
		self.clock.advance(SUPERVISOR_TICK)
		self.wall.advance(SLEEP_SECONDS)
		supervisor.tick()
		self.assertTrue(all(process.terminated for process in self.popen.processes[:2]))
		self.assertEqual(len(self.popen.commands), 4)
		self.assertIn("shares: the Mac woke from sleep. Restarting the share servers\n", self.log.getvalue())
		self.assertEqual(self.state()["Projects"]["pid"], self.popen.processes[2].pid)

	def test_a_wall_clock_that_jumps_back_is_not_a_wake(self):
		self.write_shares(self.share_item())
		supervisor = self.supervisor()
		supervisor.tick()
		self.clock.advance(SUPERVISOR_TICK)
		self.wall.advance(-SLEEP_SECONDS)
		supervisor.tick()
		self.assertFalse(self.popen.processes[0].terminated)
		self.assertEqual(len(self.popen.commands), 1)
		self.assertNotIn("woke", self.log.getvalue())

	def test_a_gap_of_5_s_is_not_a_wake(self):
		self.write_shares(self.share_item())
		supervisor = self.supervisor()
		supervisor.tick()
		self.clock.advance(SUPERVISOR_TICK)
		self.wall.advance(SUPERVISOR_TICK + 5)
		supervisor.tick()
		self.assertEqual(len(self.popen.commands), 1)

	def test_config_reload_adds_and_removes_shares(self):
		self.write_shares(self.share_item())
		supervisor = self.supervisor()
		supervisor.tick()
		self.write_shares(self.share_item(), self.share_item("Photos", SECOND_PORT))
		supervisor.tick()
		self.assertEqual(len(self.popen.commands), 2)
		self.assertEqual(set(self.state()), {"Projects", "Photos"})
		self.write_shares(self.share_item("Photos", SECOND_PORT))
		supervisor.tick()
		self.assertTrue(self.popen.processes[0].terminated)
		self.assertFalse(self.popen.processes[1].terminated)
		self.assertEqual(set(self.state()), {"Photos"})

	def test_removing_the_last_share_updates_the_state_file(self):
		self.write_shares(self.share_item())
		supervisor = self.supervisor()
		supervisor.tick()
		self.write_shares()
		supervisor.tick()
		self.assertEqual(self.state(), {})

	def test_a_changed_share_restarts_its_server_with_the_new_command(self):
		other_folder = self.make_folder("Other")
		for change in ({"read_only": True}, {"port": SECOND_PORT}, {"mac_path": other_folder}):
			with self.subTest(change=change):
				self.popen = FakePopen()
				self.write_shares(self.share_item())
				supervisor = self.supervisor()
				supervisor.tick()
				changed = self.share_item(**change)
				self.write_shares(changed)
				supervisor.tick()
				self.assertTrue(self.popen.processes[0].terminated)
				self.assertEqual(self.popen.commands[1:], [server_command(Share(**changed), self.paths)])

	def test_shares_of_another_vm_are_ignored(self):
		self.write_shares(self.share_item(), self.share_item("Photos", SECOND_PORT, vm="Other"))
		self.supervisor().tick()
		self.assertEqual(self.popen.commands, [server_command(Share(**self.share_item()), self.paths)])
		self.assertEqual(set(self.state()), {"Projects"})

	def test_a_missing_config_file_means_no_shares(self):
		self.supervisor().tick()
		self.assertEqual(self.popen.commands, [])
		self.assertEqual(self.state(), {})

	def test_missing_mac_folder_waits(self):
		missing = os.path.join(self.home.name, "Gone")
		self.write_shares(self.share_item(mac_path=missing))
		supervisor = self.supervisor()
		supervisor.tick()
		self.assertEqual(self.popen.commands, [])
		self.assertEqual(self.state()["Projects"], {"state": "waiting", "detail": missing + " is missing", "pid": None})
		os.makedirs(missing)
		supervisor.tick()
		self.assertEqual(len(self.popen.commands), 1)

	def test_a_missing_host_key_is_an_error_and_starts_nothing(self):
		os.remove(self.paths.host_key("Projects"))
		self.write_shares(self.share_item(), self.share_item("Photos", SECOND_PORT))
		supervisor = self.supervisor()
		for _ in range(3):
			supervisor.tick()
			self.advance(SUPERVISOR_TICK * 5)
		self.assertEqual(self.popen.commands, [server_command(Share(**self.share_item("Photos", SECOND_PORT)), self.paths)])
		detail = "its host key {} is missing. Run wn unshare Projects, then wn share again".format(self.paths.host_key("Projects"))
		self.assertEqual(self.state()["Projects"], {"state": "error", "detail": detail, "pid": None})
		self.assertEqual(self.log.getvalue().count("share Projects: error, " + detail), 1)

	def test_a_folder_that_macos_does_not_allow_is_not_served(self):
		self.write_shares(self.share_item())
		problem = ("error", "macOS does not allow wn-agent to read {}. Allow it in System Settings > Privacy & Security > Files and Folders > wn-agent".format(self.projects))
		answers = {"result": problem}
		supervisor = self.supervisor(check_folder=lambda path: answers["result"])
		supervisor.tick()
		self.assertEqual(self.popen.commands, [])
		self.assertEqual(self.state()["Projects"], {"state": problem[0], "detail": problem[1], "pid": None})
		answers["result"] = None
		supervisor.tick()
		self.assertEqual(len(self.popen.commands), 1)

	def test_a_running_server_is_checked_every_30_s_and_not_reported_serving_when_refused(self):
		self.write_shares(self.share_item())
		checks = []
		answers = {"result": None}
		supervisor = self.supervisor(check_folder=lambda path: checks.append(path) or answers["result"])
		supervisor.tick()
		supervisor.tick()
		self.assertEqual(self.state()["Projects"]["state"], "serving")
		self.assertEqual(len(checks), 1)
		self.advance(29)
		supervisor.tick()
		self.assertEqual(len(checks), 1)
		answers["result"] = ("error", "macOS does not allow wn-agent to read it")
		self.advance(1)
		supervisor.tick()
		self.assertEqual(len(checks), 2)
		self.assertEqual(self.state()["Projects"]["state"], "error")
		self.assertFalse(self.popen.processes[0].terminated)
		answers["result"] = None
		self.advance(30)
		supervisor.tick()
		self.assertEqual(self.state()["Projects"]["state"], "serving")

	def test_a_folder_that_hangs_holds_up_only_its_share(self):
		self.write_shares(self.share_item(), self.share_item("Photos", SECOND_PORT))
		hung = []

		def start_thread(target):
			if self.projects in repr(target.__self__.path):
				hung.append(target)
			else:
				target()

		supervisor = self.supervisor(start_thread=start_thread)
		supervisor.tick()
		self.assertEqual(self.state()["Projects"], {"state": "starting", "detail": "checking " + self.projects, "pid": None})
		self.assertEqual(len(self.popen.commands), 1)
		self.advance(10)
		supervisor.tick()
		self.assertEqual(self.state()["Projects"], {"state": "waiting", "detail": self.projects + " does not respond", "pid": None})
		self.assertEqual(self.state()["Photos"]["state"], "serving")
		self.assertEqual(len(hung), 1)
		hung[0]()
		supervisor.tick()
		self.assertEqual(len(self.popen.commands), 2)

	def test_folder_checks_run_on_their_own_threads(self):
		self.write_shares(self.share_item())
		release = threading.Event()
		supervisor = self.supervisor(start_thread=share_sftp.start_daemon_thread, check_folder=lambda path: release.wait() and None)
		supervisor.tick()
		self.assertEqual(self.popen.commands, [])
		release.set()
		supervisor.servers["Projects"].check.finished.wait(1)
		supervisor.tick()
		self.assertEqual(len(self.popen.commands), 1)

	def test_stop_does_not_wait_for_a_tick_that_hangs(self):
		supervisor = self.supervisor()
		entered = threading.Event()
		release = threading.Event()
		self.addCleanup(release.set)

		def tick():
			entered.set()
			release.wait()

		supervisor.tick = tick
		supervisor.start()
		entered.wait(1)
		with mock.patch.object(share_sftp, "THREAD_STOP_SECONDS", 0.1):
			supervisor.stop()
		self.assertTrue(supervisor.thread.is_alive())

	def test_bad_config_keeps_the_last_good_shares_and_logs_once(self):
		self.write_shares(self.share_item())
		supervisor = self.supervisor()
		supervisor.tick()
		for _ in range(3):
			self.write_text("not json")
			supervisor.tick()
		self.assertFalse(self.popen.processes[0].terminated)
		self.assertEqual(self.state()["Projects"]["state"], "serving")
		self.assertEqual(self.log.getvalue().count("shares: cannot read the config, keeping the last good shares: "), 1)

	def test_state_file_is_written_only_on_change(self):
		self.write_shares(self.share_item())
		supervisor = self.supervisor()
		supervisor.tick()
		supervisor.tick()
		os.utime(self.paths.state_file, ns=(FIRST_MTIME_NS, FIRST_MTIME_NS))
		supervisor.tick()
		supervisor.tick()
		self.assertEqual(os.stat(self.paths.state_file).st_mtime_ns, FIRST_MTIME_NS)

	def test_state_file_is_private_and_replaced_atomically(self):
		previous = os.umask(OPEN_UMASK)
		self.addCleanup(os.umask, previous)
		with open(self.paths.state_file + ".part", "w") as handle:
			handle.write("old")
		os.chmod(self.paths.state_file + ".part", 0o644)
		self.write_shares(self.share_item())
		with mock.patch.object(share_sftp.os, "replace", wraps=os.replace) as replace:
			self.supervisor().tick()
		self.assertIn(mock.call(self.paths.state_file + ".part", self.paths.state_file), replace.call_args_list)
		self.assertEqual(file_mode(self.paths.state_file), 0o600)
		self.assertEqual(file_mode(self.paths.log_file("Projects")), 0o600)
		self.assertFalse(os.path.exists(self.paths.state_file + ".part"))

	def test_state_file_has_the_protocol_even_without_shares(self):
		self.supervisor().tick()
		with open(self.paths.state_file) as handle:
			state = json.load(handle)
		self.assertEqual(state["protocol"], share_sftp.SHARE_PROTOCOL_VERSION)
		self.assertEqual(state["shares"], {})
		self.assertRegex(state["updated"], r"^\d{4}-\d{2}-\d{2}T\d{2}:\d{2}:\d{2}Z$")

	def test_state_file_is_written_again_every_10_s(self):
		supervisor = self.supervisor()
		supervisor.tick()
		os.utime(self.paths.state_file, ns=(FIRST_MTIME_NS, FIRST_MTIME_NS))
		self.advance(9)
		supervisor.tick()
		self.assertEqual(os.stat(self.paths.state_file).st_mtime_ns, FIRST_MTIME_NS)
		self.advance(1)
		supervisor.tick()
		self.assertNotEqual(os.stat(self.paths.state_file).st_mtime_ns, FIRST_MTIME_NS)

	def test_state_file_appears_once_the_shares_folder_exists(self):
		shutil.rmtree(self.root)
		supervisor = self.supervisor()
		supervisor.tick()
		os.makedirs(self.root)
		supervisor.tick()
		self.assertEqual(self.state(), {})

	def test_no_state_file_without_the_shares_folder(self):
		shutil.rmtree(self.root)
		self.supervisor().tick()
		self.assertFalse(os.path.exists(self.root))

	def test_one_log_line_per_distinct_message(self):
		self.write_shares(self.share_item())
		self.present = False
		supervisor = self.supervisor()
		for _ in range(3):
			supervisor.tick()
		self.assertEqual(self.log.getvalue(), "share Projects: waiting, the VM network is not up\n")

	def test_truncates_a_large_log_before_start(self):
		log_file = self.paths.log_file("Projects")
		with open(log_file, "w") as handle:
			handle.write("x" * (SHORT_LOG_LIMIT + 1))
		self.write_shares(self.share_item())
		with mock.patch.object(share_sftp, "MAX_LOG_BYTES", SHORT_LOG_LIMIT):
			self.supervisor().tick()
		self.assertEqual(os.path.getsize(log_file), 0)

	def test_keeps_a_log_at_the_limit(self):
		log_file = self.paths.log_file("Projects")
		with open(log_file, "w") as handle:
			handle.write("x" * SHORT_LOG_LIMIT)
		self.write_shares(self.share_item())
		with mock.patch.object(share_sftp, "MAX_LOG_BYTES", SHORT_LOG_LIMIT):
			self.supervisor().tick()
		self.assertEqual(os.path.getsize(log_file), SHORT_LOG_LIMIT)

	def test_a_start_error_sets_error_and_retries_after_5_s(self):
		self.write_shares(self.share_item())
		self.popen.error = OSError("no rclone")
		supervisor = self.supervisor()
		supervisor.tick()
		self.assertEqual(self.state()["Projects"], {"state": "error", "detail": "cannot start rclone: no rclone", "pid": None})
		self.popen.error = None
		self.advance(4)
		supervisor.tick()
		self.assertEqual(self.popen.commands, [])
		self.advance(1)
		supervisor.tick()
		self.assertEqual(len(self.popen.commands), 1)

	def test_a_server_that_ignores_sigterm_is_killed_after_3_s(self):
		self.write_shares(self.share_item())
		self.popen.options = {"ignores_sigterm": True}
		supervisor = self.supervisor()
		supervisor.tick()
		self.present = False
		supervisor.tick()
		process = self.popen.processes[0]
		self.assertTrue(process.killed)
		self.assertEqual(process.wait_timeouts, [3])

	def test_stop_terminates_and_removes_the_state_file(self):
		self.write_shares(self.share_item())
		supervisor = self.supervisor()
		supervisor.tick()
		supervisor.start()
		supervisor.stop()
		self.assertFalse(supervisor.thread.is_alive())
		self.assertTrue(self.popen.processes[0].terminated)
		self.assertFalse(os.path.exists(self.paths.state_file))

	def test_run_logs_each_new_tick_error_once_and_keeps_ticking(self):
		supervisor = self.supervisor()
		errors = [OSError(28, "No space left on device")] * 3 + [ValueError("bad state")]
		waits = []
		def tick():
			if not errors:
				supervisor.stopping.set()
				return
			raise errors.pop(0)
		supervisor.tick = tick
		supervisor.wait = waits.append
		supervisor.run()
		self.assertEqual(errors, [])
		self.assertEqual(waits, [SUPERVISOR_TICK] * 5)
		self.assertEqual(self.log.getvalue(), (
			"shares: unexpected error, trying again in 2 s: [Errno 28] No space left on device\n"
			"shares: unexpected error, trying again in 2 s: bad state\n"
		))

	def test_run_ends_on_keyboard_interrupt(self):
		supervisor = self.supervisor()
		supervisor.tick = mock.Mock(side_effect=KeyboardInterrupt)
		with self.assertRaises(KeyboardInterrupt):
			supervisor.run()


if __name__ == "__main__":
	unittest.main()
