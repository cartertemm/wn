"""Guide the user when macOS blocks wn from UTM's files.

macOS 27 denies an app the files of another developer's app without asking. The user has to turn on a switch in System Settings.
"""

import errno
import json
import os
import subprocess
import time

from wn.appbundle import BUNDLE_NAME, reset_app_data_permission
from wn.battery_sync import BLOCKED_RETRY_SECONDS, WRITE_INTERVAL_SECONDS, BatteryBlockedError
from wn.errors import WnError
from wn.invocation import wn_command
from wn.share_sftp import remove_file, start_daemon_thread, write_private_file
from wn.utm_config import UTM_GROUP_CONTAINER

STATE_FILE = os.path.join("~", "Library", "Application Support", "wn", "battery-state.json")
FIX_PID_FILE = os.path.join("~", "Library", "Application Support", "wn", "battery-fix.pid")
WRITTEN_STATE = "written"
BLOCKED_STATE = "blocked"
FAILED_STATE = "failed"
OPEN_PATH = "/usr/bin/open"
OSASCRIPT_PATH = "/usr/bin/osascript"
FILES_AND_FOLDERS_URL = "x-apple.systempreferences:com.apple.settings.PrivacySecurity.extension?Privacy_FilesAndFolders"
FILES_AND_FOLDERS_NAME = "System Settings > Privacy & Security > Files & Folders"
DIALOG_DELAY_SECONDS = 30
OPEN_SETTINGS_BUTTON = "Open Settings"
DIALOG_SCRIPT = """tell current application to activate
display alert "Windows cannot see your Mac's battery level" message "macOS is blocking {app}. Choose {button}, find {app}, and turn on its UTM switch." buttons {{"Not Now", "{button}"}} default button "{button}" cancel button "Not Now"
""".format(app=BUNDLE_NAME, button=OPEN_SETTINGS_BUTTON)
SECOND = 1
REPORT_TIMEOUT_SECONDS = WRITE_INTERVAL_SECONDS + 15
SWITCH_TIMEOUT_SECONDS = 10 * 60
TERMINAL_NAMES = {"Apple_Terminal": "Terminal", "iTerm.app": "iTerm", "vscode": "Visual Studio Code", "ghostty": "Ghostty", "WezTerm": "WezTerm", "WarpTerminal": "Warp"}
UNKNOWN_TERMINAL = "your terminal app"


def state_path():
	return os.path.expanduser(STATE_FILE)


def fix_pid_path():
	return os.path.expanduser(FIX_PID_FILE)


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


def _open_settings(run):
	run([OPEN_PATH, FILES_AND_FOLDERS_URL], capture_output=True)


def ask_macos_again(run=subprocess.run, sleep=time.sleep):
	"""Clear the agent's saved permission, give the agent time to be denied again so macOS lists its current build, and open the Settings page."""
	reset_app_data_permission(run)
	sleep(BLOCKED_RETRY_SECONDS + SECOND)
	_open_settings(run)


def show_dialog(still_needed, run=subprocess.run, sleep=time.sleep):
	"""Ask the user to turn on the switch, and open the Settings page if they agree. Clearing the permission after the switch is on would block the battery again, and the dialog can stay open for hours, so do nothing when ``still_needed`` returns False."""
	result = run([OSASCRIPT_PATH, "-e", DIALOG_SCRIPT], capture_output=True, text=True)
	if result.returncode == 0 and OPEN_SETTINGS_BUTTON in result.stdout and still_needed():
		ask_macos_again(run, sleep)


class AccessMonitor:
	"""Runs in the agent. Records whether each battery file could be written, and shows a dialog once when macOS blocks them.

	The dialog waits 30 s, so it does not appear while ``wn agent fix`` or ``wn setup`` guides the user in a terminal.
	"""

	def __init__(self, fix_running, dialog=show_dialog, clock=time.monotonic, start_thread=start_daemon_thread, now=time.time):
		self.fix_running = fix_running
		self.dialog = dialog
		self.clock = clock
		self.start_thread = start_thread
		self.now = now
		self.blocked_since = None
		self.dialog_shown = bool(read_state().get("dialog_shown"))

	def update(self, percent, errors):
		"""Take the result of one round of writes. ``errors`` maps each VM name to its exception, or None when the write worked.

		``percent`` is None when the Mac's battery could not be read. No file was written then, so that says nothing about the block.
		"""
		if any(isinstance(error, BatteryBlockedError) for error in errors.values()):
			self._blocked()
		elif percent is not None:
			self.blocked_since = None
			self.dialog_shown = False
		self._write_state(percent, errors)

	def _blocked(self):
		now = self.clock()
		if self.blocked_since is None:
			self.blocked_since = now
		if self.dialog_shown or now - self.blocked_since < DIALOG_DELAY_SECONDS or self.fix_running():
			return
		self.dialog_shown = True
		self.start_thread(lambda: self.dialog(self._dialog_needed))

	def _dialog_needed(self):
		return self.blocked_since is not None and not self.fix_running()

	def _write_state(self, percent, errors):
		vms = {}
		for name, error in errors.items():
			if error is None:
				vms[name] = {"state": WRITTEN_STATE, "percent": percent}
			else:
				vms[name] = {"state": BLOCKED_STATE if isinstance(error, BatteryBlockedError) else FAILED_STATE, "detail": str(error)}
		os.makedirs(os.path.dirname(state_path()), exist_ok=True)
		write_private_file(state_path(), json.dumps({"pid": os.getpid(), "updated_unix": self.now(), "dialog_shown": self.dialog_shown, "vms": vms}))


