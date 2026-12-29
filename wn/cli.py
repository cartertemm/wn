"""Command line interface for wn."""

import argparse
import contextlib
import difflib
import getpass
import json
import os
import shlex
import signal
import sys
import time

from wn import __version__, agent, keygrab, mouse, vm_delete, vm_rename
from wn.apps import APP_NAMES, APPS, DEFAULT_APP_NAMES, apps_named, check_replacements, screen_readers
from wn.backend import create_backend
from wn.backends.utm import DEFAULT_VM_NAME, PAUSED_STATE, RESUMING_STATE, RUNNING_STATE, STARTING_STATE, STOPPED_STATE, DuplicateVMError, UnknownVMError
from wn.battery_access import require_utm_folders
from wn.battery_file import BatteryFile, battery_file_path, prepare_battery_file
from wn.battery_sync import run_battery_command
from wn.clipboard import CLIPBOARD_COMMAND
from wn.clipboard_commands import ClipboardCommands
from wn.config import NO_VMS_MESSAGE, agent_has_work, check_vm_name, check_vm_name_case, config_path, load_config, load_config_skipping_bad_entries, resolve_vm_name, set_default_vm, update_vm_settings, vm_hint, vm_names
from wn.downloads import DEFAULT_DOWNLOADS_DIR, sha256_of_file
from wn.errors import WnError
from wn.invocation import wn_command
from wn.keymap import apply_to_keycode_table
from wn.keymap_commands import KEYMAP_COMMAND, list_keys, list_mappings, set_mapping, unset_mapping
from wn.keys import DEFAULT_HOLD_MS, INPUT_SEND_EVENT, combos_to_input_steps, send_input_steps
from wn.menu import MenuCanceledError, MenuUnavailableError, choose_many, choose_one
from wn.qmp import QMPConnectionError, QMPError, QMPUnreachableError, qmp_client_for
from wn.screendump import save_screenshot
from wn.setup import CAPS_LOCK_TARGET, DEFAULT_DISK_GIB, Installer, IsoReadError, SetupOptions, check_new_vm_name, check_no_running_vms
from wn.share_commands import ShareCommands
from wn.shares import LIST_COMMAND, REMOVE_COMMAND, SHARE_COMMAND, SUPPORT_DIRECTORY
from wn.text_input import text_to_combos
from wn.unattend import DEFAULT_EDITION, EDITIONS, PRIVACY_SETTING_NAMES, PRIVACY_SETTINGS, check_username, computer_name_for, privacy_label, username_for
from wn.utm_app import require_utm
from wn.utm_config import (
	BLOCK_AUDIO,
	BLOCK_BATTERY,
	BLOCK_CAMERA,
	BLOCK_EXTRA,
	BLOCK_QMP,
	BLOCK_RAMFB,
	BUNDLE_SUFFIX,
	DEFAULT_BUNDLE_DIRECTORY,
	DISPLAY_HARDWARE_CHOICES,
	FALLBACK_DISPLAY,
	WINDOW_DISPLAY,
	_bundle_vm_name,
	argument_units,
	battery_file_for_bundle,
	default_battery_file,
	display_hardware,
	set_headless,
	update_additional_arguments,
)
from wn.vm_size import memory_gb_text, parse_memory_gb, read_mac_hardware, size_rules

EXIT_SUCCESS = 0
EXIT_FAILURE = 1
DEFAULT_SCROLL_COUNT = 1
DEFAULT_STOP_TIMEOUT_SECONDS = 120
STOP_POLL_SECONDS = 2
FORCE_STOP_TIMEOUT_SECONDS = 10
ALREADY_RUNNING_STATES = (RUNNING_STATE, STARTING_STATE, RESUMING_STATE)
WAKE_DISPLAY_KEY = "shift"
WAKE_DISPLAY_SECONDS = 2
DISPLAY_ON = "on"
DISPLAY_OFF = "off"
NO_SOFTWARE_ANSWERS = ("0", "none")
APPS_QUESTION = "Install extra applications?"
START_QUESTION = "Which screen reader starts at sign-in?"
YES_ANSWERS = ("y", "yes")
NO_ANSWERS = ("n", "no")
CHOOSE_ANSWERS = ("c", "choose")
PRIVACY_QUESTION = "Turn off Windows tracking and data collection? (y = turn all off, n = keep all on, c = choose)"
PRIVACY_MENU_TITLE = "Windows tracking and data collection to turn off"
SETUP_CANCELED = "setup was canceled. No VM was created"
SHARE_DESCRIPTION = """Show a folder on the Mac as a live folder in Windows. dir-on-mac is the Mac folder. dir-on-vm is the Windows folder where it appears. Put a Windows path in single quotes so the Mac shell keeps the backslashes, for example:

  {wn} {share} ~/Projects 'C:\\Users\\you\\Projects'

Forward slashes also work, such as C:/Users/you/Projects. The folder that holds it must exist in Windows.

Run {wn} {list} to see the shares and their state, and {wn} {remove} NAME to stop sharing a folder."""
SHARE_EPILOG = """Limits:
  Windows writes reach the Mac about 5 s after a file is closed. Mac changes reach Windows in under a second.
  Windows apps that watch folders do not see Mac changes, so some apps need a manual refresh.
  ReadOnly and Hidden attributes, creation times, and alternate data streams are not kept.
  A rename that changes only the letter case fails.
  Mac names that end in a dot or a space, or names such as nul, cannot be opened in Windows.
  Mac symlinks do not appear in Windows.
  Paths longer than 260 characters need an app with long path support.
  While the Mac side cannot be reached (wn agent stopped, Mac asleep), file operations in the shared folder wait until it is back. Nothing is lost."""


OVERVIEW = """wn runs Windows 11 on your Mac and controls it from the terminal.

Get started:
  {wn} setup                     Create a Windows 11 VM and install it
  {wn} start                     Start Windows
  {wn} stop                      Shut down Windows
  {wn} status                    Show whether each VM is running

Use Windows:
  {wn} grab                      Send every Mac key press to Windows
  {wn} key ctrl+alt+del          Press key combinations
  {wn} type TEXT                 Type text
  {wn} screenshot FILE           Save the Windows screen as a PNG file
  {wn} display on                Give the VM a window (off: run it with no window)

Work with the Mac:
  {wn} share MAC-DIR VM-DIR      Show a Mac folder in Windows
  {wn} shares                    List the shared folders
  {wn} unshare NAME              Stop sharing a folder
  {wn} clipboard on              Send the text you copy on the Mac to Windows
  {wn} keymap set FROM TO        Make a Mac key reach Windows as another key

Manage VMs:
  {wn} list                      List the VMs and show the default VM
  {wn} default NAME              Make NAME the default VM
  {wn} rename OLD NEW            Rename a VM
  {wn} delete NAME               Delete a VM and its disk

Run {wn} --help to see every command.
Run {wn} COMMAND --help to see the options of one command.
"""


