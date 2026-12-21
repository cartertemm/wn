"""Guide the user when macOS blocks wn from UTM's files.

macOS 27 denies an app the files of another developer's app without asking. The user has to turn on a switch in System Settings.
macOS 26 and earlier ask, and have no such switch. There the user can give Full Disk Access after a denial.
"""

import collections
import contextlib
import errno
import fcntl
import json
import os
import subprocess
import time

from wn.appbundle import BUNDLE_NAME, app_path, reset_app_data_permission
from wn.battery_sync import BLOCKED_RETRY_SECONDS, FLAG_PRESENT, WRITE_INTERVAL_SECONDS, BatteryBlockedError
from wn.errors import WnError
from wn.invocation import wn_command
from wn.share_sftp import start_daemon_thread, write_private_file
from wn.utm_config import UTM_CONTAINER, UTM_GROUP_CONTAINER

STATE_FILE = os.path.join("~", "Library", "Application Support", "wn", "battery-state.json")
FIX_LOCK_FILE = os.path.join("~", "Library", "Application Support", "wn", "battery-fix.lock")
WRITTEN_STATE = "written"
BLOCKED_STATE = "blocked"
FAILED_STATE = "failed"
UNREAD_STATE = "unread"
NO_BATTERY_STATE = "no battery"
OPEN_PATH = "/usr/bin/open"
OSASCRIPT_PATH = "/usr/bin/osascript"
MACOS_26_DARWIN_VERSION = 25
AccessPage = collections.namedtuple("AccessPage", "url step dialog_step")
FILES_AND_FOLDERS = AccessPage(
	"x-apple.systempreferences:com.apple.settings.PrivacySecurity.extension?Privacy_FilesAndFolders",
	"Find {0} under Files & Folders and turn on its UTM switch.",
	"find {0}, and turn on its UTM switch.",
)
FULL_DISK_ACCESS = AccessPage(
	"x-apple.systempreferences:com.apple.settings.PrivacySecurity.extension?Privacy_AllFiles",
	"Turn on {0} under Full Disk Access. If it is not in the list, add it with the + button.",
	"and turn on {0} under Full Disk Access.",
)
PRIVACY_SETTINGS_NAME = "System Settings > Privacy & Security"
DIALOG_DELAY_SECONDS = 30
OPEN_SETTINGS_BUTTON = "Open Settings"
USER_CANCELED_ERROR = "(-128)"
DIALOG_SCRIPT = """tell current application to activate
display alert "Windows cannot see your Mac's battery level" message "macOS is blocking {app}. Choose {button}, {step}" buttons {{"Not Now", "{button}"}} default button "{button}" cancel button "Not Now"
"""
SECOND = 1
REPORT_TIMEOUT_SECONDS = WRITE_INTERVAL_SECONDS + 15
SWITCH_TIMEOUT_SECONDS = 10 * 60
TERMINAL_NAMES = {"Apple_Terminal": "Terminal", "iTerm.app": "iTerm", "vscode": "Visual Studio Code", "ghostty": "Ghostty", "WezTerm": "WezTerm", "WarpTerminal": "Warp"}
UNKNOWN_TERMINAL = "your terminal app"


def state_path():
	return os.path.expanduser(STATE_FILE)


def fix_lock_path():
	return os.path.expanduser(FIX_LOCK_FILE)


@contextlib.contextmanager
def fix_lock():
	"""Mark that a command is guiding the user. macOS drops the lock when the process ends, even after a crash. It is shared, so two commands can hold it."""
	with open(fix_lock_path(), "a") as handle:
		fcntl.flock(handle, fcntl.LOCK_SH)
		yield


def fix_running():
	with open(fix_lock_path(), "a") as handle:
		try:
			fcntl.flock(handle, fcntl.LOCK_EX | fcntl.LOCK_NB)
		except BlockingIOError:
			return True
	return False


def read_state():
	"""Return the state the agent wrote last, or an empty one."""
	try:
		with open(state_path()) as state_file:
			state = json.load(state_file)
	except (OSError, ValueError):
		return {}
	return state if isinstance(state, dict) else {}


