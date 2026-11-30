"""Menus that the arrow keys control, for choosing one item or several in a terminal."""

import subprocess

from wn.errors import WnError

MISSING_LIBRARY_MESSAGE = "the simple-term-menu package is missing. Run uv tool upgrade wn, then try again"


class MenuCanceledError(WnError):
	"""Raised when the user presses Escape or Ctrl+C in a menu."""


def _show(items, **settings):
	# wn must run without this package, because git pull updates an editable install but does not add packages.
	try:
		from simple_term_menu import TerminalMenu
	except ImportError:
		raise WnError(MISSING_LIBRARY_MESSAGE) from None
	try:
		menu = TerminalMenu(items, **settings)
		selection = menu.show()
	except KeyboardInterrupt:
		raise MenuCanceledError("the menu was canceled") from None
	except (NotImplementedError, subprocess.CalledProcessError) as error:
		raise WnError("cannot show a menu in this terminal ({}). Set TERM to a terminal type that this Mac knows, such as xterm-256color".format(error)) from None
	if selection is None and menu.chosen_accept_key is None:
		raise MenuCanceledError("the menu was canceled")
	return selection


def choose_one(title, items, default_index):
	"""Show ``items`` with the cursor on ``default_index`` and return the index of the chosen item. Show the menu again when Enter chooses nothing, which happens when a search finds no item."""
	index = None
	while index is None:
		index = _show(items, title=title + ". Use the arrow keys, then press Enter.", cursor_index=default_index)
	return index


def choose_many(title, items, preselected_indexes):
	"""Show ``items`` with ``preselected_indexes`` selected and return a tuple of the chosen indexes, which can be empty."""
	return _show(
		items,
		title=title + ". Press Space to select or unselect, then press Enter.",
		multi_select=True,
		preselected_entries=preselected_indexes,
		multi_select_select_on_accept=False,
		multi_select_empty_ok=True,
	) or ()
