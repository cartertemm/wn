import base64
import io
import json
import os
import socket
import struct
import tempfile
import time
import unittest
from unittest import mock

from fakes import FakeBackend, FakeClock, pin_wn_command, unused_port, write_one_vm_config
from wn import agent, vm_delete
from wn.clipboard import (
	ACCEPTED,
	CONNECTED_STATE,
	ERROR_STATE,
	FIRST_PORT,
	IDLE_TICK_SECONDS,
	LISTENING_STATE,
	MAX_TEXT_BYTES,
	PING_FRAME,
	PING_SECONDS,
	PROTOCOL_VERSION,
	STATE_REFRESH_SECONDS,
	TEXT_FRAME,
	TICK_SECONDS,
	WAITING_STATE,
	ClipboardError,
	ClipboardServer,
	clipboard_directory,
	Secret,
	ensure_secret,
	read_secret,
	read_state,
	remove_secret,
	same_text,
	secret_path,
	state_path,
	text_frame,
)
from wn.clipboard_commands import HELPER_SOURCE, INSTALL_SCRIPT, REMOVE_SCRIPT, ClipboardCommands, guest_file
from wn.config import ConfigError, agent_has_work, load_config, remove_vm_setting, update_vm_settings
from wn.guest_runner import GuestError
from wn.share_sftp import utc_now

TOKEN = "a" * 64
LOCALHOST = "127.0.0.1"


def setUpModule():
	pin_wn_command()


class HomeTestCase(unittest.TestCase):
	def setUp(self):
		self.home = tempfile.TemporaryDirectory()
		self.addCleanup(self.home.cleanup)
		patcher = mock.patch.dict(os.environ, {"HOME": self.home.name})
		patcher.start()
		self.addCleanup(patcher.stop)

	def config_file(self):
		return os.path.join(self.home.name, ".config", "wn", "config.json")


class FakePasteboard:
	def __init__(self, text=None):
		self.count = 1
		self.value = text
		self.file = False
		self.reads = 0

	def copy(self, text, file=False):
		self.count += 1
		self.value = text
		self.file = file

	def has_file(self):
		return self.file

	def change_count(self):
		return self.count

	def text(self):
		self.reads += 1
		return self.value


class SecretTest(HomeTestCase):
	def test_makes_a_private_secret_with_the_first_free_port_and_keeps_it(self):
		secret = ensure_secret("Windows", can_bind=lambda port: True, new_token=lambda size: TOKEN)
		self.assertEqual(Secret(FIRST_PORT, TOKEN), secret)
		self.assertEqual(0o600, os.stat(secret_path("Windows")).st_mode & 0o777)
		self.assertEqual(0o700, os.stat(clipboard_directory()).st_mode & 0o777)
		self.assertEqual(0o700, os.stat(os.path.dirname(secret_path("Windows"))).st_mode & 0o777)
		self.assertEqual(secret, ensure_secret("Windows", can_bind=lambda port: False))

	def test_skips_ports_of_other_vms_and_ports_in_use(self):
		ensure_secret("One", can_bind=lambda port: True, new_token=lambda size: TOKEN)
		secret = ensure_secret("Two", can_bind=lambda port: port != FIRST_PORT + 1, new_token=lambda size: TOKEN)
		self.assertEqual(FIRST_PORT + 2, secret.port)

	def test_a_vm_named_state_keeps_its_secret_apart_from_the_state_file(self):
		for name in ("state", "State"):
			ensure_secret(name, can_bind=lambda port: True, new_token=lambda size: TOKEN)
			self.assertNotEqual(os.path.normcase(state_path()), os.path.normcase(secret_path(name)))
			self.assertNotEqual(os.path.dirname(state_path()), os.path.dirname(secret_path(name)))

	def test_fails_when_no_port_is_free(self):
		with self.assertRaisesRegex(ClipboardError, "no free port"):
			ensure_secret("Windows", can_bind=lambda port: False)

	def test_damaged_or_missing_secret_reads_as_none_and_remove_is_quiet(self):
		self.assertIsNone(read_secret("Windows"))
		os.makedirs(os.path.dirname(secret_path("Windows")), exist_ok=True)
		with open(secret_path("Windows"), "w") as handle:
			handle.write("{not json")
		self.assertIsNone(read_secret("Windows"))
		remove_secret("Windows")
		remove_secret("Windows")
		self.assertFalse(os.path.exists(secret_path("Windows")))