def build_parser():
	parser = argparse.ArgumentParser(prog="wn", description="Control a Windows VM from the terminal.")
	parser.add_argument("--version", action="version", version="wn " + __version__)
	subcommands = parser.add_subparsers(dest="command", metavar="command")
	subcommands.required = True
	vm_option = argparse.ArgumentParser(add_help=False)
	vm_option.add_argument("--vm", metavar="NAME", help="the VM to act on (default: default_vm from the config, or the only VM)")
	vm_filter = argparse.ArgumentParser(add_help=False)
	vm_filter.add_argument("--vm", metavar="NAME", help="show only this VM (default: every VM in the config)")
	vm_name = argparse.ArgumentParser(add_help=False)
	vm_name.add_argument("vm_argument", nargs="?", metavar="NAME", help="the VM to act on, the same as --vm")

	subcommands.add_parser("start", parents=[vm_option, vm_name], help="start the VM")
	stop = subcommands.add_parser("stop", parents=[vm_option, vm_name], help="shut down the VM")
	stop.add_argument("--force", action="store_true", help="power off at once instead of a clean shutdown")
	stop.add_argument("--timeout", type=int, metavar="SECONDS", help="how long to wait for Windows to shut down (default: {})".format(DEFAULT_STOP_TIMEOUT_SECONDS))
	stop.add_argument("--no-wait", action="store_true", help="request the shutdown and return at once")
	stop.add_argument("--force-after-timeout", action="store_true", help="power off if Windows is still running after the timeout")
	stop.add_argument("--yes", action="store_true", help="with --force, power off without asking first")
	stop.set_defaults(stop_parser=stop)
	subcommands.add_parser("status", parents=[vm_filter, vm_name], help="show whether the VMs are running")
	delete = subcommands.add_parser("delete", parents=[vm_option, vm_name], help="delete a VM and everything wn made for it on the Mac",
		description="Delete the VM in UTM with its disk, its QMP and camera sockets, its battery file, and its settings in the config. Also delete its share settings, keys, and logs, including its share client key. The shared Mac folders stay. With the last VM in the config, also remove the wn agent launch agent. With --all, delete every VM in the config, the wn agent, the folder {}, and the config file. With --cache, delete only the download cache.".format(SUPPORT_DIRECTORY))
	delete.add_argument("--yes", action="store_true", help="delete without asking first")
	scope = delete.add_mutually_exclusive_group()
	scope.add_argument("--all", action="store_true", help="delete every VM in the config, the wn agent, the folder {} with the download cache, the share files, and wn-agent.app, and the config file. Takes no NAME or --vm".format(SUPPORT_DIRECTORY))
	scope.add_argument("--cache", action="store_true", help="delete only the download cache {}. Takes no NAME or --vm".format(DEFAULT_DOWNLOADS_DIR))
	delete.set_defaults(delete_parser=delete)
	rename = subcommands.add_parser("rename", help="rename a VM in UTM and in wn. Stop every VM first",
		description="Rename the VM in UTM, its files on the Mac, and its settings, shares, and default VM setting in the config. UTM restarts, so every VM must be stopped first. The Windows computer name stays the same.")
	rename.add_argument("old", metavar="OLD", help="the name of the VM now")
	rename.add_argument("new", metavar="NEW", help="the new name")
	subcommands.add_parser("ip", parents=[vm_option, vm_name], help="print the guest IP address")
	subcommands.add_parser("list", help="list the VMs and show the default VM")
	default = subcommands.add_parser("default", help="show the default VM, or make NAME the default VM")
	default.add_argument("vm_argument", nargs="?", metavar="NAME", help="the VM to make the default. A VM that only UTM knows is added to the config")

	key = subcommands.add_parser("key", parents=[vm_option], help="press key combos, such as ctrl+alt+del or win+r")
	key.add_argument("combos", nargs="+", metavar="combo")
	_add_key_options(key)

	type_text = subcommands.add_parser("type", parents=[vm_option], help="type text with a US keyboard layout")
	type_text.add_argument("text")
	_add_key_options(type_text)

	_add_mouse_parser(subcommands, vm_option)

	screenshot = subcommands.add_parser("screenshot", parents=[vm_option], help="save the guest screen as a PNG file")
	screenshot.add_argument("output", metavar="OUTPUT", help="path of the image to write. It is always PNG, whatever the extension")

	grab = subcommands.add_parser("grab", parents=[vm_option, vm_name], help="send every key press on the Mac keyboard to the guest, including the Windows key")
	grab.add_argument("--start-released", action="store_true", help="start with the keyboard released, not grabbed")
	grab.add_argument("--release-hotkey", default=keygrab.DEFAULT_RELEASE_HOTKEY, metavar="MODIFIERS", help="comma separated modifiers that release and grab the keyboard (default: %(default)s)")
	grab.add_argument("--dry-run", action="store_true", help="print the QMP commands as JSON instead of sending them")
	_add_display_parser(subcommands, vm_option)
	_add_update_vm_args_parser(subcommands, vm_option)
	_add_setup_parser(subcommands)
	_add_agent_parser(subcommands, vm_filter)
	_add_battery_parser(subcommands, vm_option)
	_add_share_parsers(subcommands, vm_option, vm_filter)
	_add_clipboard_parser(subcommands, vm_option)
	_add_keymap_parser(subcommands)
	return parser


def _add_setup_parser(subcommands):
	setup = subcommands.add_parser("setup", help="create a Windows 11 VM in UTM and install it with no further input")
	setup.add_argument("--yes", action="store_true", help="do not ask questions. Use the flags and the defaults")
	setup.add_argument("--name", default=DEFAULT_VM_NAME, help="VM name in UTM (default: %(default)s)")
	setup.add_argument("--username", help="Windows user name (default: your Mac user name)")
	setup.add_argument("--password", default="", help="Windows password (default: none)")
	setup.add_argument("--cpus", type=int, help="number of CPU cores (default: the Mac's performance cores, up to 8)")
	setup.add_argument("--memory-mib", type=int, help="memory in MiB (default: half of the Mac's memory, from 4096 to 8192)")
	setup.add_argument("--disk-gib", type=int, default=DEFAULT_DISK_GIB, help="disk size in GiB (default: %(default)s)")
	setup.add_argument("--headless", action="store_true", help="create the VM without a display window")
	setup.add_argument("--software", default=",".join(DEFAULT_APP_NAMES), help="comma separated apps to install, or none. Apps: {} (default: %(default)s)".format(", ".join(APP_NAMES)))
	setup.add_argument("--start-screen-reader", metavar="NAME", type=str.lower, help="the screen reader that starts when you sign in, when setup installs more than one (default: ask, or the first one with --yes)")
	setup.add_argument("--edition", default=DEFAULT_EDITION, help="Windows 11 edition (default: %(default)s)")
	setup.add_argument("--no-battery", action="store_true", help="do not add the native battery: no firmware driver, no Secure Boot certificate, no NVDIMM, and no wn agent")
	setup.add_argument("--no-camera", action="store_true", help="do not show the Mac's camera to Windows as a USB webcam")
	setup.add_argument("--remap-capslock", action="store_true", help="map Caps Lock to keypad 0 so it works as the screen reader key")
	setup.add_argument("--privacy-off", action="store_true", help="turn off Windows location, Find my device, diagnostic data, inking and typing, advertising ID, and tailored experiences")
	setup.add_argument("--iso", metavar="PATH", help="install from this Windows ISO instead of downloading one")
	setup.add_argument("--downloads-dir", default=DEFAULT_DOWNLOADS_DIR, metavar="DIR", help="where to keep the downloaded ISOs and installers (default: %(default)s)")
	setup.add_argument("--output", metavar="DIR", default=DEFAULT_BUNDLE_DIRECTORY, help="directory for the bundle (default: %(default)s)")


def _add_agent_parser(subcommands, vm_filter):
	agent_parser = subcommands.add_parser("agent", help="write the Mac's battery status to the native battery in the guest")
	modes = agent_parser.add_mutually_exclusive_group()
	modes.add_argument("--once", action="store_true", help="print the battery status as JSON and exit")
	modes.add_argument("--install", action="store_true", help="start the agent at every login with a launchd agent in ~/Library/LaunchAgents")
	modes.add_argument("--uninstall", action="store_true", help="remove the launchd agent")
	actions = agent_parser.add_subparsers(dest="agent_command", metavar="action")
	start = actions.add_parser("start", help="start the launchd agent if it is installed, else run in the foreground until Ctrl+C")
	start.add_argument("--foreground", action="store_true", help=argparse.SUPPRESS)
	actions.add_parser("stop", help="stop the launchd agent, or the agent running in the foreground")
	actions.add_parser("status", parents=[vm_filter], help="show whether the agent is installed and running, and what it serves for each VM. Exits 1 when it is not running")
	actions.add_parser("fix", parents=[vm_filter], help="open the right page in System Settings when macOS blocks the battery, and wait until it works")
	agent_parser.set_defaults(agent_parser=agent_parser)


def _add_battery_parser(subcommands, vm_option):
	battery = subcommands.add_parser("battery", help="read or write the battery block that the guest firmware driver reads")
	actions = battery.add_subparsers(dest="battery_command", metavar="action")
	actions.required = True
	actions.add_parser("status", parents=[vm_option], help="read the battery block from the guest and print it")
	actions.add_parser("sync", parents=[vm_option], help="write the Mac's battery status to the guest once")
	set_parser = actions.add_parser("set", parents=[vm_option], help="write a fake battery status once, for testing. A running wn agent overwrites it within 30 s")
	set_parser.add_argument("--percent", type=int, required=True, help="charge level, 0 to 100")
	power = set_parser.add_mutually_exclusive_group()
	power.add_argument("--charging", action="store_true", help="on AC power and charging")
	power.add_argument("--discharging", action="store_true", help="on battery power (the default)")
	power.add_argument("--ac", action="store_true", help="on AC power, not charging")