def _wait_until(check, timeout, sleep, clock):
	deadline = clock() + timeout
	while True:
		result = check()
		if result or clock() >= deadline:
			return result
		sleep(SECOND)


class BatteryFix:
	"""``wn agent fix``: find out from the agent whether macOS blocks the battery file, and guide the user until it does not."""

	def __init__(self, output, agent_pid, run=subprocess.run, sleep=time.sleep, clock=time.monotonic, now=time.time):
		self.output = output
		self.agent_pid = agent_pid
		self.run_command = run
		self.sleep = sleep
		self.clock = clock
		self.now = now
		self.started = None

	def _state(self, vm_name):
		"""Return a state that the agent wrote after this command started. An older one can say that the battery works when it no longer does."""
		return vm_state(vm_name, self.agent_pid(), self.started)

	def _print(self, line):
		self.output.write(line + "\n")
		self.output.flush()

	def _unblocked(self, vm_name):
		"""Return the VM's state once macOS no longer blocks it. An agent that restarts has no state yet, so keep waiting for it."""
		state = self._state(vm_name)
		return state if state and state["state"] != BLOCKED_STATE else None

	def run(self, vm_name, interactive):
		"""Return True when Windows gets the battery level of the Mac."""
		self.started = self.now()
		self._print("Checking the battery...")
		state = _wait_until(lambda: self._state(vm_name), REPORT_TIMEOUT_SECONDS, self.sleep, self.clock)
		if not state:
			self._print("The wn agent has not reported on the battery. Restart it with {} agent --install".format(wn_command()))
			return False
		if state["state"] == BLOCKED_STATE:
			if not interactive:
				self._print("macOS is blocking the battery. Run {} agent fix in a terminal".format(wn_command()))
				return False
			state = self._guide(vm_name)
			if not state:
				return False
		if state["state"] == FAILED_STATE:
			self._print("The battery does not work: {}".format(state["detail"]))
			return False
		self._print("The battery works. {} shows {}%.".format(vm_name, state["percent"]))
		return True

	def _guide(self, vm_name):
		write_private_file(fix_pid_path(), "{}\n".format(os.getpid()))
		try:
			self._print("macOS is blocking the battery. Opening System Settings...")
			ask_macos_again(self.run_command, self.sleep)
			self._print("Find {} under Files & Folders and turn on its UTM switch.".format(BUNDLE_NAME))
			self._print("Waiting for you. Press Ctrl+C to skip this.")
			state = _wait_until(lambda: self._unblocked(vm_name), SWITCH_TIMEOUT_SECONDS, self.sleep, self.clock)
		except KeyboardInterrupt:
			state = None
			self._print("")
		finally:
			remove_file(fix_pid_path())
		if not state:
			self._print("The battery is still blocked. Run {} agent fix to try again".format(wn_command()))
		return state


def terminal_name():
	return TERMINAL_NAMES.get(os.environ.get("TERM_PROGRAM"), UNKNOWN_TERMINAL)


def is_blocked(directory):
	"""Return True when macOS denies this process the contents of ``directory``."""
	try:
		os.listdir(directory)
	except OSError as error:
		return error.errno == errno.EPERM
	return False


def require_utm_folders(bundle_directory, output, interactive, run=subprocess.run, sleep=time.sleep, clock=time.monotonic):
	"""Make sure this terminal may use UTM's folders, before setup downloads anything. Guide the user, or raise WnError when they cannot be asked."""
	directories = [os.path.expanduser(path) for path in (bundle_directory, UTM_GROUP_CONTAINER)]

	def allowed():
		return not any(is_blocked(directory) for directory in directories)

	if allowed():
		return
	terminal = terminal_name()
	error = WnError("macOS is blocking {} from UTM's files. Turn on its UTM switch in {}, then run {} setup again".format(terminal, FILES_AND_FOLDERS_NAME, wn_command()))
	if not interactive:
		raise error
	_open_settings(run)
	output.write("macOS is blocking {0} from UTM's files, and setup needs them. Opening System Settings...\nFind {0} under Files & Folders and turn on its UTM switch.\nWaiting for you. If macOS closes {0}, open it and run {1} setup again.\n".format(terminal, wn_command()))
	output.flush()
	if not _wait_until(allowed, SWITCH_TIMEOUT_SECONDS, sleep, clock):
		raise error
	output.write("Done. Setup can use UTM's files now.\n")