class TextTest(unittest.TestCase):
	def test_same_text_ignores_line_endings_only(self):
		self.assertTrue(same_text("a\r\nb", "a\nb"))
		self.assertFalse(same_text("a\nb", "a b"))
		self.assertFalse(same_text("a", None))
		self.assertTrue(same_text(None, None))

	def test_text_frame_has_kind_length_and_utf8(self):
		self.assertEqual(TEXT_FRAME + struct.pack(">I", 3) + "é!".encode("utf-8"), text_frame("é!"))


class ServerTest(HomeTestCase):
	def setUp(self):
		super().setUp()
		self.port = unused_port()
		self.secret = Secret(self.port, TOKEN)
		self.pasteboard = FakePasteboard("before")
		self.clock = FakeClock(100.0)
		self.present = True
		self.log = io.StringIO()
		write_one_vm_config(self.home.name, vm={"clipboard": True, "battery_sync": False})
		self.server = ClipboardServer(self.log, self.pasteboard, config_file=self.config_file(), host=LOCALHOST, address_present=lambda: self.present,
			read_secret=lambda name: self.secret, monotonic=self.clock, wall_clock=self.clock, state_file=state_path())
		self.addCleanup(self.server.stop)

	def connect(self, token=TOKEN):
		guest = socket.create_connection((LOCALHOST, self.port), timeout=2)
		self.addCleanup(guest.close)
		guest.sendall("wn-clipboard {} {}\n".format(PROTOCOL_VERSION, token).encode("ascii"))
		self.server.tick(0.2)
		self.server.tick(0.2)
		return guest

	def read_frame(self, guest):
		kind = guest.recv(1)
		if kind == PING_FRAME:
			return kind, None
		length = struct.unpack(">I", self._exactly(guest, 4))[0]
		return kind, self._exactly(guest, length).decode("utf-8")

	def _exactly(self, guest, count):
		data = b""
		while len(data) < count:
			data += guest.recv(count - len(data))
		return data

	def run_once(self):
		timeouts = []
		def tick(timeout):
			timeouts.append(timeout)
			self.server.stopping.set()
		with mock.patch.object(self.server, "tick", side_effect=tick):
			self.server.run()
		self.server.stopping.clear()
		return timeouts

	def test_waits_longer_between_ticks_while_no_vm_shares_the_clipboard(self):
		self.assertEqual([IDLE_TICK_SECONDS], self.run_once())
		self.server.tick()
		self.assertEqual([TICK_SECONDS], self.run_once())

	def test_sends_new_mac_text_to_an_accepted_guest_but_not_the_text_it_held_at_start(self):
		self.server.tick()
		guest = self.connect()
		self.assertEqual(ACCEPTED, guest.recv(len(ACCEPTED)))
		self.pasteboard.copy("hello\nMac")
		self.server.tick()
		self.assertEqual((TEXT_FRAME, "hello\nMac"), self.read_frame(guest))
		self.assertEqual(CONNECTED_STATE, read_state()["vms"]["Windows"]["state"])
		self.assertEqual(1, read_state()["vms"]["Windows"]["clients"])

	def test_skips_the_echo_of_the_sent_text_and_empty_text(self):
		self.server.tick()
		guest = self.connect()
		guest.recv(len(ACCEPTED))
		self.pasteboard.copy("one")
		self.server.tick()
		self.read_frame(guest)
		self.pasteboard.copy("one")
		self.server.tick()
		self.pasteboard.copy("")
		self.server.tick()
		self.pasteboard.copy("two")
		self.server.tick()
		self.assertEqual((TEXT_FRAME, "two"), self.read_frame(guest))

	def test_sends_text_copied_again_after_a_guest_connects(self):
		self.server.tick()
		self.pasteboard.copy("abc")
		self.server.tick()
		guest = self.connect()
		guest.recv(len(ACCEPTED))
		self.pasteboard.copy("abc")
		self.server.tick()
		self.assertEqual((TEXT_FRAME, "abc"), self.read_frame(guest))

	def test_sends_the_last_text_again_after_the_pasteboard_held_no_text(self):
		self.server.tick()
		guest = self.connect()
		guest.recv(len(ACCEPTED))
		self.pasteboard.copy("abc")
		self.server.tick()
		self.read_frame(guest)
		self.pasteboard.copy(None)
		self.server.tick()
		self.pasteboard.copy("abc")
		self.server.tick()
		self.assertEqual((TEXT_FRAME, "abc"), self.read_frame(guest))

	def test_does_not_send_a_copied_file_so_the_mac_keeps_it(self):
		self.server.tick()
		guest = self.connect()
		guest.recv(len(ACCEPTED))
		self.pasteboard.copy("report.pdf", file=True)
		self.server.tick()
		self.pasteboard.copy("after")
		self.server.tick()
		self.assertEqual((TEXT_FRAME, "after"), self.read_frame(guest))

	def test_pings_every_interval(self):
		self.server.tick()
		guest = self.connect()
		guest.recv(len(ACCEPTED))
		self.clock.advance(PING_SECONDS)
		self.server.tick()
		self.assertEqual((PING_FRAME, None), self.read_frame(guest))

	def test_refuses_a_wrong_token_once_in_the_log(self):
		self.server.tick()
		for _ in range(2):
			guest = self.connect(token="b" * 64)
			self.assertEqual(b"", guest.recv(16))
		self.assertEqual(1, self.log.getvalue().count("refused a connection"))
		self.assertEqual(LISTENING_STATE, read_state()["vms"]["Windows"]["state"])

	def test_closes_a_guest_that_does_not_greet_in_time(self):
		self.server.tick()
		guest = socket.create_connection((LOCALHOST, self.port), timeout=2)
		self.addCleanup(guest.close)
		self.server.tick(0.2)
		self.clock.advance(60)
		self.server.tick()
		self.assertEqual(b"", guest.recv(16))

	def test_waits_while_the_host_address_is_missing(self):
		self.present = False
		self.server.tick()
		self.assertEqual(WAITING_STATE, read_state()["vms"]["Windows"]["state"])
		self.assertIsNone(self.server.endpoints["Windows"].listener)

	def test_reports_a_missing_secret(self):
		self.secret = None
		self.server.tick()
		self.assertEqual(ERROR_STATE, read_state()["vms"]["Windows"]["state"])
		self.assertIn("wn clipboard on", read_state()["vms"]["Windows"]["detail"])

	def test_stops_serving_and_reading_the_pasteboard_when_the_config_turns_it_off(self):
		self.server.tick()
		self.assertIsNotNone(self.server.endpoints["Windows"].listener)
		remove_vm_setting("Windows", "clipboard")
		os.utime(self.config_file(), ns=(1, 1))
		self.pasteboard.copy("secret")
		self.server.tick()
		self.assertEqual({}, self.server.endpoints)
		self.assertEqual(0, self.pasteboard.reads)
		self.assertEqual({}, read_state()["vms"])

	def test_writes_no_state_file_once_stopping(self):
		self.server.tick()
		self.server.stopping.set()
		os.remove(state_path())
		self.clock.advance(STATE_REFRESH_SECONDS)
		self.server.tick()
		self.assertFalse(os.path.exists(state_path()))

	def test_stop_ends_a_send_that_a_full_guest_blocks(self):
		self.server.tick()
		guest = self.connect()
		guest.recv(len(ACCEPTED))
		self.server.start()
		self.pasteboard.copy("x" * (MAX_TEXT_BYTES - 64))
		time.sleep(0.5)
		started = time.monotonic()
		self.server.stop()
		self.assertLess(time.monotonic() - started, 2)
		self.assertFalse(self.server.thread.is_alive())

	def test_writes_a_state_file_with_the_protocol_and_removes_it_on_stop(self):
		self.server.tick()
		state = read_state()
		self.assertEqual(PROTOCOL_VERSION, state["protocol"])
		self.server.stop()
		self.assertEqual({"vms": {}}, read_state())