def vm_state(vm_name, agent_pid, after=0):
	"""Return the VM's entry in the state file, or None when the agent with ``agent_pid`` has not written one since the Unix time ``after``."""
	state = read_state()
	if agent_pid is None or state.get("pid") != agent_pid or state.get("updated_unix", 0) < after:
		return None
	return state.get("vms", {}).get(vm_name)


def has_utm_switch():
	return int(os.uname().release.split(".")[0]) > MACOS_26_DARWIN_VERSION


def access_page():
	return FILES_AND_FOLDERS if has_utm_switch() else FULL_DISK_ACCESS


def dialog_script():
	return DIALOG_SCRIPT.format(app=BUNDLE_NAME, button=OPEN_SETTINGS_BUTTON, step=access_page().dialog_step.format(BUNDLE_NAME))


def _open_settings(run):
	run([OPEN_PATH, access_page().url], capture_output=True)


def ask_macos_again(run=subprocess.run, sleep=time.sleep):
	"""Clear the agent's saved permission, give the agent time to be denied again so macOS lists its current build, and open the Settings page. macOS 26 and earlier have no such permission, so only open the page there."""
	if has_utm_switch():
		reset_app_data_permission(run)
		sleep(BLOCKED_RETRY_SECONDS + SECOND)
	_open_settings(run)


def show_dialog(still_needed, run=subprocess.run, sleep=time.sleep):
	"""Ask the user to turn on the switch, and open the Settings page if they agree. Clearing the permission after the switch is on would block the battery again, and the dialog can stay open for hours, so do nothing when ``still_needed`` returns False. Return True when the user chose a button."""
	result = run([OSASCRIPT_PATH, "-e", dialog_script()], capture_output=True, text=True)
	if result.returncode == 0 and OPEN_SETTINGS_BUTTON in result.stdout and still_needed():
		ask_macos_again(run, sleep)
	return result.returncode == 0 or USER_CANCELED_ERROR in result.stderr


class AccessMonitor:
	"""Runs in the agent. Records whether each battery file could be written, and shows a dialog once when macOS blocks them.

	The dialog waits 30 s, so it does not appear while ``wn agent fix`` or ``wn setup`` guides the user in a terminal.
	An agent that was started in a terminal shows none, because macOS then blocks the terminal app and the switch of wn-agent has no effect.
	"""

	def __init__(self, fix_running, dialog=show_dialog, clock=time.monotonic, start_thread=start_daemon_thread, now=time.time, in_terminal=False):
		self.fix_running = fix_running
		self.dialog = dialog
		self.clock = clock
		self.start_thread = start_thread
		self.now = now
		self.in_terminal = in_terminal
		self.blocked_since = None
		self.dialog_answered = bool(read_state().get("dialog_shown"))
		self.dialog_started = self.dialog_answered

	def start(self):
		"""Record that this agent reports, before its first file access can make macOS ask the user a question."""
		self._write_state(None, {})

	def update(self, reading, errors):
		"""Take the result of one round of writes. ``errors`` maps each VM name to its exception, or None when the write worked.

		``reading`` is None when the Mac's battery could not be read. No file was written then, so that says nothing about the block.
		"""
		if any(isinstance(error, BatteryBlockedError) for error in errors.values()):
			self._blocked()
		elif reading is not None:
			self.blocked_since = None
			self.dialog_started = False
			self.dialog_answered = False
		self._write_state(reading, errors)

	def _blocked(self):
		now = self.clock()
		if self.blocked_since is None:
			self.blocked_since = now
		if self.in_terminal or self.dialog_started or now - self.blocked_since < DIALOG_DELAY_SECONDS or self.fix_running():
			return
		self.dialog_started = True
		self.start_thread(self._show_dialog)

	def _show_dialog(self):
		if self.dialog(self._dialog_needed):
			self.dialog_answered = True

	def _dialog_needed(self):
		return self.blocked_since is not None and not self.fix_running()

	def _write_state(self, reading, errors):
		vms = {}
		for name, error in errors.items():
			if reading is None:
				vms[name] = {"state": UNREAD_STATE, "detail": str(error)}
			elif error is None and not reading.flags & FLAG_PRESENT:
				vms[name] = {"state": NO_BATTERY_STATE}
			elif error is None:
				vms[name] = {"state": WRITTEN_STATE, "percent": reading.percent}
			else:
				vms[name] = {"state": BLOCKED_STATE if isinstance(error, BatteryBlockedError) else FAILED_STATE, "detail": str(error)}
		os.makedirs(os.path.dirname(state_path()), exist_ok=True)
		write_private_file(state_path(), json.dumps({"pid": os.getpid(), "updated_unix": self.now(), "dialog_shown": self.dialog_answered, "in_terminal": self.in_terminal, "vms": vms}))


