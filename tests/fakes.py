"""Test doubles and helpers shared by the tests."""

import json
import os
import socket
import subprocess
import sys
import tempfile
import unittest
from contextlib import contextmanager
from types import SimpleNamespace
from unittest import mock

from wn.appbundle import CLANG_PATH
from wn.backend import Backend, VMStatus
from wn.backends.utm import UnknownVMError, UTMCtlError
from wn.shares import FIRST_PORT, MAC_TO_VM


def pin_wn_command(command="wn"):
	"""Make the hints in this test module name ``command``, whatever started the tests. Call it from setUpModule."""
	patcher = mock.patch("wn.invocation._command", command)
	patcher.start()
	unittest.addModuleCleanup(patcher.stop)


def write_config(home, values):
	"""Write ``values`` as the config file."""
	directory = os.path.join(home, ".config", "wn")
	os.makedirs(directory, exist_ok=True)
	with open(os.path.join(directory, "config.json"), "w") as config_file:
		json.dump(values, config_file)


def write_one_vm_config(home, name="Windows", vm=None, **settings):
	"""Write a config with one VM ``name``, its settings from ``vm``, set as default_vm, and the top-level ``settings``."""
	write_config(home, dict(settings, default_vm=name, vms={name: vm or {}}))


SHORT_TEMPORARY_ROOT = "/tmp"


def short_temporary_directory():
	"""Return a temporary directory short enough for a home whose QMP socket paths fit in sun_path."""
	return tempfile.TemporaryDirectory(dir=SHORT_TEMPORARY_ROOT)


def clang_works():
	"""Return True when clang runs, so the camera tests can build their C code."""
	try:
		return subprocess.run([CLANG_PATH, "--version"], capture_output=True).returncode == 0
	except OSError:
		return False


def share_item(**changes):
	item = {
		"name": "Projects",
		"vm": "Windows",
		"direction": MAC_TO_VM,
		"mac_path": "/Users/c/Projects",
		"vm_path": "C:\\Users\\c\\Projects",
		"read_only": False,
		"port": FIRST_PORT,
	}
	item.update(changes)
	return item


class ShowError:
	"""A menu answer that raises ``error`` after the menu opens."""

	def __init__(self, error):
		self.error = error


class FakeTerminalMenu:
	"""Stands in for simple_term_menu.TerminalMenu. ``answer`` is the chosen index, a tuple of indexes, None when Enter chooses nothing, ``CANCEL``, an exception to raise before the menu opens, or a ShowError."""

	CANCEL = "cancel"

	def __init__(self, entries, answer, settings):
		if isinstance(answer, BaseException):
			raise answer
		self.entries = entries
		self.settings = settings
		self.chosen_accept_key = None
		self._answer = answer

	def show(self):
		if isinstance(self._answer, ShowError):
			raise self._answer.error
		if self._answer == self.CANCEL:
			return None
		self.chosen_accept_key = "enter"
		return None if self._answer == () else self._answer


@contextmanager
def fake_terminal_menu(*answers):
	"""Replace simple_term_menu and the terminal check so that each menu takes the next of ``answers``, and yield the list of opened menus."""
	menus = []
	remaining = list(answers)

	def open_menu(entries, **settings):
		menus.append(FakeTerminalMenu(entries, remaining.pop(0), settings))
		return menus[-1]

	with mock.patch.dict(sys.modules, {"simple_term_menu": SimpleNamespace(TerminalMenu=open_menu)}), mock.patch("wn.menu._check_terminal"):
		yield menus


class FakeClock:
	def __init__(self, now=0.0):
		self.now = now

	def __call__(self):
		return self.now

	def advance(self, seconds):
		self.now += seconds

	sleep = advance


def unused_port():
	with socket.socket() as probe:
		probe.bind(("127.0.0.1", 0))
		return probe.getsockname()[1]


class FakeBackend(Backend):
	def __init__(self, socket_path="/fake/qmp.sock", session_socket_path="/fake/qmp-session.sock", ip_address="192.168.64.5", state="running", in_utm=True, name="Windows"):
		self.calls = []
		self.name = name
		self.socket_path = socket_path
		self.session_socket_path = session_socket_path
		self.ip_address = ip_address
		self.state = state
		self.in_utm = in_utm
		self.files = {}
		self.on_exec = None

	def start(self):
		self.calls.append(("start",))
		if self.state not in ("stopped", "paused"):
			raise UTMCtlError("utmctl start failed with exit code 1: Operation not available.")
		self.state = "running"

	def stop(self, force=False):
		self.calls.append(("stop", force))
		if self.state != "running" and not (force and self.state == "paused"):
			raise UTMCtlError("utmctl stop failed with exit code 1: The virtual machine is not running.")
		self.state = "stopped"

	def status(self):
		self.calls.append(("status",))
		if not self.in_utm:
			raise UnknownVMError("UTM has no VM named '{}'".format(self.name))
		return VMStatus(name=self.name, state=self.state)

	def machines(self):
		return [("FAKE-UUID-" + self.name, self.state, self.name)] if self.in_utm else []

	def exists(self):
		self.calls.append(("exists",))
		return self.in_utm

	def delete(self):
		self.calls.append(("delete",))
		self.in_utm = False

	def ip(self):
		self.calls.append(("ip",))
		return self.ip_address

	def qmp_socket_path(self, session=False):
		self.calls.append(("qmp_socket_path", session))
		return self.session_socket_path if session else self.socket_path

	def pull_file(self, guest_path):
		self.calls.append(("pull_file", guest_path))
		if guest_path not in self.files:
			raise UTMCtlError("utmctl file failed with exit code 1: Error: cannot open file")
		return self.files[guest_path]

	def push_file(self, guest_path, data):
		self.calls.append(("push_file", guest_path))
		self.files[guest_path] = data.decode("utf-8")

	def exec_command(self, *argv):
		self.calls.append(("exec_command",) + argv)
		if self.on_exec is not None:
			self.on_exec(argv)


class FakeBackends:
	"""A backend factory: one FakeBackend per VM name, made on first use."""

	def __init__(self):
		self.backends = {}

	def __getitem__(self, name):
		if name not in self.backends:
			self.backends[name] = FakeBackend(name=name)
		return self.backends[name]

	def __call__(self, config, vm_name):
		return self[vm_name]


class RecordingQMPClient:
	"""Stands in for QMPClient. Every instance appends its commands to the shared ``log``."""

	def __init__(self, log):
		self.log = log

	def __call__(self, socket_path):
		self.log.append(("connect", socket_path))
		return self

	def __enter__(self):
		return self

	def __exit__(self, *exc_info):
		self.log.append(("close",))

	def execute(self, command, arguments=None):
		self.log.append((command, arguments))
		return {}