class FakeRunner:
	def __init__(self, backend):
		self.backend = backend
		self.scripts = []

	def run_json(self, script, params=None, timeout=None, label=None):
		self.scripts.append((script, params))
		return {"compiled": True, "running": 1}


class CommandsTest(HomeTestCase):
	def setUp(self):
		super().setUp()
		write_one_vm_config(self.home.name)
		self.backend = FakeBackend()
		self.output = io.StringIO()
		self.clock = FakeClock()
		self.events = []
		self.installed = True
		self.running = True
		self.state = {"vms": {}}

	def commands(self, **changes):
		values = dict(
			agent_installed=lambda: self.installed,
			agent_running=lambda: self.running,
			install_agent=self.install_agent,
			start_agent=lambda output: self.events.append("start agent"),
			address_present=lambda: True,
			ensure_secret=lambda name: Secret(FIRST_PORT, TOKEN),
			read_state=lambda: self.state,
			clock=self.clock,
			sleep=self.clock.advance,
			wall_clock=lambda: 0,
		)
		values.update(changes)
		self.runner = None

		def runner_factory(backend):
			self.runner = FakeRunner(backend)
			return self.runner

		return ClipboardCommands(load_config(), "Windows", self.backend, self.output, runner_factory=runner_factory, **values)

	def install_agent(self):
		self.events.append("install agent")
		return "/fake/com.wn.agent.plist"

	def test_on_installs_the_helper_writes_the_config_and_waits_for_windows(self):
		self.state = {"protocol": PROTOCOL_VERSION, "updated": utc_now(), "vms": {"Windows": {"state": CONNECTED_STATE, "clients": 1}}}
		commands = self.commands(wall_clock=time.time)
		commands.turn_on()
		script, params = self.runner.scripts[0]
		self.assertEqual(guest_file(INSTALL_SCRIPT).decode("utf-8"), script)
		self.assertEqual(guest_file(HELPER_SOURCE), base64.b64decode(params["source"]))
		self.assertEqual({"host": "192.168.64.1", "port": FIRST_PORT, "token": TOKEN}, {key: params[key] for key in ("host", "port", "token")})
		self.assertTrue(load_config().vm("Windows").clipboard)
		self.assertEqual(["start agent"], self.events)
		self.assertIn("Clipboard sharing is on for Windows. Text you copy on the Mac now reaches Windows", self.output.getvalue())

	def test_on_restarts_an_agent_that_writes_no_clipboard_state_before_the_config_changes(self):
		def install_agent():
			self.events.append(("install agent", load_config().vm("Windows").clipboard))
			return "/fake/com.wn.agent.plist"

		commands = self.commands(install_agent=install_agent)
		commands.turn_on()
		self.assertEqual([("install agent", False), "start agent"], self.events)
		self.assertIn("older than this wn", self.output.getvalue())
		self.assertIn("has not connected within", self.output.getvalue())

	def test_on_installs_a_missing_agent(self):
		self.installed = False
		self.running = False
		self.commands().turn_on()
		self.assertEqual(["install agent", "start agent"], self.events)

	def test_on_refuses_a_stopped_vm_and_changes_nothing(self):
		self.backend.state = "stopped"
		with self.assertRaisesRegex(ClipboardError, "VM 'Windows' is stopped. Run wn start"):
			self.commands().turn_on()
		self.assertFalse(load_config().vm("Windows").clipboard)
		self.assertIsNone(self.runner.scripts[0] if self.runner.scripts else None)

	def test_on_refuses_without_the_host_address(self):
		with self.assertRaisesRegex(ClipboardError, "Shared Network"):
			self.commands(address_present=lambda: False).turn_on()

	def test_off_removes_the_setting_the_secret_and_the_helper(self):
		update_vm_settings("Windows", {"clipboard": True})
		ensure_secret("Windows", can_bind=lambda port: True)
		self.commands().turn_off()
		self.assertNotIn("clipboard", json.load(open(self.config_file()))["vms"]["Windows"])
		self.assertIsNone(read_secret("Windows"))
		self.assertEqual(guest_file(REMOVE_SCRIPT).decode("utf-8"), self.runner.scripts[0][0])
		self.assertIn("removed from Windows", self.output.getvalue())

	def test_off_with_a_stopped_vm_keeps_the_helper_and_says_how_to_remove_it(self):
		update_vm_settings("Windows", {"clipboard": True})
		self.backend.state = "stopped"
		self.commands().turn_off()
		self.assertEqual([], self.runner.scripts)
		self.assertFalse(load_config().vm("Windows").clipboard)
		self.assertIn("Run wn clipboard off while the VM runs", self.output.getvalue())


	def test_off_while_windows_starts_says_it_is_off_and_how_to_remove_the_helper(self):
		update_vm_settings("Windows", {"clipboard": True})
		ensure_secret("Windows", can_bind=lambda port: True)
		self.backend.ip_address = None
		with self.assertRaisesRegex(ClipboardError, "Clipboard sharing is off for Windows, but wn could not remove wn-clipboard from Windows: Windows is still starting.*Run wn clipboard off again"):
			self.commands().turn_off()
		self.assertFalse(load_config().vm("Windows").clipboard)
		self.assertIsNone(read_secret("Windows"))
		self.assertEqual([], self.runner.scripts)

	def test_off_when_the_remove_script_fails_says_it_is_off(self):
		update_vm_settings("Windows", {"clipboard": True})
		failure = GuestError("the clipboard remove script failed in Windows with exit code 1")
		with mock.patch.object(FakeRunner, "run_json", side_effect=failure):
			with self.assertRaisesRegex(ClipboardError, "Clipboard sharing is off for Windows, but wn could not remove wn-clipboard from Windows: the clipboard remove script failed"):
				self.commands().turn_off()
		self.assertFalse(load_config().vm("Windows").clipboard)


	def test_hints_name_the_command_that_started_wn(self):
		update_vm_settings("Windows", {"clipboard": True})
		self.backend.state = "stopped"
		with mock.patch("wn.invocation._command", "python3 -m wn"):
			self.commands().turn_off()
			with self.assertRaisesRegex(ClipboardError, "Run python3 -m wn start, wait until Windows has started, then run python3 -m wn clipboard on again"):
				self.commands().turn_on()
		self.assertIn("Run python3 -m wn clipboard off while the VM runs", self.output.getvalue())