def _wait_until(check, timeout, sleep, clock):
	deadline = clock() + timeout
	while True:
		result = check()
		if result or clock() >= deadline:
			return result
		sleep(SECOND)


class BatteryFix:
	"""``wn agent fix``: find out from the agent whether macOS blocks the battery files, and guide the user until it does not."""

	def __init__(self, output, agent_pid, run=subprocess.run, sleep=time.sleep, clock=time.monotonic, now=time.time):
		self.output = output
		self.agent_pid = agent_pid
		self.run_command = run
		self.sleep = sleep
		self.clock = clock
		self.now = now
		self.started = None

	def _states(self, vm_names):
		"""Return the states that the agent wrote after this command started. An older one can say that the battery works when it no longer does."""
		return [vm_state(name, self.agent_pid(), self.started) for name in vm_names]

	def _print(self, line):
		self.output.write(line + "\n")
		self.output.flush()

	def run(self, vm_names, interactive):
		"""Return True when every VM gets the battery level of the Mac. One switch covers all VMs, so guide the user once."""
		self.started = self.now()
		self._print("Checking the battery...")
		try:
			_wait_until(lambda: all(self._states(vm_names)), REPORT_TIMEOUT_SECONDS, self.sleep, self.clock)
			if interactive and self._may_wait_for_an_answer(vm_names):
				self._print("macOS may be asking whether {} may access UTM's data. Look for that question and choose Allow.".format(BUNDLE_NAME))
				self._print("Waiting for you. Press Ctrl+C to skip this.")
				_wait_until(lambda: any(self._states(vm_names)), SWITCH_TIMEOUT_SECONDS, self.sleep, self.clock)
		except KeyboardInterrupt:
			self._print("\nSkipped the battery check. Run {} agent fix to check again".format(wn_command()))
			return False
		blocked = [name for name, state in zip(vm_names, self._states(vm_names)) if state and state["state"] == BLOCKED_STATE]
		if blocked and interactive and not read_state().get("in_terminal"):
			self._guide(blocked)
		return all([self._report(name, state, interactive) for name, state in zip(vm_names, self._states(vm_names))])

	def _may_wait_for_an_answer(self, vm_names):
		"""On macOS 26 and earlier, the agent cannot write any report while macOS asks the user about its first file access. An agent from before ``AccessMonitor`` never writes its PID to the state file."""
		agent_pid = self.agent_pid()
		return not has_utm_switch() and agent_pid is not None and read_state().get("pid") == agent_pid and not any(self._states(vm_names))

	def _report(self, vm_name, state, interactive):
		if not state:
			self._print("The wn agent has not reported on the battery of {}. Restart it with {} agent --install".format(vm_name, wn_command()))
		elif state["state"] in (FAILED_STATE, UNREAD_STATE):
			self._print("The battery of {} does not work: {}".format(vm_name, state["detail"]))
		elif state["state"] == BLOCKED_STATE and read_state().get("in_terminal"):
			self._print("macOS is blocking the battery of {} because the wn agent runs in a terminal. Press Ctrl+C there, then run {} agent --install".format(vm_name, wn_command()))
		elif state["state"] == BLOCKED_STATE and interactive and not has_utm_switch():
			self._print("macOS is blocking the battery of {0}. If {1} is already on under Full Disk Access, run {2} agent --install to restart it. Otherwise, run {2} agent fix to try again".format(vm_name, BUNDLE_NAME, wn_command()))
		elif state["state"] == BLOCKED_STATE:
			self._print("macOS is blocking the battery of {}. Run {} agent fix {}".format(vm_name, wn_command(), "to try again" if interactive else "in a terminal"))
		elif state["state"] == NO_BATTERY_STATE:
			self._print("This Mac has no battery. {} has no battery level to show.".format(vm_name))
			return True
		else:
			self._print("The battery works. {} shows {}%.".format(vm_name, state["percent"]))
			return True
		return False

	def _unblocked(self, vm_names):
		"""An agent that restarts has no states yet, and a failed reading of the Mac's battery says nothing about the block. Neither counts as unblocked."""
		return all(state and state["state"] not in (BLOCKED_STATE, UNREAD_STATE) for state in self._states(vm_names))

	def _guide(self, vm_names):
		try:
			with fix_lock():
				self._print("macOS is blocking the battery. Opening System Settings...")
				ask_macos_again(self.run_command, self.sleep)
				self._print(access_page().step.format(BUNDLE_NAME))
				if not has_utm_switch():
					self._print("{} is at {}".format(BUNDLE_NAME, app_path()))
				self._print("Waiting for you. Press Ctrl+C to skip this.")
				_wait_until(lambda: self._unblocked(vm_names), SWITCH_TIMEOUT_SECONDS, self.sleep, self.clock)
		except KeyboardInterrupt:
			self._print("")


