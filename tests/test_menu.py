import os
import subprocess
import sys
import termios
import unittest
from unittest import mock

import wn.menu
from fakes import FakeTerminalMenu, ShowError, fake_terminal_menu
from wn.errors import WnError
from wn.menu import MenuCanceledError, MenuUnavailableError, choose_many, choose_one

PROJECT_ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
ITEMS = ["Apple", "Pear", "Plum"]


class ChooseOneTests(unittest.TestCase):
	def test_starts_on_the_default_and_returns_the_chosen_index(self):
		with fake_terminal_menu(0) as menus:
			self.assertEqual(choose_one("Fruit", ITEMS, 1), 0)
		self.assertEqual(menus[0].entries, ITEMS)
		self.assertEqual(menus[0].settings, {"quit_keys": ("escape",), "title": "Fruit. Use the arrow keys, then press Enter.", "cursor_index": 1})

	def test_enter_with_no_search_match_shows_the_menu_again(self):
		with fake_terminal_menu(None, 2) as menus:
			self.assertEqual(choose_one("Fruit", ITEMS, 0), 2)
		self.assertEqual(len(menus), 2)

	def test_cancel(self):
		with fake_terminal_menu(FakeTerminalMenu.CANCEL), self.assertRaises(MenuCanceledError):
			choose_one("Fruit", ITEMS, 0)

	def test_question_title_keeps_its_question_mark(self):
		with fake_terminal_menu(0) as menus:
			choose_one("Which fruit?", ITEMS, 0)
		self.assertEqual(menus[0].settings["title"], "Which fruit? Use the arrow keys, then press Enter.")


class ChooseManyTests(unittest.TestCase):
	def test_starts_with_the_preselected_items_and_returns_the_chosen_indexes(self):
		with fake_terminal_menu((0, 2)) as menus:
			self.assertEqual(choose_many("Fruit", ITEMS, [1]), (0, 2))
		self.assertEqual(menus[0].entries, ITEMS)
		self.assertEqual(menus[0].settings, {
			"quit_keys": ("escape",),
			"title": "Fruit. Press Space to select or unselect, then press Enter.",
			"multi_select": True,
			"preselected_entries": [1],
			"multi_select_select_on_accept": False,
			"multi_select_empty_ok": True,
		})

	def test_empty_selection_is_not_a_cancel(self):
		with fake_terminal_menu(()):
			self.assertEqual(choose_many("Fruit", ITEMS, []), ())

	def test_cancel(self):
		with fake_terminal_menu(FakeTerminalMenu.CANCEL), self.assertRaises(MenuCanceledError):
			choose_many("Fruit", ITEMS, [0])

	def test_question_title_keeps_its_question_mark(self):
		with fake_terminal_menu(()) as menus:
			choose_many("Buy fruit?", ITEMS, [])
		self.assertEqual(menus[0].settings["title"], "Buy fruit? Press Space to select or unselect, then press Enter.")