def _add_share_parsers(subcommands, vm_option, vm_filter):
	share = subcommands.add_parser(SHARE_COMMAND, parents=[vm_option], help="show a Mac folder in Windows as a live folder",
		description=SHARE_DESCRIPTION.format(wn=wn_command(), share=SHARE_COMMAND, list=LIST_COMMAND, remove=REMOVE_COMMAND), epilog=SHARE_EPILOG, formatter_class=argparse.RawDescriptionHelpFormatter)
	share.add_argument("mac_dir", metavar="dir-on-mac", help="the Mac folder to share. It must exist")
	share.add_argument("vm_dir", metavar="dir-on-vm", help="the Windows folder where the share appears, such as 'C:\\Users\\you\\Mac'. It must be missing or empty. A drive alone, such as 'C:\\', is not allowed")
	share.add_argument("--read-only", action="store_true", help="Windows can read the files but not change them")
	share.add_argument("--name", help="name of the share (default: the Mac folder's name)")
	subcommands.add_parser(LIST_COMMAND, parents=[vm_filter], help="list the shared folders and their state", description="List the shared folders and their state on the Mac and in Windows.")
	remove = subcommands.add_parser(REMOVE_COMMAND, help="stop sharing a folder and remove it from Windows",
		description="Stop sharing a folder and remove it from Windows. The files stay on the Mac.")
	remove.add_argument("share", help="name of the share, as {} {} shows it".format(wn_command(), LIST_COMMAND))
	remove.add_argument("--vm", metavar="NAME", help="the VM of the share. Needed only for a share that exists only in Windows (default: the VM in the share's entry in the config)")
	remove.add_argument("--discard", action="store_true", help="only for a share that exists only in Windows: remove it even when its Windows cache holds files that never reached the Mac, and delete those files")


def _add_clipboard_parser(subcommands, vm_option):
	clipboard = subcommands.add_parser(CLIPBOARD_COMMAND, help="send the text you copy on the Mac to Windows, for a VM with no window",
		description="Send the text you copy on the Mac to the Windows clipboard. UTM copies Windows text to the Mac on its own, but copies Mac text to Windows only while the VM's window has focus, so a VM with no window needs this. "
		"wn clipboard on installs wn-clipboard in Windows, which runs in your Windows session and gets the text from the wn agent. Only plain text is sent.")
	actions = clipboard.add_subparsers(dest="clipboard_command", metavar="action")
	actions.required = True
	actions.add_parser("on", parents=[vm_option], help="install wn-clipboard in Windows and start sending the Mac's text. The VM must be running")
	actions.add_parser("off", parents=[vm_option], help="stop sending the Mac's text and remove wn-clipboard from Windows")
	actions.add_parser("status", parents=[vm_option], help="show whether Windows is connected")


def _add_keymap_parser(subcommands):
	keymap = subcommands.add_parser(KEYMAP_COMMAND, help="make Mac keys reach the VM as other keys, such as Caps Lock as keypad 0",
		description="Make Mac keys reach the VM as other keys. The key map works while a UTM window is in front, with the wn agent installed, and in wn grab.")
	actions = keymap.add_subparsers(dest="keymap_command", metavar="action")
	actions.add_parser("list", help="show the key mappings")
	actions.add_parser("keys", help="list the key names you can use with set")
	set_parser = actions.add_parser("set", help="map a Mac key to another key")
	set_parser.add_argument("source", metavar="FROM", help="the Mac key, as a wn key name, such as capslock")
	set_parser.add_argument("target", metavar="TO", help="the key the VM gets, such as kp_0")
	unset = actions.add_parser("unset", help="remove the mapping of a Mac key")
	unset.add_argument("source", metavar="FROM", help="the Mac key, as a wn key name")
	keymap.set_defaults(keymap_parser=keymap)


def _add_mouse_parser(subcommands, vm_option):
	mouse_parser = subcommands.add_parser("mouse", help="move the pointer, click, or scroll")
	actions = mouse_parser.add_subparsers(dest="mouse_action", metavar="action")
	actions.required = True
	dry_run = argparse.ArgumentParser(add_help=False)
	dry_run.add_argument("--dry-run", action="store_true", help="print the QMP commands as JSON instead of sending them")

	move = actions.add_parser("move", parents=[dry_run, vm_option], help="move the pointer to an absolute position")
	move.add_argument("x", type=int)
	move.add_argument("y", type=int)
	move.add_argument("--screen", metavar="WxH", help="treat X and Y as pixels on a screen of this size (default: screen_size from the config, else X and Y are 0..32767)")
	for action, help_text in (
		("click", "press and release a button"),
		("doubleclick", "click a button twice"),
		("down", "press a button and keep it down"),
		("up", "release a button"),
	):
		button_parser = actions.add_parser(action, parents=[dry_run, vm_option], help=help_text)
		button_parser.add_argument("button", nargs="?", choices=mouse.BUTTONS, default=mouse.DEFAULT_BUTTON)
	scroll = actions.add_parser("scroll", parents=[dry_run, vm_option], help="turn the scroll wheel")
	scroll.add_argument("direction", choices=tuple(mouse.WHEEL_BUTTONS))
	scroll.add_argument("count", type=int, nargs="?", default=DEFAULT_SCROLL_COUNT, help="number of wheel notches (default: %(default)s)")


def _add_display_parser(subcommands, vm_option):
	display = subcommands.add_parser("display", parents=[vm_option], help="show whether the VM has a display window, or turn the window on or off. Stop the VM first",
		description="With no state, show whether the VM opens a display window in UTM or runs headless. on gives the VM a display window. off makes it headless: UTM opens no window, and Windows draws on a ramfb screen that wn screenshot still captures. Stop the VM before you change it.")
	display.add_argument("state", nargs="?", metavar="{{{},{}}}".format(DISPLAY_ON, DISPLAY_OFF), help="on for a display window, off for headless. A lone on or off is always the state, so to show a VM named on or off, use --vm")
	display.add_argument("vm_argument", nargs="?", metavar="NAME", help="the VM to act on, the same as --vm")
	display.add_argument("--hardware", choices=DISPLAY_HARDWARE_CHOICES, help="with on, the emulated display device (default: the current one, else {}). Use {} if the screen stays blank".format(WINDOW_DISPLAY, FALLBACK_DISPLAY))
	display.set_defaults(display_parser=display)


def _add_update_vm_args_parser(subcommands, vm_option):
	update = subcommands.add_parser("update-vm-args", parents=[vm_option], help="change parts of the QEMU additional arguments of an existing UTM bundle. Stop the VM first",
		description="Each flag replaces one part of the AdditionalArguments. Every argument that no flag names stays as it is.")
	update.add_argument("--bundle", metavar="PATH", help="the .utm bundle (default: NAME.utm in UTM's documents folder, where NAME is the --vm VM or the default VM)")
	update.add_argument("--qmp", action="store_true", help="write the QMP servers again, as Unix sockets in the UTM group container")
	update.add_argument("--headless", action="store_true", help="add the ramfb display that a VM with no display window needs. To switch a VM between a display window and headless, use wn display instead")
	battery = update.add_mutually_exclusive_group()
	battery.add_argument("--battery", action="store_true", help="map the battery file into the guest as an NVDIMM, for the wn-acpi firmware driver")
	battery.add_argument("--no-battery", action="store_true", help="remove the battery NVDIMM")
	camera = update.add_mutually_exclusive_group()
	camera.add_argument("--camera", action="store_true", help="add the USB webcam that wn-camera in the wn agent feeds with the Mac's camera")
	camera.add_argument("--no-camera", action="store_true", help="remove the USB webcam")
	update.add_argument("--audio-args", metavar="ARGS", help="QEMU arguments that replace the audio arguments, such as \"-audiodev coreaudio,id=ca0,... -device intel-hda -device hda-output,audiodev=ca0\"")
	update.add_argument("--extra-args", metavar="ARGS", help="QEMU arguments that replace every argument that is not QMP, ramfb, audio, battery, or camera, such as \"-device virtio-keyboard-pci,id=vkbd\"")


def _milliseconds(text):
	if not text.isdecimal():
		raise argparse.ArgumentTypeError("'{}' is not a whole number of milliseconds, 0 or more".format(text))
	return int(text)


def _add_key_options(parser):
	parser.add_argument("--delay-ms", type=_milliseconds, help="pause after each key press (default: key_delay_ms from the config)")
	parser.add_argument("--hold-ms", type=_milliseconds, help="how long each combo stays down before it is released (default: {})".format(DEFAULT_HOLD_MS))
	parser.add_argument("--dry-run", action="store_true", help="print the QMP commands as JSON instead of sending them")