def terminal_name():
	return TERMINAL_NAMES.get(os.environ.get("TERM_PROGRAM"), UNKNOWN_TERMINAL)


def is_blocked(directory):
	"""Return True when macOS denies this process the contents of ``directory``."""
	try:
		os.listdir(directory)
	except OSError as error:
		return error.errno == errno.EPERM
	return False


def is_utm_folder(directory):
	path = os.path.realpath(directory)
	roots = [os.path.realpath(os.path.expanduser(root)) for root in (UTM_CONTAINER, UTM_GROUP_CONTAINER)]
	return any(os.path.commonpath([path, root]) == root for root in roots)


def require_utm_folders(bundle_directory, output, interactive, run=subprocess.run, sleep=time.sleep, clock=time.monotonic):
	"""Make sure this terminal may use UTM's folders, before setup downloads anything. Guide the user, or raise WnError when they cannot be asked.

	The UTM switch does not cover a bundle directory outside UTM's folders, so raise WnError at once when macOS blocks that one.
	"""
	directories = [os.path.expanduser(path) for path in (bundle_directory, UTM_GROUP_CONTAINER)]
	terminal = terminal_name()
	if not is_utm_folder(directories[0]) and is_blocked(directories[0]):
		raise WnError("macOS is blocking {0} from {1}. Open {2} and give {0} access to that folder. Then run {3} setup again".format(terminal, directories[0], PRIVACY_SETTINGS_NAME, wn_command()))

	def allowed():
		return not any(is_blocked(directory) for directory in directories)

	if allowed():
		return
	error = WnError("macOS is blocking {} from UTM's files. Open {}. {} Then run {} setup again".format(terminal, PRIVACY_SETTINGS_NAME, access_page().step.format(terminal), wn_command()))
	if not interactive:
		raise error
	_open_settings(run)
	output.write("macOS is blocking {0} from UTM's files, and setup needs them. Opening System Settings...\n{2}\nWaiting for you. If macOS closes {0}, open it and run {1} setup again.\n".format(terminal, wn_command(), access_page().step.format(terminal)))
	output.flush()
	if not _wait_until(allowed, SWITCH_TIMEOUT_SECONDS, sleep, clock):
		raise error
	output.write("Done. Setup can use UTM's files now.\n")
