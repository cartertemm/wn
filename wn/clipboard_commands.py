"""The clipboard command: turn Mac to Windows clipboard sharing on or off for a VM, and show its state."""

import base64
import os
import time

from wn.agent import LOG_PATH, clipboard_line, start_stopped_agent
from wn.backends.utm import UnknownVMError, UTMCtlError
from wn.clipboard import (
	CLIPBOARD_COMMAND,
	CONNECTED_STATE,
	PROTOCOL_VERSION,
	STATE_REFRESH_SECONDS,
	ClipboardError,
	ensure_secret,
	read_state,
	remove_secret,
)
from wn.config import load_config, remove_vm_setting, update_vm_settings, vm_hint
from wn.guest_runner import GuestError, GuestRunner
from wn.invocation import wn_command
from wn.setup import install_agent
from wn.share_commands import GUEST_AGENT_DOWN_MESSAGE, RUNNING_STATE, agent_is_installed, agent_is_running
from wn.share_sftp import host_address_present, seconds_since
from wn.shares import HOST_ADDRESS

GUEST_DIRECTORY = os.path.join(os.path.dirname(os.path.abspath(__file__)), "guest", "clipboard")
INSTALL_SCRIPT = "install.ps1"
REMOVE_SCRIPT = "remove.ps1"
HELPER_SOURCE = "wn-clipboard.cs"
INSTALL_TIMEOUT_SECONDS = 180
CONNECT_TIMEOUT_SECONDS = 30
AGENT_CHECK_SECONDS = 5
AGENT_STATE_MAX_AGE_SECONDS = 3 * STATE_REFRESH_SECONDS
POLL_SECONDS = 1
WINDOWS_LOG = "%TEMP%\\wn-clipboard.log"
STOPPED_MESSAGE = "VM '{}' is {}. Run {wn} start{}, wait until Windows has started, then run {wn} {} {} again"
NO_HOST_ADDRESS_MESSAGE = "{} is not on this Mac. Clipboard sharing needs the VM's network set to Shared Network in UTM. Change it in the VM's Network settings, restart the VM, then run {wn} {} on again"


def guest_file(name):
	with open(os.path.join(GUEST_DIRECTORY, name), "rb") as handle:
		return handle.read()