class CommandContext:
	def __init__(self, arguments, config, backend_factory, qmp_client_factory, stdout, stdin=None, stderr=None, vm_name=None):
		self.arguments = arguments
		self.config = config
		self.vm_name = vm_name
		self.stdout = stdout
		self.stdin = stdin
		self.stderr = stderr
		self._backend_factory = backend_factory
		self._qmp_client_factory = qmp_client_factory
		self._backend = None

	@property
	def vm(self):
		return self.config.vm(self.vm_name)

	@property
	def backend(self):
		if self._backend is None:
			self._backend = self._backend_factory(self.config, self.vm_name)
		return self._backend

	def backend_for(self, vm_name):
		"""Return a backend for ``vm_name``, which may be a VM other than the one this command acts on."""
		if vm_name == self.vm_name:
			return self.backend
		return self._backend_factory(self.config, vm_name)

	def qmp_address(self, session=False):
		return self.vm.qmp_socket or self.backend.qmp_socket_path(session=session)

	def connect_qmp(self, session=False):
		return self._qmp_client_factory(self.qmp_address(session=session))

	def print(self, text):
		self.stdout.write(text + "\n")


def run_start(context):
	status = context.backend.status()
	if status.state in ALREADY_RUNNING_STATES:
		context.print("{}: already running".format(status.name))
		return
	context.backend.start()
	context.print("{}: started".format(status.name))


def run_stop(context):
	arguments = context.arguments
	if arguments.no_wait and (arguments.force_after_timeout or arguments.timeout is not None):
		arguments.stop_parser.error("--no-wait cannot be used with --timeout or --force-after-timeout")
	status = context.backend.status()
	if status.state == STOPPED_STATE:
		context.print("{}: already stopped".format(status.name))
		return
	if arguments.force:
		if not arguments.yes and not _confirm_power_off(context):
			context.print("{}: not powered off".format(context.vm_name))
			return EXIT_FAILURE
		context.backend.stop(force=True)
		return
	if status.state == PAUSED_STATE:
		raise WnError("{0} is paused, and a paused VM cannot shut down. Run {wn} start{1} to resume it and then {wn} stop{1}, or run {wn} stop{1} --force to power off now".format(status.name, vm_hint(context.config, context.vm_name), wn=wn_command()))
	_wake_display(context)
	context.backend.stop()
	if arguments.no_wait:
		context.print("{}: shutdown requested".format(context.vm_name))
		return
	timeout = DEFAULT_STOP_TIMEOUT_SECONDS if arguments.timeout is None else arguments.timeout
	status = _wait_until_stopped(context, timeout, announce=True)
	if status.state == STOPPED_STATE:
		context.print("{}: stopped".format(status.name))
		return
	if not arguments.force_after_timeout:
		context.stderr.write("wn: error: {0} is still {1} {2} s after the shutdown request. Windows may be busy or showing a dialog. Check the screen, run {wn} stop{3} --force to power off now, or use {wn} stop{3} --force-after-timeout next time\n".format(status.name, status.state, timeout, vm_hint(context.config, context.vm_name), wn=wn_command()))
		return EXIT_FAILURE
	context.backend.stop(force=True)
	context.print("{}: still {} after {} s, powered off".format(status.name, status.state, timeout))
	status = _wait_until_stopped(context, FORCE_STOP_TIMEOUT_SECONDS)
	if status.state == STOPPED_STATE:
		context.print("{}: stopped".format(status.name))
		return
	context.stderr.write("wn: error: {} is still {} after the power off\n".format(status.name, status.state))
	return EXIT_FAILURE


def _wait_until_stopped(context, timeout, announce=False):
	"""Poll the VM until it has stopped or the timeout passes, and return the last status."""
	deadline = time.monotonic() + timeout
	while True:
		status = context.backend.status()
		if status.state == STOPPED_STATE or time.monotonic() >= deadline:
			return status
		if announce:
			context.print("{}: waiting up to {} s for Windows to shut down".format(status.name, timeout))
			announce = False
		time.sleep(STOP_POLL_SECONDS)


def _confirm(context, question, no_terminal_message):
	if not context.stdin.isatty():
		raise WnError(no_terminal_message)
	return Prompter(context.stdin, context.stdout).ask(question, False, lambda answer: answer.lower() in YES_ANSWERS, default_text="y/N")


def _confirm_power_off(context):
	question = "Power off {} without shutting it down? Unsaved work is lost.".format(context.vm_name)
	return _confirm(context, question, "cannot ask before powering off because input is not a terminal. Add --yes to power off without asking")


def _wake_display(context):
	"""Press a key so Windows turns the display on. Windows ignores the power button while the display is off."""
	try:
		with context.connect_qmp() as client:
			send_input_steps(client, combos_to_input_steps([WAKE_DISPLAY_KEY], delay_ms=0))
	except (QMPConnectionError, QMPError) as error:
		context.stderr.write("wn: warning: cannot wake the display before the shutdown request: {}\n".format(error))
		return
	time.sleep(WAKE_DISPLAY_SECONDS)


def _state_text(backend):
	try:
		return backend.status().state
	except UnknownVMError:
		return "not in UTM"
	except DuplicateVMError as error:
		return "UTM has {} VMs with this name".format(error.count)


def run_status(context):
	if context.vm_name is not None:
		status = context.backend.status()
		context.print("{}: {}".format(status.name, status.state))
		return
	if not context.config.vms:
		raise WnError(NO_VMS_MESSAGE.format(wn=wn_command()))
	for name in context.config.vms:
		context.print("{}: {}".format(name, _state_text(context.backend_for(name))))


def run_list(context):
	config = context.config
	if not config.vms:
		context.print("No VMs. Create one with {} setup".format(wn_command()))
		return
	for name in config.vms:
		context.print("{}: {}{}".format(name, _state_text(context.backend_for(name)), ", default" if name == config.default_vm else ""))


def run_default(context):
	name = context.arguments.vm_argument
	config = context.config
	if name is None:
		if config.default_vm is None:
			context.print("No default VM is set. Set one with {} default NAME".format(wn_command()))
			return EXIT_FAILURE
		context.print(config.default_vm)
		return
	check_vm_name(name)
	if name in config.vms:
		set_default_vm(name)
		context.print("Default VM: {}".format(name))
		return
	utm_names = [machine_name for _, _, machine_name in context.backend_for(name).machines()]
	if name not in utm_names:
		raise WnError("unknown VM '{}'. VMs: {}. UTM has: {}".format(name, vm_names(config) or "none", ", ".join(utm_names) or "none"))
	update_vm_settings(name, {})
	set_default_vm(name)
	context.print("Added {0} to the config. Default VM: {0}".format(name))
	agent.start_stopped_agent(context.stdout)


def run_ip(context):
	address = context.backend.ip()
	if address is None:
		raise WnError("no IP address is known for VM '{}' yet".format(context.vm_name))
	context.print(address)


def _unreachable_vm_error(context, error):
	status = context.backend.status()
	hint = vm_hint(context.config, context.vm_name)
	if status.state == STOPPED_STATE:
		return WnError("{} is stopped. Start it with {} start{}".format(status.name, wn_command(), hint))
	if status.state == PAUSED_STATE:
		return WnError("{} is paused. Resume it with {} start{}".format(status.name, wn_command(), hint))
	if status.state != RUNNING_STATE:
		return WnError("{} is {}, and wn cannot reach its control socket. Try again in a few seconds. Details: {}".format(status.name, status.state, error))
	if context.vm.qmp_socket:
		next_step = "Check the qmp_socket setting of {} in {}, or remove it to use the default socket".format(context.vm_name, config_path())
	else:
		next_step = "If wn did not create this VM, it has no control socket yet. To add one, run {wn} stop{0}, run {wn} update-vm-args{1} --qmp, quit UTM and open it again, then run {wn} start{0}".format(hint, vm_hint(context.config, context.vm_name, option=True), wn=wn_command())
	return WnError("{} is running, but wn cannot reach its control socket. {}. Details: {}".format(status.name, next_step, error))


@contextlib.contextmanager
def _qmp_client(context, session=False):
	"""Connect to the VM's QMP socket. When nothing answers there, raise an error that gives the VM state and the next step."""
	try:
		with context.connect_qmp(session=session) as client:
			yield client
	except QMPUnreachableError as error:
		raise _unreachable_vm_error(context, error) from None


def _send_or_print_steps(context, steps):
	if context.arguments.dry_run:
		for arguments, _ in steps:
			context.print(json.dumps({"execute": INPUT_SEND_EVENT, "arguments": arguments}))
		return
	with _qmp_client(context) as client:
		send_input_steps(client, steps)


def _send_or_print_combos(context, combos):
	arguments = context.arguments
	delay_ms = context.config.key_delay_ms if arguments.delay_ms is None else arguments.delay_ms
	if delay_ms < 0:
		raise WnError("key_delay_ms in the config must be 0 or more, not {}".format(delay_ms))
	_send_or_print_steps(context, combos_to_input_steps(combos, delay_ms, arguments.hold_ms))


