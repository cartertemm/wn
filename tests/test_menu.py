import os
import subprocess
import sys
import unittest
from unittest import mock

from fakes import FakeTerminalMenu, fake_terminal_menu
from wn.errors import WnError
from wn.menu import MenuCanceledError, choose_many, choose_one

PROJECT_ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
ITEMS = ["Apple", "Pear", "Plum"]


class ChooseOneTests(unittest.TestCase):
	def test_starts_on_the_default_and_returns_the_chosen_index(self):
		with fake_terminal_menu(0) as menus:
			self.assertEqual(choose_one("Fruit", ITEMS, 1), 0)
		self.assertEqual(menus[0].entries, ITEMS)
		self.assertEqual(menus[0].settings, {"title": "Fruit. Use the arrow keys, then press Enter.", "cursor_index": 1})

	def test_enter_with_no_search_match_shows_the_menu_again(self):
		with fake_terminal_menu(None, 2) as menus:
			self.assertEqual(choose_one("Fruit", ITEMS, 0), 2)
		self.assertEqual(len(menus), 2)

	def test_cancel(self):
		with fake_terminal_menu(FakeTerminalMenu.CANCEL), self.assertRaises(MenuCanceledError):
			choose_one("Fruit", ITEMS, 0)


class ChooseManyTests(unittest.TestCase):
	def test_starts_with_the_preselected_items_and_returns_the_chosen_indexes(self):
		with fake_terminal_menu((0, 2)) as menus:
			self.assertEqual(choose_many("Fruit", ITEMS, [1]), (0, 2))
		self.assertEqual(menus[0].entries, ITEMS)
		self.assertEqual(menus[0].settings, {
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


class OpenMenuTests(unittest.TestCase):
	def test_ctrl_c_while_the_menu_opens_is_a_cancel(self):
		with fake_terminal_menu(KeyboardInterrupt()), self.assertRaises(MenuCanceledError):
			choose_one("Fruit", ITEMS, 0)

	def test_unusable_terminal(self):
		for error in (NotImplementedError("no TERM"), subprocess.CalledProcessError(3, ["tput", "colors"])):
			with self.subTest(error=error), fake_terminal_menu(error), self.assertRaises(WnError) as context:
				choose_one("Fruit", ITEMS, 0)
			self.assertEqual(str(context.exception), "cannot show a menu in this terminal ({}). Set TERM to a terminal type that this Mac knows, such as xterm-256color".format(error))

	def test_missing_library_names_the_fix(self):
		with mock.patch.dict(sys.modules, {"simple_term_menu": None}), self.assertRaises(WnError) as context:
			choose_many("Fruit", ITEMS, [])
		self.assertEqual(str(context.exception), "the simple-term-menu package is missing. Run uv tool upgrade wn, then try again")

	def test_wn_loads_without_the_library(self):
		code = "import sys; sys.modules['simple_term_menu'] = None; import wn.cli, wn.menu"
		subprocess.run([sys.executable, "-c", code], check=True, cwd=PROJECT_ROOT)


if __name__ == "__main__":
	unittest.main()