class ConfigAndAgentTest(HomeTestCase):
	def test_clipboard_is_a_vm_setting_that_gives_the_agent_work(self):
		write_one_vm_config(self.home.name, vm={"battery_sync": False, "clipboard": True})
		config = load_config()
		self.assertTrue(config.vm("Windows").clipboard)
		self.assertTrue(agent_has_work(config))

	def test_clipboard_must_be_a_boolean(self):
		write_one_vm_config(self.home.name, vm={"clipboard": "yes"})
		with self.assertRaisesRegex(ConfigError, "'clipboard' has the wrong type"):
			load_config()

	def test_remove_vm_setting_keeps_the_others_and_ignores_a_missing_setting(self):
		write_one_vm_config(self.home.name, vm={"camera": True, "clipboard": True})
		remove_vm_setting("Windows", "clipboard")
		remove_vm_setting("Windows", "clipboard")
		remove_vm_setting("Other", "clipboard")
		self.assertEqual({"camera": True}, json.load(open(self.config_file()))["vms"]["Windows"])

	def test_status_line(self):
		write_one_vm_config(self.home.name, vm={"clipboard": True})
		settings = load_config().vm("Windows")
		self.assertEqual("Clipboard: off in the config", agent.clipboard_line(load_config().vm("Other"), "Other", True))
		self.assertEqual("Clipboard: not served, the agent is not running", agent.clipboard_line(settings, "Windows", False))
		self.assertEqual("Clipboard: no state yet", agent.clipboard_line(settings, "Windows", True))
		os.makedirs(os.path.dirname(state_path()))
		with open(state_path(), "w") as handle:
			json.dump({"protocol": PROTOCOL_VERSION, "vms": {"Windows": {"state": CONNECTED_STATE, "detail": "1 Windows session"}}}, handle)
		self.assertEqual("Clipboard: Mac to Windows, 1 Windows session", agent.clipboard_line(settings, "Windows", True))

	def test_delete_removes_the_vm_token(self):
		write_one_vm_config(self.home.name, vm={"clipboard": True})
		ensure_secret("Windows", can_bind=lambda port: True)
		labels = [item.label for item in vm_delete.plan_delete("Windows", load_config(), FakeBackend(), in_utm=False)]
		self.assertIn("the clipboard token {}".format(secret_path("Windows")), labels)


if __name__ == "__main__":
	unittest.main()