def run_key(context):
	_send_or_print_combos(context, context.arguments.combos)


def run_type(context):
	_send_or_print_combos(context, text_to_combos(context.arguments.text))


MOUSE_BUTTON_STEPS = {
	"click": mouse.click_steps,
	"doubleclick": mouse.double_click_steps,
	"down": mouse.press_steps,
	"up": mouse.release_steps,
}


def _mouse_steps(context):
	arguments = context.arguments
	if arguments.mouse_action == "move":
		screen_size = arguments.screen or context.vm.screen_size
		return mouse.move_steps(*mouse.position_to_abs(arguments.x, arguments.y, screen_size))
	if arguments.mouse_action == "scroll":
		return mouse.scroll_steps(arguments.direction, arguments.count)
	return MOUSE_BUTTON_STEPS[arguments.mouse_action](arguments.button)


def run_mouse(context):
	_send_or_print_steps(context, _mouse_steps(context))


def run_screenshot(context):
	with _qmp_client(context) as client:
		path = save_screenshot(client, os.path.abspath(context.arguments.output))
	context.print(path)


class DryRunQMPClient:
	def __init__(self, print_line):
		self._print_line = print_line

	def execute(self, command, arguments=None):
		self._print_line(json.dumps({"execute": command, "arguments": arguments}))


def _grab_with(context, client):
	config = context.config
	arguments = context.arguments
	keycode_table = apply_to_keycode_table(keygrab.load_keycode_table(config.keygrab_keycodes or keygrab.default_keycodes_path()), config.keymap)
	keygrab.run_grab(
		client,
		config.keygrab_binary or keygrab.build_helper(),
		keycode_table,
		arguments.release_hotkey,
		arguments.start_released,
		context.stdout,
		send_repeats=config.keygrab_send_repeats,
	)


def run_grab(context):
	if context.arguments.dry_run:
		_grab_with(context, DryRunQMPClient(context.print))
		return
	with _qmp_client(context, session=True) as client:
		_grab_with(context, client)


def _vm_bundle(vm_name):
	return os.path.join(os.path.expanduser(DEFAULT_BUNDLE_DIRECTORY), vm_name + BUNDLE_SUFFIX)


def _split_display_state(arguments):
	"""Read the lone word of ``wn display NAME`` as the VM name when it is not on or off."""
	if arguments.state in (None, DISPLAY_ON, DISPLAY_OFF):
		return
	if arguments.vm_argument is not None:
		arguments.display_parser.error("argument state: invalid choice: '{}' (choose from {}, {})".format(arguments.state, DISPLAY_ON, DISPLAY_OFF))
	arguments.vm_argument = arguments.state
	arguments.state = None


def run_display(context):
	arguments = context.arguments
	if arguments.hardware and arguments.state != DISPLAY_ON:
		arguments.display_parser.error("--hardware needs on, such as wn display on --hardware {}".format(arguments.hardware))
	vm_name = context.vm_name
	hint = vm_hint(context.config, vm_name)
	bundle = _vm_bundle(vm_name)
	if not os.path.exists(os.path.join(bundle, "config.plist")):
		raise WnError("cannot find the UTM bundle of VM '{}' at {}".format(vm_name, bundle))
	if arguments.state is None:
		hardware = display_hardware(bundle)
		if hardware is None:
			context.print("{}: headless, with no display window. Run wn display on{} to add one".format(vm_name, hint))
		else:
			context.print("{}: display window on ({}). Run wn display off{} to make it headless".format(vm_name, hardware, hint))
		return
	status = context.backend.status()
	if status.state != STOPPED_STATE:
		raise WnError("VM '{}' is {}. Run wn stop{}, wait for wn status{} to say stopped, then run wn display {}{} again".format(status.name, status.state, hint, hint, arguments.state, hint))
	turning_on = arguments.state == DISPLAY_ON
	if not set_headless(bundle, not turning_on, arguments.hardware):
		context.print("{}: already {}. Nothing changed".format(vm_name, "has a display window ({})".format(display_hardware(bundle)) if turning_on else "headless"))
		return
	if turning_on:
		context.print("{}: display window on ({})".format(vm_name, display_hardware(bundle)))
	else:
		context.print("{}: headless. UTM opens no window. Use wn grab to type into Windows".format(vm_name))
	context.print("Next: quit UTM and open it again so it reads the change, then run wn start{}".format(hint))
	if turning_on:
		context.print("If the window stays blank, stop the VM and run wn display on{} --hardware {}".format(hint, FALLBACK_DISPLAY))


def run_update_vm_args(context):
	arguments = context.arguments
	config = context.config
	if arguments.bundle:
		vm_name = _bundle_vm_name(arguments.bundle)
		if arguments.vm is not None and arguments.vm != vm_name:
			raise WnError("--vm {} and the bundle {} are different VMs. Give only one of them".format(arguments.vm, arguments.bundle))
		bundle = arguments.bundle
	else:
		vm_name = resolve_vm_name(config, arguments.vm, None, "update-vm-args")
		bundle = _vm_bundle(vm_name)
	settings = config.vm(vm_name)
	status = context.backend_for(vm_name).status()
	if status.state != STOPPED_STATE:
		hint = vm_hint(config, vm_name)
		raise WnError("VM '{}' is {}. Run {wn} stop{}, wait for {wn} status{} to say stopped, then run {wn} update-vm-args again".format(status.name, status.state, hint, hint, wn=wn_command()))
	blocks = [block for block, named in (
		(BLOCK_QMP, arguments.qmp),
		(BLOCK_RAMFB, arguments.headless),
		(BLOCK_AUDIO, arguments.audio_args is not None),
		(BLOCK_BATTERY, arguments.battery or arguments.no_battery),
		(BLOCK_CAMERA, arguments.camera or arguments.no_camera),
		(BLOCK_EXTRA, arguments.extra_args is not None),
	) if named]
	before, after = update_additional_arguments(bundle, {
		"headless": arguments.headless,
		"audio_args": arguments.audio_args,
		"extra_args": arguments.extra_args,
		"battery": arguments.battery,
		"battery_file": settings.battery_file,
		"camera": arguments.camera,
	}, blocks)
	if arguments.battery:
		battery_file = settings.battery_file or battery_file_for_bundle(bundle)
		try:
			prepare_battery_file(battery_file)
		except WnError as error:
			raise WnError("{}. Create the folder or set battery_file in the config".format(error)) from None
		context.print("Battery file: {}".format(battery_file))
	turned_on = False
	if arguments.battery or arguments.no_battery:
		turned_on |= _update_vm_setting(context, bundle, "battery_sync", arguments.battery)
	if arguments.camera or arguments.no_camera:
		turned_on |= _update_vm_setting(context, bundle, "camera", arguments.camera)
	if before == after:
		context.print("AdditionalArguments in {} did not change".format(os.path.join(bundle, "config.plist")))
	else:
		context.print("Updated {}".format(os.path.join(bundle, "config.plist")))
		for line in difflib.unified_diff(_argument_lines(before), _argument_lines(after), "AdditionalArguments before", "AdditionalArguments after", lineterm=""):
			context.print(line)
		context.print("Next: quit UTM and open it again so it reads the new arguments, then run {} start{}".format(wn_command(), vm_hint(config, vm_name)))
	if turned_on and agent_has_work(load_config()):
		try:
			agent.start_stopped_agent(context.stdout)
		except agent.AgentError as error:
			context.stderr.write("wn: warning: the settings are saved, but the agent did not start: {}. Run {} agent start\n".format(error, wn_command()))


def _update_vm_setting(context, bundle, key, value):
	"""Save the setting and say what happens next. Return True when the saved value is true."""
	vm_name = _bundle_vm_name(bundle)
	if vm_name not in context.config.vms:
		context.print("Warning: VM '{}' is not in vms in {}, so update-vm-args did not set {} for it. Run {wn} default {} to add it".format(vm_name, config_path(), key, shlex.quote(vm_name), wn=wn_command()))
		return False
	update_vm_settings(vm_name, {key: value})
	changed = "Set {} to {} in {}".format(key, "true" if value else "false", config_path())
	if not agent_has_work(load_config()):
		context.print("{}. No VM has battery_sync, camera, clipboard, or shares, so the agent has nothing to do. Run {wn} agent --uninstall to remove it".format(changed, wn=wn_command()))
	elif os.path.exists(agent.launch_agent_path()):
		context.print("{}. The wn agent picks up the change within {} s".format(changed, agent.NOTIFIED_POLL_SECONDS))
	else:
		context.print("{}. Run {wn} agent --install so the agent starts".format(changed, wn=wn_command()))
	return value