class OpenMenuTests(unittest.TestCase):
	def test_ctrl_c_while_the_menu_opens_is_a_cancel(self):
		with fake_terminal_menu(KeyboardInterrupt()), self.assertRaises(MenuCanceledError):
			choose_one("Fruit", ITEMS, 0)

	def test_ctrl_c_in_the_terminal_check_is_a_cancel(self):
		with fake_terminal_menu(0), mock.patch("wn.menu._check_terminal", side_effect=KeyboardInterrupt), self.assertRaises(MenuCanceledError):
			choose_one("Fruit", ITEMS, 0)

	def test_failure_before_the_menu_opens(self):
		for error in (
			NotImplementedError("no TERM"),
			subprocess.CalledProcessError(3, ["tput", "colors"]),
			OSError(6, "Device not configured"),
			termios.error(25, "Inappropriate ioctl for device"),
			UnicodeDecodeError("utf-8", b"\x9b", 0, 1, "invalid start byte"),
		):
			with self.subTest(error=error), fake_terminal_menu(error), self.assertRaises(MenuUnavailableError) as context:
				choose_one("Fruit", ITEMS, 0)
			self.assertEqual(str(context.exception), "the terminal failed ({})".format(error))

	def test_failure_after_the_menu_opens_is_not_menu_unavailable(self):
		for error in (OSError(5, "Input/output error"), termios.error(5, "Input/output error"), subprocess.CalledProcessError(3, ["tput", "lines"])):
			with self.subTest(error=error), fake_terminal_menu(ShowError(error)), self.assertRaises(WnError) as context:
				choose_one("Fruit", ITEMS, 0)
			self.assertNotIsInstance(context.exception, MenuUnavailableError)
			self.assertEqual(str(context.exception), "the terminal failed while a menu was open ({})".format(error))

	def test_failure_that_the_cleanup_hides(self):
		error = AssertionError()
		error.__context__ = OSError(5, "Input/output error")
		with fake_terminal_menu(ShowError(error)), self.assertRaises(WnError) as context:
			choose_one("Fruit", ITEMS, 0)
		self.assertNotIsInstance(context.exception, MenuUnavailableError)
		self.assertEqual(str(context.exception), "the terminal failed while a menu was open ([Errno 5] Input/output error)")

	def test_ctrl_c_that_the_cleanup_hides_is_a_cancel(self):
		with fake_terminal_menu(ShowError(AssertionError())), self.assertRaises(MenuCanceledError):
			choose_one("Fruit", ITEMS, 0)

	def test_missing_library(self):
		with mock.patch.dict(sys.modules, {"simple_term_menu": None}), self.assertRaises(MenuUnavailableError) as context:
			choose_many("Fruit", ITEMS, [])
		self.assertEqual(str(context.exception), "the simple-term-menu package is missing")

	def test_wn_loads_without_the_library(self):
		code = "import sys; sys.modules['simple_term_menu'] = None; import wn.cli, wn.menu"
		subprocess.run([sys.executable, "-c", code], check=True, cwd=PROJECT_ROOT)


class CheckTerminalTests(unittest.TestCase):
	def check(self, terminal_type="xterm", exit_codes=None, open_error=None, attributes_error=None):
		"""Check a terminal where tput exits with ``exit_codes`` for the capabilities it names, and 0 for the others."""
		def run(argv, **_):
			exit_code = (exit_codes or {}).get(argv[1], 0)
			return subprocess.CompletedProcess(argv, exit_code, stdout=b"" if exit_code else b"\x1b[A", stderr=b"")

		environment = {} if terminal_type is None else {"TERM": terminal_type}
		with mock.patch.dict(os.environ, environment), \
			mock.patch("wn.menu.open", mock.mock_open(), create=True) as open_terminal, \
			mock.patch("wn.menu.termios.tcgetattr", side_effect=attributes_error), \
			mock.patch("wn.menu.subprocess.run", side_effect=run) as tput:
			if terminal_type is None:
				os.environ.pop("TERM", None)
			open_terminal.side_effect = open_error
			wn.menu._check_terminal()
		open_terminal.assert_called_once_with("/dev/tty")
		return [call.args[0] for call in tput.call_args_list]

	def test_usable_terminal(self):
		self.assertEqual(self.check(), [["tput", name] for name in ("kcuu1", "kcud1", "cuu1", "cud1", "cuf1")])

	def test_each_missing_capability(self):
		for name in ("kcuu1", "kcud1", "cuu1", "cud1", "cuf1"):
			with self.subTest(name=name), self.assertRaises(MenuUnavailableError) as context:
				self.check("dumb", {name: 1})
			self.assertEqual(str(context.exception), "the terminal type dumb does not support arrow keys and cursor movement")

	def test_unknown_terminal_type(self):
		with self.assertRaises(MenuUnavailableError) as context:
			self.check("bogus", {"kcuu1": 3})
		self.assertEqual(str(context.exception), "this Mac does not know the terminal type bogus")

	def test_missing_or_empty_terminal_type(self):
		for terminal_type in (None, ""):
			with self.subTest(terminal_type=terminal_type), self.assertRaises(MenuUnavailableError) as context:
				self.check(terminal_type)
			self.assertEqual(str(context.exception), "TERM is not set")

	def test_no_controlling_terminal(self):
		for errors in ({"open_error": OSError(6, "Device not configured")}, {"attributes_error": termios.error(25, "Inappropriate ioctl for device")}):
			with self.subTest(errors=errors), self.assertRaises((OSError, termios.error)):
				self.check(**errors)


if __name__ == "__main__":
	unittest.main()
