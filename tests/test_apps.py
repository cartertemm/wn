import os
import string
import unittest

from wn.apps import APP_NAMES, APPS, apps_named, check_replacements, screen_readers
from wn.downloads import GitHubAsset, GuestScript, Url

COMMAND_FIELDS = {"dir", "file"}
ZIP_SUFFIX = ".zip"


def fields(command):
	return {field for _, field, _, _ in string.Formatter().parse(command) if field is not None}


def downloads_a_zip(app):
	if isinstance(app.source, GitHubAsset):
		return app.source.asset.endswith(ZIP_SUFFIX)
	return isinstance(app.source, Url) and app.source.url.endswith(ZIP_SUFFIX)


def every_command(app):
	return app.commands + app.start_commands


class CatalogTests(unittest.TestCase):
	def test_names_are_unique(self):
		self.assertEqual(len(set(APP_NAMES)), len(APPS))

	def test_commands_use_only_dir_and_file(self):
		for app in APPS:
			for command in every_command(app):
				with self.subTest(app=app.name, command=command):
					self.assertLessEqual(fields(command), COMMAND_FIELDS)

	def test_zip_commands_name_files_inside_the_zip(self):
		for app in (app for app in APPS if downloads_a_zip(app)):
			for command in app.commands:
				with self.subTest(app=app.name, command=command):
					self.assertNotIn("file", fields(command))

	def test_commands_off_the_setup_disc_run_in_cmd(self):
		for app in APPS:
			for command in every_command(app):
				if not fields(command):
					with self.subTest(app=app.name, command=command):
						self.assertTrue(command.startswith("cmd /c "), command)

	def test_guest_scripts_ship_with_wn(self):
		scripts = [app.source for app in APPS if isinstance(app.source, GuestScript)]
		self.assertTrue(scripts)
		for script in scripts:
			with self.subTest(script=script.name):
				self.assertTrue(os.path.isfile(script.path))

	def test_screen_readers_are_the_apps_with_start_commands(self):
		self.assertEqual(screen_readers(APP_NAMES), tuple(app.name for app in APPS if app.start_commands))

	def test_screen_readers_come_in_catalog_order(self):
		self.assertEqual(screen_readers(tuple(reversed(APP_NAMES))), screen_readers(APP_NAMES))

	def test_screen_readers_skip_apps_without_start_commands(self):
		self.assertEqual(screen_readers(tuple(app.name for app in APPS if not app.start_commands)), ())

	def test_apps_named_keeps_catalog_order(self):
		self.assertEqual(apps_named(tuple(reversed(APP_NAMES))), APPS)

	def test_only_one_app_that_replaces_a_program_can_be_chosen(self):
		replaced = [app.replaces for app in APPS if app.replaces]
		program = next(program for program in replaced if replaced.count(program) > 1)
		rivals = tuple(app.name for app in APPS if app.replaces == program)[:2]
		with self.assertRaisesRegex(ValueError, "Choose only one app that replaces {}: ".format(program)):
			check_replacements(rivals)
		for name in rivals:
			check_replacements((name,))


if __name__ == "__main__":
	unittest.main()