def _argument_lines(arguments):
	return [" ".join(shlex.quote(argument) for argument in unit) for unit in argument_units(arguments)]


def _parse_software(text):
	if text.strip().lower() in NO_SOFTWARE_ANSWERS or not text.strip():
		return ()
	known = APP_NAMES
	chosen = []
	for item in (part.strip().lower() for part in text.split(",")):
		if item.isdigit() and 1 <= int(item) <= len(known):
			item = known[int(item) - 1]
		if item not in known:
			raise WnError("unknown software '{}'. Choose from: {}".format(item, ", ".join(known)))
		if item not in chosen:
			chosen.append(item)
	try:
		check_replacements(chosen)
	except ValueError as error:
		raise WnError(str(error)) from None
	return tuple(chosen)


def _check_edition(edition):
	if edition not in EDITIONS:
		raise WnError("unknown edition '{}'. Choose from: {}".format(edition, ", ".join(EDITIONS)))
	return edition


def _check_iso(path):
	path = os.path.expanduser(path)
	try:
		with open(path, "rb"):
			pass
	except OSError as error:
		raise IsoReadError(path, error) from None
	return path


def _iso_size(iso):
	try:
		return os.path.getsize(iso)
	except OSError as error:
		raise IsoReadError(iso, error) from None


def _iso_sha256(context, iso):
	context.print("Checking the SHA256 of {}".format(iso))
	try:
		return sha256_of_file(iso)
	except OSError as error:
		raise IsoReadError(iso, error) from None


def _pinned_edition_of(context, iso):
	"""Return the edition whose pinned ISO is ``iso``, or None. Only a file with a pinned ISO's size is hashed."""
	size = _iso_size(iso)
	candidates = [name for name, edition in EDITIONS.items() if edition.pinned_iso is not None and edition.pinned_iso.size == size]
	if not candidates:
		return None
	found = _iso_sha256(context, iso)
	return next((name for name in candidates if EDITIONS[name].pinned_iso.sha256 == found), None)


def _confirm_use_anyway(context):
	return context.arguments.yes or _confirm(context, "Use this ISO anyway?", "cannot ask whether to use this ISO because input is not a terminal. Add --yes to use it anyway")


def _confirm_iso(context, iso, edition):
	pinned_iso = EDITIONS[edition].pinned_iso
	if pinned_iso is None:
		iso_edition = _pinned_edition_of(context, iso)
		if iso_edition is None:
			return True
		context.print("Warning: {} is the {} ISO. It does not have {}, so Windows Setup will fail. To install {}, add --edition '{}'.".format(iso, iso_edition, EDITIONS[edition].image_name, iso_edition, iso_edition))
		return _confirm_use_anyway(context)
	found = _iso_sha256(context, iso)
	if found == pinned_iso.sha256:
		return True
	context.print("Warning: {} is not the {} ISO that wn expects. Windows Setup may fail or install another edition.".format(iso, edition))
	context.print("Expected SHA256: {}".format(pinned_iso.sha256))
	context.print("Found SHA256:    {}".format(found))
	return _confirm_use_anyway(context)


class Prompter:
	"""Asks the setup questions on stdout and reads the answers from stdin. An empty answer keeps the default."""

	def __init__(self, stdin, stdout):
		self.stdin = stdin
		self.stdout = stdout
		self.input_ended = False

	def _read(self, question, default_text, secret=False):
		prompt = "{} [{}]: ".format(question, default_text)
		if secret and self.stdin.isatty():
			return getpass.getpass(prompt)
		self.stdout.write(prompt)
		self.stdout.flush()
		line = self.stdin.readline()
		self.input_ended = not line
		if self.input_ended:
			self.stdout.write("\n")
		return line.strip()

	def ask(self, question, default, convert=str, secret=False, default_text=None, intro="", check=None):
		"""Ask until the answer is good. ``check`` raises WnError for a bad value, including a bad default. When the input has ended or is not a terminal, raise WnError instead of asking again, so that a piped answer is never read as the answer to another question."""
		while True:
			self.stdout.write(intro)
			answer = self._read(question, default if default_text is None else default_text, secret)
			try:
				value = convert(answer) if answer else default
				if check is not None:
					check(value)
				return value
			except (ValueError, WnError) as error:
				if self.input_ended or not self.stdin.isatty():
					raise WnError("{}: {}".format(question, error)) from None
				self.stdout.write("{}\n".format(error))

	def confirm_size(self, rule, value):
		"""Raise WnError when ``value`` breaks ``rule``, or when it is less than Windows needs and the user does not want it. Without a terminal, only warn."""
		rule.check(value)
		warning = rule.warning(value)
		if warning is None:
			return
		self.stdout.write(warning + "\n")
		if self.stdin.isatty() and not self.ask("Are you sure?", False, _yes_or_no, default_text="y/N"):
			raise WnError("Choose another size")


def _whole_number(text):
	try:
		return int(text)
	except ValueError:
		raise ValueError("Enter a whole number") from None


def _yes_or_no(text):
	answer = text.lower()
	if answer in YES_ANSWERS:
		return True
	if answer in NO_ANSWERS:
		return False
	raise ValueError("Answer yes or no")


def _numbered(labels):
	return "".join("  {}. {}\n".format(number, label) for number, label in enumerate(labels, start=1))


def _software_menu():
	return _numbered([app.label for app in APPS])


def _numbers_for(software):
	return ",".join(str(APP_NAMES.index(name) + 1) for name in software) or "0"


def _edition_list():
	return "".join("  {}\n".format(edition) for edition in EDITIONS)


def _choose_software(software, stdout):
	labels = [app.label for app in APPS]
	while True:
		chosen = choose_many(APPS_QUESTION, labels, [APP_NAMES.index(name) for name in software])
		software = tuple(APP_NAMES[index] for index in chosen)
		try:
			check_replacements(software)
		except ValueError as error:
			stdout.write("{}\n".format(error))
			continue
		stdout.write("Software: {}\n".format(", ".join(labels[index] for index in chosen) or "none"))
		return software


def _choose_edition(edition, stdout):
	editions = list(EDITIONS)
	chosen = editions[choose_one("Windows 11 edition", editions, editions.index(edition))]
	stdout.write("Edition: {}\n".format(chosen))
	return chosen


def _check_start_screen_reader(name, readers):
	if name not in readers:
		raise WnError("--start-screen-reader {} is not a screen reader that setup installs. Chosen screen readers: {}".format(name, ", ".join(readers) or "none"))
	return name


def _start_without_asking(name, software):
	readers = screen_readers(software)
	if name is not None:
		return _check_start_screen_reader(name, readers)
	return readers[0] if readers else None


def _start_screen_reader(name, software, ask):
	"""Call ``ask`` with the chosen screen readers when there is more than one and ``name`` is not given."""
	readers = screen_readers(software)
	if name is None and len(readers) > 1:
		return ask(readers)
	return _start_without_asking(name, software)


def _choose_start_screen_reader(readers, stdout):
	labels = [app.label for app in apps_named(readers)]
	index = choose_one(START_QUESTION, labels, 0)
	stdout.write("Start at sign-in: {}\n".format(labels[index]))
	return readers[index]


def _screen_reader_number(text, readers):
	if not text.isdigit() or not 1 <= int(text) <= len(readers):
		raise ValueError("Enter a number from 1 to {}".format(len(readers)))
	return readers[int(text) - 1]


def _ask_start_screen_reader(readers, prompter):
	intro = START_QUESTION + "\n" + _numbered([app.label for app in apps_named(readers)])
	return prompter.ask("Number", readers[0], lambda text: _screen_reader_number(text, readers), default_text="1", intro=intro)


def _privacy_answer(text):
	"""Return the settings to turn off, or None when the user wants to choose them."""
	answer = text.lower()
	if answer in YES_ANSWERS:
		return PRIVACY_SETTING_NAMES
	if answer in NO_ANSWERS:
		return ()
	if answer in CHOOSE_ANSWERS:
		return None
	raise ValueError("Answer y, n, or c")


def _parse_privacy_numbers(text):
	if text.strip().lower() in NO_SOFTWARE_ANSWERS:
		return ()
	numbers = set()
	for item in (part.strip() for part in text.split(",")):
		if not item.isdigit() or not 1 <= int(item) <= len(PRIVACY_SETTINGS):
			raise ValueError("Enter numbers from 1 to {}, separated by commas".format(len(PRIVACY_SETTINGS)))
		numbers.add(int(item))
	return tuple(name for number, name in enumerate(PRIVACY_SETTING_NAMES, start=1) if number in numbers)


