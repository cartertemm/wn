"""Send the text copied on the Mac to Windows: the per-VM secret, the Mac pasteboard reader, and the server that the wn agent runs.

UTM copies Windows text to the Mac in every mode, but copies Mac text to Windows only while the VM's window has focus, so a
headless VM never gets it. The agent fills that gap: wn-clipboard.exe runs in each Windows session, connects to the agent, and
puts each text the Mac copies on the Windows clipboard.

The protocol: the guest sends ``wn-clipboard 1 TOKEN\\n`` and the Mac answers ``ok\\n``. Then the Mac sends frames: ``T`` with a
4-byte big-endian length and UTF-8 text, or ``P`` alone every PING_SECONDS so each side notices a dead connection.
"""

import ctypes
import ctypes.util
import dataclasses
import json
import os
import secrets
import select
import socket
import struct
import threading
import time
from typing import Dict, List, Optional

from wn.config import config_path, load_config
from wn.errors import WnError
from wn.share_sftp import can_bind, host_address_present, remove_file, utc_now, write_private_file
from wn.shares import HOST_ADDRESS, SUPPORT_DIRECTORY

CLIPBOARD_COMMAND = "clipboard"
FIRST_PORT = 47421
LAST_PORT = 47520
DIRECTORY_NAME = "clipboard"
SECRETS_DIRECTORY_NAME = "secrets"
STATE_FILE_NAME = "state.json"
SECRET_SUFFIX = ".json"
PROTOCOL_VERSION = 1
GREETING = "wn-clipboard"
ACCEPTED = b"ok\n"
TOKEN_BYTES = 32
TEXT_FRAME = b"T"
PING_FRAME = b"P"
LENGTH_FORMAT = ">I"
MAX_TEXT_BYTES = 4 * 1024 * 1024
HANDSHAKE_MAX_BYTES = 256
HANDSHAKE_TIMEOUT_SECONDS = 10
PING_SECONDS = 15
SEND_TIMEOUT_SECONDS = 5
TICK_SECONDS = 0.25
IDLE_TICK_SECONDS = 2
STATE_REFRESH_SECONDS = 10
WAKE_GAP_SECONDS = 30
LISTEN_BACKLOG = 4
THREAD_STOP_SECONDS = 5
LOG_PREFIX = "clipboard: "
LISTENING_STATE = "listening"
CONNECTED_STATE = "connected"
WAITING_STATE = "waiting"
ERROR_STATE = "error"
NETWORK_DOWN_DETAIL = "{} is not on this Mac yet. It appears while a VM with Shared Network runs".format(HOST_ADDRESS)
NO_SECRET_DETAIL = "{} is missing. Run wn clipboard on again"
CONFIG_NOT_READ = object()
PASTEBOARD_TEXT_TYPE = b"public.utf8-plain-text"
PASTEBOARD_FILE_TYPE = b"public.file-url"
APPKIT_PATH = "/System/Library/Frameworks/AppKit.framework/AppKit"


class ClipboardError(WnError):
	"""Raised when the clipboard secret, the Mac pasteboard, or a clipboard command fails."""


@dataclasses.dataclass(frozen=True)
class Secret:
	port: int
	token: str


def clipboard_directory():
	return os.path.expanduser(os.path.join(SUPPORT_DIRECTORY, DIRECTORY_NAME))


def secrets_directory():
	return os.path.join(clipboard_directory(), SECRETS_DIRECTORY_NAME)


def secret_path(vm_name):
	return os.path.join(secrets_directory(), vm_name + SECRET_SUFFIX)


def state_path():
	return os.path.join(clipboard_directory(), STATE_FILE_NAME)


def read_secret(vm_name):
	"""Return the port and token of VM ``vm_name``, or None when its secret file is missing or damaged."""
	try:
		with open(secret_path(vm_name), encoding="utf-8") as handle:
			values = json.load(handle)
		return Secret(int(values["port"]), str(values["token"]))
	except (OSError, ValueError, KeyError, TypeError):
		return None


def _used_ports(directory):
	ports = set()
	try:
		names = os.listdir(directory)
	except FileNotFoundError:
		return ports
	for name in names:
		if name.endswith(SECRET_SUFFIX):
			secret = read_secret(name[:-len(SECRET_SUFFIX)])
			if secret is not None:
				ports.add(secret.port)
	return ports


