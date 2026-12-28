"""Menus that the arrow keys control, for choosing one item or several in a terminal."""

import os
import subprocess
import termios

from wn.errors import WnError

QUIT_KEYS = ("escape",)
# The up and down arrow keys, then cursor movement up, down, and right.
REQUIRED_CAPABILITIES = ("kcuu1", "kcud1", "cuu1", "cud1", "cuf1")
TPUT_MISSING_CAPABILITY = 1


class MenuCanceledError(WnError):
	"""Raised when the user presses Escape or Ctrl+C in a menu."""


class MenuUnavailableError(WnError):
	"""Raised before a menu opens, when wn cannot show a menu here."""


def _check_terminal():
	"""Check that the terminal can show a menu. Use tput, as simple-term-menu does, because Python's curses can read a different terminfo database."""
	with open("/dev/tty") as terminal:
		termios.tcgetattr(terminal)
	terminal_type = os.environ.get("TERM")
	if not terminal_type:
		raise MenuUnavailableError("TERM is not set")
	for capability in REQUIRED_CAPABILITIES:
		result = subprocess.run(["tput", capability], capture_output=True)
		if result.returncode > TPUT_MISSING_CAPABILITY:
			raise MenuUnavailableError("this Mac does not know the terminal type {}".format(terminal_type))
		if not result.stdout:
			raise MenuUnavailableError("the terminal type {} does not support arrow keys and cursor movement".format(terminal_type))


def _open_menu(items, settings):
	# wn must run without this package, because git pull updates an editable install but does not add packages.
	try:
		from simple_term_menu import TerminalMenu
	except ImportError:
		raise MenuUnavailableError("the simple-term-menu package is missing") from None
	try:
		_check_terminal()
		return TerminalMenu(items, quit_keys=QUIT_KEYS, **settings)
	except (NotImplementedError, OSError, UnicodeDecodeError, subprocess.CalledProcessError, termios.error) as error:
		raise MenuUnavailableError("the terminal failed ({})".format(error)) from None


def _show(items, **settings):
	try:
		menu = _open_menu(items, settings)
		try:
			selection = menu.show()
		except (AssertionError, OSError, subprocess.CalledProcessError, termios.error) as error:
			# When the first paint fails, simple-term-menu's cleanup raises an AssertionError that hides the cause. After Ctrl+C there is no cause, because simple-term-menu already handled the KeyboardInterrupt.
			if isinstance(error, AssertionError) and error.__context__ is None:
				raise KeyboardInterrupt from None
			raise WnError("the terminal failed while a menu was open ({})".format(error.__context__ or error)) from None
	except KeyboardInterrupt:
		raise MenuCanceledError("the menu was canceled") from None
	if selection is None and menu.chosen_accept_key is None:
		raise MenuCanceledError("the menu was canceled")
	return selection


def _title(title, hint):
	return "{}{} {}".format(title, "" if title.endswith("?") else ".", hint)


def choose_one(title, items, default_index):
	"""Show ``items`` with the cursor on ``default_index`` and return the index of the chosen item. Show the menu again when Enter chooses nothing, which happens when a search finds no item."""
	index = None
	while index is None:
		index = _show(items, title=_title(title, "Use the arrow keys, then press Enter."), cursor_index=default_index)
	return index


def choose_many(title, items, preselected_indexes):
	"""Show ``items`` with ``preselected_indexes`` selected and return a tuple of the chosen indexes, which can be empty."""
	return _show(
		items,
		title=_title(title, "Press Space to select or unselect, then press Enter."),
		multi_select=True,
		preselected_entries=preselected_indexes,
		multi_select_select_on_accept=False,
		multi_select_empty_ok=True,
	) or ()