def _choose_privacy(labels, stdout):
	indexes = choose_many(PRIVACY_MENU_TITLE, labels, [])
	stdout.write("Turn off: {}\n".format(", ".join(labels[index] for index in indexes) or "none"))
	return tuple(PRIVACY_SETTING_NAMES[index] for index in indexes)


def _ask_privacy(edition, prompter, stdin, stdout):
	chosen = prompter.ask(PRIVACY_QUESTION, (), _privacy_answer, default_text="n")
	if chosen is not None:
		return chosen
	labels = [privacy_label(setting, edition) for setting in PRIVACY_SETTINGS]
	if stdin.isatty() and stdout.isatty():
		try:
			return _choose_privacy(labels, stdout)
		except MenuCanceledError:
			raise WnError(SETUP_CANCELED) from None
		except MenuUnavailableError as error:
			stdout.write("Cannot show a menu: {}. Type your answers instead.\n".format(error))
	return prompter.ask("Numbers separated by commas, 0 for none", (), _parse_privacy_numbers, default_text="0", intro=PRIVACY_MENU_TITLE + ":\n" + _numbered(labels))


def _check_setup_name(arguments, name):
	check_new_vm_name(name, None if arguments.no_battery else default_battery_file(name))


def _username_check(vm_name):
	return lambda username: check_username(username, computer_name_for(vm_name))


def _default_username(arguments, vm_name):
	return arguments.username or username_for(getpass.getuser(), computer_name_for(vm_name))


def _check_setup_flags(arguments, answers, rules):
	"""Raise WnError for a flag with a value that setup refuses, before the first question."""
	if arguments.yes or arguments.name != DEFAULT_VM_NAME:
		_check_setup_name(arguments, arguments.name)
	if arguments.username is not None:
		_username_check(arguments.name)(arguments.username)
	for name, rule in rules.items():
		rule.check(answers[name])


def _report_unattended_answers(arguments, answers, rules, stdout):
	mac_username = getpass.getuser()
	if arguments.username is None and answers["username"] != mac_username:
		stdout.write("Windows cannot use your Mac user name '{}'. The Windows user name is '{}'.\n".format(mac_username, answers["username"]))
	for name, rule in rules.items():
		warning = rule.warning(answers[name])
		if warning is not None:
			stdout.write(warning + "\n")


def _setup_answers(arguments, stdin, stdout):
	mac = read_mac_hardware()
	rules = size_rules(mac)
	caps_lock_target = load_config().keymap.get("caps_lock")
	answers = {
		"name": arguments.name,
		"username": _default_username(arguments, arguments.name),
		"password": arguments.password,
		"cpus": mac.default_cores() if arguments.cpus is None else arguments.cpus,
		"memory_mib": mac.default_memory_mib() if arguments.memory_mib is None else arguments.memory_mib,
		"disk_gib": arguments.disk_gib,
		"headless": arguments.headless,
		"software": _parse_software(arguments.software),
		"edition": _check_edition(arguments.edition),
		"remap_caps_lock": arguments.remap_capslock or caps_lock_target == CAPS_LOCK_TARGET,
		"privacy_off": PRIVACY_SETTING_NAMES if arguments.privacy_off else (),
	}
	_check_setup_flags(arguments, answers, rules)
	if arguments.yes:
		_report_unattended_answers(arguments, answers, rules, stdout)
		answers["start_screen_reader"] = _start_without_asking(arguments.start_screen_reader, answers["software"])
		return answers
	prompter = Prompter(stdin, stdout)
	answers["name"] = prompter.ask("VM name", answers["name"], check=lambda name: _check_setup_name(arguments, name))
	answers["username"] = prompter.ask("Windows user name", _default_username(arguments, answers["name"]), check=_username_check(answers["name"]))
	answers["password"] = prompter.ask("Windows password", answers["password"], secret=True, default_text="none" if not answers["password"] else "as given")
	answers["cpus"] = prompter.ask("CPU cores", answers["cpus"], _whole_number, check=lambda cpus: prompter.confirm_size(rules["cpus"], cpus))
	answers["memory_mib"] = prompter.ask("Memory in GB", answers["memory_mib"], parse_memory_gb, default_text=memory_gb_text(answers["memory_mib"]), check=lambda memory: prompter.confirm_size(rules["memory_mib"], memory))
	answers["disk_gib"] = prompter.ask("Disk size in GB", answers["disk_gib"], _whole_number, check=lambda disk: prompter.confirm_size(rules["disk_gib"], disk))
	answers["headless"] = prompter.ask("Run without a display window (yes or no)", answers["headless"], _yes_or_no, default_text="yes" if answers["headless"] else "no")
	_ask_software_and_edition(answers, arguments.start_screen_reader, prompter, stdin, stdout)
	if not answers["remap_caps_lock"] and screen_readers(answers["software"]) and caps_lock_target is None:
		answers["remap_caps_lock"] = prompter.ask("Remap the capslock key to numpad zero so it can be used as the screen reader modifier?", True, _yes_or_no, default_text="yes")
	if not arguments.privacy_off:
		answers["privacy_off"] = _ask_privacy(answers["edition"], prompter, stdin, stdout)
	return answers


def _ask_software_and_edition(answers, start_screen_reader, prompter, stdin, stdout):
	if stdin.isatty() and stdout.isatty():
		try:
			answers["software"] = _choose_software(answers["software"], stdout)
			answers["start_screen_reader"] = _start_screen_reader(start_screen_reader, answers["software"], lambda readers: _choose_start_screen_reader(readers, stdout))
			answers["edition"] = _choose_edition(answers["edition"], stdout)
			return
		except MenuCanceledError:
			raise WnError(SETUP_CANCELED) from None
		except MenuUnavailableError as error:
			stdout.write("Cannot show a menu: {}. Type your answers instead.\n".format(error))
	answers["software"] = prompter.ask("Numbers separated by commas, 0 for none", answers["software"], _parse_software, default_text=_numbers_for(answers["software"]), intro=APPS_QUESTION + "\n" + _software_menu())
	answers["start_screen_reader"] = _start_screen_reader(start_screen_reader, answers["software"], lambda readers: _ask_start_screen_reader(readers, prompter))
	answers["edition"] = prompter.ask("Windows 11 edition", answers["edition"], _check_edition, intro="Windows 11 editions:\n" + _edition_list())


def _is_interactive(context):
	return context.stdin.isatty() and context.stdout.isatty()


def run_agent(context):
	arguments = context.arguments
	has_flag = arguments.once or arguments.install or arguments.uninstall
	if has_flag == bool(arguments.agent_command):
		arguments.agent_parser.error("give one of start, stop, status, fix, --install, --uninstall, or --once")
	return agent.run_agent_command(arguments, context.config, context.stdout, context.stderr, vm_name=context.vm_name, interactive=_is_interactive(context))


def run_battery(context):
	run_battery_command(context.arguments, BatteryFile(battery_file_path(context.vm_name, context.vm)), context.stdout, agent.battery_status)


def _setup_options(context):
	"""Ask the setup questions and return the SetupOptions, or None when the user does not want to use their ISO."""
	arguments = context.arguments
	iso = _check_iso(arguments.iso) if arguments.iso is not None else None
	interactive = _is_interactive(context)
	check_vms = lambda: check_no_running_vms(context.backend_for(arguments.name))
	ask = lambda question: Prompter(context.stdin, context.stdout).ask(question, True, _yes_or_no, default_text="Y/n")
	require_utm(context.stdout, ask if interactive and not arguments.yes else None, check_vms)
	check_vms()
	require_utm_folders(arguments.output, context.stdout, interactive)
	answers = _setup_answers(arguments, context.stdin, context.stdout)
	if iso is not None and not _confirm_iso(context, iso, answers["edition"]):
		return None
	return SetupOptions(
		bundle_dir=arguments.output,
		downloads_dir=arguments.downloads_dir,
		battery=not arguments.no_battery,
		camera=not arguments.no_camera,
		iso=iso,
		**answers
	)


def _run_installer(context, installer):
	"""Run ``installer``. When it stops early, add what it left behind and what to do next to the error."""
	try:
		installer.run()
	except KeyboardInterrupt:
		context.print("")
		steps = installer.next_steps()
		raise WnError("setup was canceled. " + steps if steps else SETUP_CANCELED) from None
	except WnError as error:
		steps = installer.next_steps()
		raise WnError("{}\n{}".format(error, steps) if steps else str(error)) from None