def ensure_secret(vm_name, can_bind=can_bind, new_token=secrets.token_hex):
	"""Return the secret of VM ``vm_name``. Make one with a free port and a new token when it has none."""
	secret = read_secret(vm_name)
	if secret is not None:
		return secret
	directory = secrets_directory()
	os.makedirs(clipboard_directory(), mode=0o700, exist_ok=True)
	os.makedirs(directory, mode=0o700, exist_ok=True)
	used = _used_ports(directory)
	for port in range(FIRST_PORT, LAST_PORT + 1):
		if port not in used and can_bind(port):
			secret = Secret(port, new_token(TOKEN_BYTES))
			write_private_file(secret_path(vm_name), json.dumps(dataclasses.asdict(secret)))
			return secret
	raise ClipboardError("no free port from {} to {} on {}".format(FIRST_PORT, LAST_PORT, HOST_ADDRESS))


def remove_secret(vm_name):
	remove_file(secret_path(vm_name))


def read_state():
	"""Return the agent's clipboard state file, or an empty state when it is missing or damaged."""
	try:
		with open(state_path(), encoding="utf-8") as handle:
			state = json.load(handle)
	except (OSError, ValueError):
		state = None
	if not isinstance(state, dict) or not isinstance(state.get("vms"), dict):
		return {"vms": {}}
	return state


def same_text(first, second):
	"""Return True when the texts differ at most in line endings. Windows uses CRLF and the Mac LF."""
	if first is None or second is None:
		return first is second
	return first.replace("\r\n", "\n") == second.replace("\r\n", "\n")


def text_frame(text):
	data = text.encode("utf-8")
	return TEXT_FRAME + struct.pack(LENGTH_FORMAT, len(data)) + data


class MacPasteboard:
	"""Reads the general pasteboard through the Objective-C runtime, so wn needs no PyObjC. Reading changeCount is cheap, so poll it and read the text only when it changes."""

	def __init__(self):
		self._ready = False

	def _load(self):
		if self._ready:
			return
		try:
			objc = ctypes.cdll.LoadLibrary(ctypes.util.find_library("objc"))
			ctypes.cdll.LoadLibrary(APPKIT_PATH)
		except (OSError, TypeError) as error:
			raise ClipboardError("cannot load the Objective-C runtime or AppKit: {}".format(error)) from None
		objc.objc_getClass.restype = ctypes.c_void_p
		objc.objc_getClass.argtypes = [ctypes.c_char_p]
		objc.sel_registerName.restype = ctypes.c_void_p
		objc.sel_registerName.argtypes = [ctypes.c_char_p]
		objc.objc_autoreleasePoolPush.restype = ctypes.c_void_p
		objc.objc_autoreleasePoolPop.argtypes = [ctypes.c_void_p]
		address = ctypes.cast(objc.objc_msgSend, ctypes.c_void_p).value

		def message(restype, *argtypes):
			return ctypes.CFUNCTYPE(restype, ctypes.c_void_p, ctypes.c_void_p, *argtypes)(address)

		self._objc = objc
		self._send_object = message(ctypes.c_void_p)
		self._send_integer = message(ctypes.c_long)
		self._send_bool_object = message(ctypes.c_bool, ctypes.c_void_p)
		self._send_utf8 = message(ctypes.c_char_p)
		self._send_object_object = message(ctypes.c_void_p, ctypes.c_void_p)
		self._send_object_cstring = message(ctypes.c_void_p, ctypes.c_char_p)
		self._ready = True

	def _selector(self, name):
		return self._objc.sel_registerName(name)

	def _general(self):
		return self._send_object(self._objc.objc_getClass(b"NSPasteboard"), self._selector(b"generalPasteboard"))

	def change_count(self):
		self._load()
		pool = self._objc.objc_autoreleasePoolPush()
		try:
			return self._send_integer(self._general(), self._selector(b"changeCount"))
		finally:
			self._objc.objc_autoreleasePoolPop(pool)

	def _string(self, value):
		return self._send_object_cstring(self._objc.objc_getClass(b"NSString"), self._selector(b"stringWithUTF8String:"), value)

	def has_file(self):
		"""Return whether the pasteboard holds a file, as a Finder copy does."""
		self._load()
		pool = self._objc.objc_autoreleasePoolPush()
		try:
			types = self._send_object(self._general(), self._selector(b"types"))
			return bool(types) and self._send_bool_object(types, self._selector(b"containsObject:"), self._string(PASTEBOARD_FILE_TYPE))
		finally:
			self._objc.objc_autoreleasePoolPop(pool)

	def text(self):
		"""Return the pasteboard's plain text, or None when it holds no text."""
		self._load()
		pool = self._objc.objc_autoreleasePoolPush()
		try:
			string = self._send_object_object(self._general(), self._selector(b"stringForType:"), self._string(PASTEBOARD_TEXT_TYPE))
			if not string:
				return None
			data = self._send_utf8(string, self._selector(b"UTF8String"))
			return None if data is None else data.decode("utf-8", "replace")
		finally:
			self._objc.objc_autoreleasePoolPop(pool)