class ClipboardCommands:
	"""Runs the clipboard commands for one VM. The collaborators are parameters so tests can replace them."""

	def __init__(self, config, vm_name, backend, output, runner_factory=GuestRunner, agent_installed=agent_is_installed, agent_running=agent_is_running,
			install_agent=install_agent, start_agent=start_stopped_agent, address_present=host_address_present, ensure_secret=ensure_secret,
			read_state=read_state, clock=time.monotonic, sleep=time.sleep, wall_clock=time.time):
		self.config = config
		self.vm_name = vm_name
		self.backend = backend
		self.runner = runner_factory(backend)
		self.output = output
		self.agent_installed = agent_installed
		self.agent_running = agent_running
		self.install_agent = install_agent
		self.start_agent = start_agent
		self.address_present = address_present
		self.ensure_secret = ensure_secret
		self.read_state = read_state
		self.clock = clock
		self.sleep = sleep
		self.wall_clock = wall_clock

	def _print(self, line):
		self.output.write(line + "\n")

	def _windows_ready(self):
		"""Return None when Windows runs and its guest agent answers, or the VM's state when it does not run. Raise when the guest agent does not answer."""
		status = self.backend.status()
		if status.state != RUNNING_STATE:
			return status.state
		try:
			answers = self.backend.ip() is not None
		except UnknownVMError:
			raise
		except UTMCtlError:
			answers = False
		if not answers:
			raise ClipboardError(GUEST_AGENT_DOWN_MESSAGE)
		return None

	def _wait_for_state(self, done, timeout):
		"""Read the agent's state file every POLL_SECONDS until ``done`` accepts it or ``timeout`` passes. Return the last state."""
		deadline = self.clock() + timeout
		while True:
			state = self.read_state()
			if done(state) or self.clock() >= deadline:
				return state
			self.sleep(POLL_SECONDS)

	def _serves_clipboard(self, state):
		age = seconds_since(state.get("updated"), self.wall_clock())
		return state.get("protocol") == PROTOCOL_VERSION and age is not None and age < AGENT_STATE_MAX_AGE_SECONDS

	def _ensure_agent(self):
		"""Make sure the agent that serves the new setting runs this wn. An older agent reads a VM with the clipboard setting as invalid and stops serving it, so restart it before the config changes."""
		if not self.agent_installed():
			path = self.install_agent()
			self._print("Installed the wn agent and started it: {}".format(path))
			self._print("Log: {}. To remove it: {} agent --uninstall".format(os.path.expanduser(LOG_PATH), wn_command()))
			return
		if self.agent_running() and not self._serves_clipboard(self._wait_for_state(self._serves_clipboard, AGENT_CHECK_SECONDS)):
			path = self.install_agent()
			self._print("The running wn agent is older than this wn and cannot share the clipboard. Installed the new agent and restarted it: {}".format(path))

	def _connected(self, state):
		entry = state["vms"].get(self.vm_name)
		return isinstance(entry, dict) and entry.get("state") == CONNECTED_STATE

	def turn_on(self):
		state = self._windows_ready()
		if state is not None:
			raise ClipboardError(STOPPED_MESSAGE.format(self.vm_name, state, vm_hint(self.config, self.vm_name), CLIPBOARD_COMMAND, "on", wn=wn_command()))
		if not self.address_present():
			raise ClipboardError(NO_HOST_ADDRESS_MESSAGE.format(HOST_ADDRESS, CLIPBOARD_COMMAND, wn=wn_command()))
		self._ensure_agent()
		secret = self.ensure_secret(self.vm_name)
		params = {
			"source": base64.b64encode(guest_file(HELPER_SOURCE)).decode("ascii"),
			"host": HOST_ADDRESS,
			"port": secret.port,
			"token": secret.token,
		}
		self.runner.run_json(guest_file(INSTALL_SCRIPT).decode("utf-8"), params, timeout=INSTALL_TIMEOUT_SECONDS, label="the clipboard install script")
		update_vm_settings(self.vm_name, {"clipboard": True})
		self.start_agent(self.output)
		state = self._wait_for_state(self._connected, CONNECT_TIMEOUT_SECONDS)
		if self._connected(state):
			self._print("Clipboard sharing is on for {}. Text you copy on the Mac now reaches Windows. UTM already copies Windows text to the Mac.".format(self.vm_name))
			return
		self._print("Clipboard sharing is on for {}, but Windows has not connected within {} s. wn-clipboard starts when you sign in to Windows.".format(self.vm_name, CONNECT_TIMEOUT_SECONDS))
		self._print("Check it with {wn} {} status{}. The Windows side logs to {}.".format(CLIPBOARD_COMMAND, vm_hint(self.config, self.vm_name, option=True), WINDOWS_LOG, wn=wn_command()))

	def turn_off(self):
		remove_vm_setting(self.vm_name, "clipboard")
		remove_secret(self.vm_name)
		try:
			state = self._windows_ready()
			if state is None:
				self.runner.run_json(guest_file(REMOVE_SCRIPT).decode("utf-8"), {}, label="the clipboard remove script")
		except UnknownVMError:
			self._print("Clipboard sharing is off for {}. The VM is no longer in UTM.".format(self.vm_name))
			return
		except (ClipboardError, GuestError) as error:
			raise ClipboardError("Clipboard sharing is off for {}, but wn could not remove wn-clipboard from Windows: {}. It can no longer connect. Run {wn} {} off{} again to remove it".format(
				self.vm_name, error, CLIPBOARD_COMMAND, vm_hint(self.config, self.vm_name, option=True), wn=wn_command()))
		if state is not None:
			self._print("Clipboard sharing is off for {}. The VM is {}, so wn-clipboard stays in Windows, where it can no longer connect. Run {wn} {} off{} while the VM runs to remove it.".format(
				self.vm_name, state, CLIPBOARD_COMMAND, vm_hint(self.config, self.vm_name, option=True), wn=wn_command()))
			return
		self._print("Clipboard sharing is off for {}, and wn-clipboard is removed from Windows.".format(self.vm_name))

	def status(self):
		settings = load_config().vm(self.vm_name)
		self._print(clipboard_line(settings, self.vm_name, self.agent_running()))