def run_setup(context):
	try:
		options = _setup_options(context)
	except KeyboardInterrupt:
		context.print("")
		raise WnError(SETUP_CANCELED) from None
	if options is None:
		context.print(SETUP_CANCELED)
		return EXIT_FAILURE
	_run_installer(context, Installer(options, context.stdout))
	if options.battery:
		agent.fix_battery(load_config(), context.stdout, _is_interactive(context), options.name)


def _share_commands(context):
	return ShareCommands(context.config, context.vm_name, context.backend_for, context.stdout)


def _run_share_action(context, action, stopped_message):
	"""Run ``action`` with the share commands. On Ctrl+C print ``stopped_message()`` and fail, and report an OSError as a wn error."""
	try:
		return action(_share_commands(context))
	except OSError as error:
		raise WnError(str(error)) from None
	except KeyboardInterrupt:
		context.stderr.write(stopped_message())
		return EXIT_FAILURE


def run_share(context):
	arguments = context.arguments
	return _run_share_action(context, lambda commands: commands.add_share(arguments.mac_dir, arguments.vm_dir, arguments.read_only, arguments.name),
		lambda: "\nwn: stopped. Run {} {} to see whether the share exists\n".format(wn_command(), LIST_COMMAND))


def run_list_shares(context):
	return _run_share_action(context, lambda commands: commands.list_shares(), lambda: "\nwn: stopped\n")


def _remove_stopped_message(name):
	if any(share.name.casefold() == name.casefold() for share in load_config().shares):
		return "\nwn: stopped. {name} is still shared on the Mac, and Windows may still remove it after its uploads. Run {wn} {remove} {name} again to finish\n".format(name=name, remove=REMOVE_COMMAND, wn=wn_command())
	return "\nwn: stopped. {} is removed from the Mac, but wn may not have finished removing its files from Windows\n".format(name)


def run_remove_share(context):
	name = context.arguments.share
	return _run_share_action(context, lambda commands: commands.remove_share(name, context.arguments.discard), lambda: _remove_stopped_message(name))


def run_clipboard(context):
	commands = ClipboardCommands(context.config, context.vm_name, context.backend, context.stdout)
	action = context.arguments.clipboard_command
	if action == "on":
		commands.turn_on()
	elif action == "off":
		commands.turn_off()
	else:
		commands.status()


def run_keymap(context):
	arguments = context.arguments
	if arguments.keymap_command == "list":
		list_mappings(context.stdout)
	elif arguments.keymap_command == "keys":
		list_keys(context.stdout)
	elif arguments.keymap_command == "set":
		set_mapping(arguments.source, arguments.target, context.stdout)
	elif arguments.keymap_command == "unset":
		unset_mapping(arguments.source, context.stdout)
	else:
		arguments.keymap_parser.print_help(context.stdout)


def run_delete(context):
	arguments = context.arguments
	named = arguments.vm is not None or arguments.vm_argument is not None
	if arguments.cache:
		if named:
			arguments.delete_parser.error("--cache cannot be used with NAME or --vm")
		return _confirm_and_delete(context, vm_delete.plan_cache_delete(), "the download cache")
	if arguments.all:
		if named:
			arguments.delete_parser.error("--all cannot be used with NAME or --vm")
		return _delete_all(context)
	name = resolve_vm_name(context.config, arguments.vm, arguments.vm_argument, "delete", registered_only=False)
	check_vm_name_case(name, context.config.vms)
	backend = context.backend_for(name)
	in_utm = backend.exists()
	if in_utm and backend.status().state != STOPPED_STATE:
		raise WnError("{} is running. Stop it first with {} stop{}".format(name, wn_command(), vm_hint(context.config, name)))
	if not in_utm:
		context.print("UTM has no VM named {}".format(name))
	return _confirm_and_delete(context, vm_delete.plan_delete(name, context.config, backend, in_utm), name)


def _delete_all(context):
	config = context.config
	machines = {}
	running = []
	for name in config.vms:
		backend = context.backend_for(name)
		in_utm = backend.exists()
		if in_utm and backend.status().state != STOPPED_STATE:
			running.append(name)
		machines[name] = (backend, in_utm)
	if running:
		raise WnError("these VMs are running: {}. Stop each with {wn} stop NAME, then run {wn} delete --all again".format(", ".join(running), wn=wn_command()))
	if config.vms:
		context.print("VMs: {}".format(vm_names(config)))
	return _confirm_and_delete(context, vm_delete.plan_delete_all(config, machines), "every VM")


def _confirm_and_delete(context, items, subject):
	if not items:
		context.print("nothing to delete for {}".format(subject))
		return EXIT_FAILURE
	context.print("wn delete removes:")
	for item in items:
		context.print("  " + item.label)
	if not context.arguments.yes and not _confirm(context, "Delete these?", "cannot ask before deleting because input is not a terminal. Add --yes to delete without asking"):
		context.print("{}: not deleted".format(subject))
		return EXIT_FAILURE
	return vm_delete.run_delete(items, context.stdout, context.stderr)


def run_rename(context):
	old, new = context.arguments.old, context.arguments.new
	vm_rename.check_rename(old, new, context.config, context.backend_for(old).machines())
	steps = vm_rename.plan_rename(old, new, context.config.vm(old), context.backend_for(new))
	return vm_rename.run_rename(steps, old, new, context.stdout, context.stderr)


COMMANDS = {
	"start": run_start,
	"stop": run_stop,
	"status": run_status,
	"delete": run_delete,
	"rename": run_rename,
	"ip": run_ip,
	"list": run_list,
	"default": run_default,
	"key": run_key,
	"type": run_type,
	"mouse": run_mouse,
	"screenshot": run_screenshot,
	"grab": run_grab,
	"display": run_display,
	"update-vm-args": run_update_vm_args,
	"setup": run_setup,
	"agent": run_agent,
	"battery": run_battery,
	SHARE_COMMAND: run_share,
	LIST_COMMAND: run_list_shares,
	REMOVE_COMMAND: run_remove_share,
	CLIPBOARD_COMMAND: run_clipboard,
	KEYMAP_COMMAND: run_keymap,
}


def _load_command_config(arguments):
	"""Load the config. wn agent start leaves out invalid VMs, shares, and key map entries, so one bad entry does not stop the other VMs in the agent it starts or serves. Its share supervisor logs them. wn keymap leaves them out too, so it can fix a bad key map."""
	if (arguments.command == "agent" and arguments.agent_command == "start") or arguments.command == KEYMAP_COMMAND:
		return load_config_skipping_bad_entries()[0]
	return load_config()


RESOLVED_COMMANDS = ("start", "stop", "ip", "key", "type", "mouse", "screenshot", "grab", "display", "battery", SHARE_COMMAND, CLIPBOARD_COMMAND)
OPTIONAL_VM_COMMANDS = ("status", LIST_COMMAND, REMOVE_COMMAND, "agent")


def _command_vm_name(arguments, config):
	"""Return the VM the command acts on, or None for a command that covers every VM when none is named."""
	vm_option = getattr(arguments, "vm", None)
	vm_argument = getattr(arguments, "vm_argument", None)
	if arguments.command in RESOLVED_COMMANDS or (arguments.command in OPTIONAL_VM_COMMANDS and (vm_option is not None or vm_argument is not None)):
		return resolve_vm_name(config, vm_option, vm_argument, arguments.command)
	return None


def _end_by_interrupt():
	"""End wn the way Ctrl+C ends a program with no handler. A shell script that runs wn then stops too."""
	signal.signal(signal.SIGINT, signal.SIG_DFL)
	os.kill(os.getpid(), signal.SIGINT)


def main(argv=None, backend_factory=create_backend, qmp_client_factory=qmp_client_for, stdout=None, stderr=None, stdin=None):
	stdout = stdout or sys.stdout
	stderr = stderr or sys.stderr
	if argv is None:
		argv = sys.argv[1:]
	if not argv:
		stdout.write(OVERVIEW.format(wn=wn_command()))
		return EXIT_SUCCESS
	arguments = build_parser().parse_args(argv)
	if arguments.command == "display":
		_split_display_state(arguments)
	try:
		config = _load_command_config(arguments)
		context = CommandContext(arguments, config, backend_factory, qmp_client_factory, stdout, stdin or sys.stdin, stderr, vm_name=_command_vm_name(arguments, config))
		exit_code = COMMANDS[arguments.command](context)
	except WnError as error:
		stderr.write("wn: error: {}\n".format(error))
		return EXIT_FAILURE
	except KeyboardInterrupt:
		stderr.write("\nwn: canceled\n")
		stdout.flush()
		stderr.flush()
		return _end_by_interrupt()
	return EXIT_SUCCESS if exit_code is None else exit_code