@dataclasses.dataclass(eq=False)
class Client:
	sock: socket.socket
	connected_at: float
	buffer: bytes = b""
	accepted: bool = False


@dataclasses.dataclass
class VMEndpoint:
	vm_name: str
	secret: Optional[Secret]
	listener: Optional[socket.socket] = None
	clients: List[Client] = dataclasses.field(default_factory=list)
	state: Optional[str] = None
	detail: Optional[str] = None


class ClipboardServer:
	"""Serves the Mac clipboard to every VM in the config with clipboard on, and keeps that set in line with the config."""

	def __init__(self, log, pasteboard=None, config_file=None, host=HOST_ADDRESS, address_present=None, load=load_config,
			read_secret=read_secret, monotonic=time.monotonic, wall_clock=time.time, state_file=None):
		self.log = log
		self.pasteboard = pasteboard or MacPasteboard()
		self.config_file = config_file or config_path()
		self.host = host
		self.address_present = address_present or (lambda: host_address_present(host))
		self.load = load
		self.read_secret = read_secret
		self.monotonic = monotonic
		self.wall_clock = wall_clock
		self.state_file = state_file or state_path()
		self.stopping = threading.Event()
		self.thread = None
		self.endpoints: Dict[str, VMEndpoint] = {}
		self.config_mtime = CONFIG_NOT_READ
		self.config_error = None
		self.change_count = None
		self.last_sent = None
		self.next_ping = 0.0
		self.last_clocks = None
		self.last_state = None
		self.state_written_at = None
		self.logged = set()

	def _write(self, message):
		self.log.write(LOG_PREFIX + message + "\n")
		self.log.flush()

	def _write_once(self, message):
		"""Log ``message`` only the first time, so a lasting problem gives one line."""
		if message not in self.logged:
			self.logged.add(message)
			self._write(message)

	def _set(self, endpoint, state, detail):
		if (state, detail) == (endpoint.state, endpoint.detail):
			return
		endpoint.state = state
		endpoint.detail = detail
		self._write("{}: {}{}".format(endpoint.vm_name, state, ", " + detail if detail else ""))

	def _reload_config(self):
		try:
			mtime = os.stat(self.config_file).st_mtime_ns
		except FileNotFoundError:
			mtime = None
		if mtime == self.config_mtime:
			return
		if mtime is None:
			wanted = {}
		else:
			try:
				config = self.load(self.config_file)
			except WnError as error:
				if str(error) != self.config_error:
					self.config_error = str(error)
					self._write("cannot read the config, keeping the last good one: {}".format(error))
				return
			wanted = {name: self.read_secret(name) for name, settings in config.vms.items() if settings.clipboard}
		self.config_mtime = mtime
		self.config_error = None
		for name in list(self.endpoints):
			endpoint = self.endpoints[name]
			if name not in wanted or wanted[name] != endpoint.secret:
				self._close(endpoint)
				del self.endpoints[name]
		for name, secret in wanted.items():
			if name not in self.endpoints:
				self.endpoints[name] = VMEndpoint(name, secret)
		if not wanted:
			self.change_count = None
		elif self.change_count is None:
			self.change_count = self._read_change_count()

	def _close_client(self, endpoint, client):
		try:
			client.sock.close()
		except OSError:
			pass
		if client in endpoint.clients:
			endpoint.clients.remove(client)

	def _close(self, endpoint):
		for client in list(endpoint.clients):
			self._close_client(endpoint, client)
		if endpoint.listener is not None:
			endpoint.listener.close()
			endpoint.listener = None

	def _woke(self, now, wall):
		last = self.last_clocks
		self.last_clocks = (now, wall)
		return last is not None and (wall - last[1]) - (now - last[0]) > WAKE_GAP_SECONDS

	def _listen(self, endpoint):
		listener = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
		try:
			listener.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
			listener.bind((self.host, endpoint.secret.port))
			listener.listen(LISTEN_BACKLOG)
			listener.setblocking(False)
		except OSError as error:
			listener.close()
			self._set(endpoint, ERROR_STATE, "cannot listen on {}:{}: {}".format(self.host, endpoint.secret.port, error.strerror or error))
			return
		endpoint.listener = listener

	def _update_listeners(self):
		present = self.address_present()
		for endpoint in self.endpoints.values():
			if endpoint.secret is None:
				self._close(endpoint)
				self._set(endpoint, ERROR_STATE, NO_SECRET_DETAIL.format(secret_path(endpoint.vm_name)))
			elif not present:
				self._close(endpoint)
				self._set(endpoint, WAITING_STATE, NETWORK_DOWN_DETAIL)
			elif endpoint.listener is None:
				self._listen(endpoint)

	def _accept(self, endpoint, now):
		try:
			sock, _ = endpoint.listener.accept()
		except (BlockingIOError, InterruptedError):
			return
		except OSError as error:
			self._write_once("{}: accept failed: {}".format(endpoint.vm_name, error))
			return
		sock.settimeout(SEND_TIMEOUT_SECONDS)
		endpoint.clients.append(Client(sock, now))

	def _check_greeting(self, endpoint, client):
		"""Accept a client whose first line names this protocol and the VM's token. Close any other."""
		line, _, _ = client.buffer.partition(b"\n")
		parts = line.decode("ascii", "replace").strip().split(" ")
		expected = endpoint.secret.token.encode("ascii")
		if len(parts) == 3 and parts[0] == GREETING and parts[1] == str(PROTOCOL_VERSION) and secrets.compare_digest(parts[2].encode("ascii", "replace"), expected):
			try:
				client.sock.sendall(ACCEPTED)
			except OSError:
				self._close_client(endpoint, client)
				return
			client.accepted = True
			client.buffer = b""
			self.last_sent = None
			return
		self._write_once("{}: refused a connection with a wrong greeting or token".format(endpoint.vm_name))
		self._close_client(endpoint, client)

	def _read(self, endpoint, client):
		try:
			data = client.sock.recv(HANDSHAKE_MAX_BYTES)
		except (BlockingIOError, InterruptedError, socket.timeout):
			return
		except OSError:
			data = b""
		if not data or client.accepted:
			self._close_client(endpoint, client)
			return
		client.buffer += data
		if b"\n" in client.buffer:
			self._check_greeting(endpoint, client)
		elif len(client.buffer) >= HANDSHAKE_MAX_BYTES:
			self._close_client(endpoint, client)

	def _wait_for_sockets(self, timeout):
		"""Wait up to ``timeout`` for a new connection or client data, and handle what arrives."""
		owners = {}
		for endpoint in self.endpoints.values():
			if endpoint.listener is not None:
				owners[endpoint.listener] = (endpoint, None)
			for client in endpoint.clients:
				owners[client.sock] = (endpoint, client)
		if not owners:
			self.stopping.wait(timeout)
			return
		try:
			readable, _, _ = select.select(list(owners), [], [], timeout)
		except (OSError, ValueError):
			return
		now = self.monotonic()
		for sock in readable:
			endpoint, client = owners[sock]
			if client is None:
				self._accept(endpoint, now)
			elif client in endpoint.clients:
				self._read(endpoint, client)

	def _drop_slow_greetings(self, now):
		for endpoint in self.endpoints.values():
			for client in list(endpoint.clients):
				if not client.accepted and now - client.connected_at >= HANDSHAKE_TIMEOUT_SECONDS:
					self._close_client(endpoint, client)

	def _send(self, frame):
		"""Send ``frame`` to every accepted client and return how many got it."""
		sent = 0
		for endpoint in self.endpoints.values():
			for client in [client for client in endpoint.clients if client.accepted]:
				try:
					client.sock.sendall(frame)
					sent += 1
				except OSError:
					self._close_client(endpoint, client)
		return sent

	def _read_change_count(self):
		try:
			return self.pasteboard.change_count()
		except (ClipboardError, OSError) as error:
			self._write_once("cannot read the Mac pasteboard: {}".format(error))
			return None

	def _send_new_text(self):
		"""Send the Mac's text to Windows when the pasteboard changed. Text that UTM just copied from Windows comes back here, so skip the text that was sent last. Skip a copied file too: UTM would copy its name back from Windows and replace the file."""
		count = self._read_change_count()
		if count is None or count == self.change_count:
			return
		self.change_count = count
		try:
			text = self.pasteboard.text()
			file = self.pasteboard.has_file()
		except (ClipboardError, OSError) as error:
			self._write_once("cannot read the Mac pasteboard: {}".format(error))
			return
		if text and same_text(text, self.last_sent):
			return
		self.last_sent = None
		if not text or file:
			return
		frame = text_frame(text)
		if len(frame) > MAX_TEXT_BYTES:
			self._write_once("skipped a copied text longer than {} bytes".format(MAX_TEXT_BYTES))
			return
		if self._send(frame):
			self.last_sent = text

	def _update_states(self):
		for endpoint in self.endpoints.values():
			if endpoint.listener is None:
				continue
			count = sum(1 for client in endpoint.clients if client.accepted)
			if count:
				self._set(endpoint, CONNECTED_STATE, "{} Windows session{}".format(count, "" if count == 1 else "s"))
			else:
				self._set(endpoint, LISTENING_STATE, "{}:{}".format(self.host, endpoint.secret.port))

	def _write_state(self, now):
		"""Write the state file when it changes, and every STATE_REFRESH_SECONDS so commands can tell that this agent runs."""
		vms = {name: {"state": endpoint.state, "detail": endpoint.detail, "clients": sum(1 for client in endpoint.clients if client.accepted)} for name, endpoint in self.endpoints.items()}
		fresh = self.state_written_at is not None and now - self.state_written_at < STATE_REFRESH_SECONDS
		if (vms == self.last_state and fresh) or self.stopping.is_set():
			return
		directory = os.path.dirname(self.state_file)
		os.makedirs(directory, mode=0o700, exist_ok=True)
		write_private_file(self.state_file, json.dumps({"protocol": PROTOCOL_VERSION, "updated": utc_now(), "vms": vms}))
		self.last_state = vms
		self.state_written_at = now

	def tick(self, timeout=0.0):
		now = self.monotonic()
		self._reload_config()
		if self._woke(now, self.wall_clock()):
			self._write("the Mac woke from sleep. Listening again")
			for endpoint in self.endpoints.values():
				self._close(endpoint)
		self._update_listeners()
		self._wait_for_sockets(timeout)
		now = self.monotonic()
		self._drop_slow_greetings(now)
		if self.endpoints:
			self._send_new_text()
			if now >= self.next_ping:
				self._send(PING_FRAME)
				self.next_ping = now + PING_SECONDS
		self._update_states()
		self._write_state(now)

	def run(self):
		while not self.stopping.is_set():
			try:
				self.tick(TICK_SECONDS if self.endpoints else IDLE_TICK_SECONDS)
			except Exception as error:
				self._write_once("unexpected error, trying again: {}".format(error))
				self.stopping.wait(1)

	def start(self):
		self.thread = threading.Thread(target=self.run, daemon=True)
		self.thread.start()

	def stop(self):
		"""Stop the thread. Shut the client sockets first, so a send that a slow guest blocks ends at once."""
		self.stopping.set()
		for endpoint in list(self.endpoints.values()):
			for client in list(endpoint.clients):
				try:
					client.sock.shutdown(socket.SHUT_RDWR)
				except OSError:
					pass
		if self.thread is not None:
			self.thread.join(THREAD_STOP_SECONDS)
		for endpoint in list(self.endpoints.values()):
			self._close(endpoint)
		remove_file(self.state_file)
