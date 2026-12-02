import os
import shlex
import tempfile
import unittest
from unittest import mock

from wn import invocation
from wn.invocation import SCRIPT_NAME, detect_wn_command, python_command, wn_command


PYTHON = "/usr/bin/python3"


class PythonCommandTests(unittest.TestCase):
	def test_the_python_on_path_is_named(self):
		self.assertEqual(python_command("/opt/bin/python3.13", lambda name: "/opt/bin/python3.13"), "python3.13")

	def test_a_python_that_path_finds_elsewhere_is_a_full_path(self):
		self.assertEqual(python_command("/src/.venv/bin/python", lambda name: "/usr/bin/python"), "/src/.venv/bin/python")

	def test_a_python_path_with_a_space_is_quoted(self):
		self.assertEqual(python_command("/My Env/bin/python", lambda name: None), "'/My Env/bin/python'")

	def test_an_unknown_python_is_python3(self):
		self.assertEqual(python_command("", lambda name: None), "python3")


class DetectTests(unittest.TestCase):
	def setUp(self):
		self.directory = tempfile.TemporaryDirectory()
		self.addCleanup(self.directory.cleanup)
		self.script = os.path.join(self.directory.name, "wn")
		open(self.script, "w").close()

	def test_run_as_a_module_by_the_python_on_path(self):
		self.assertEqual(detect_wn_command("/src/wn/wn/__main__.py", lambda name: "/usr/bin/python3", "/usr/bin/python3"), "python3 -m wn")

	def test_run_as_a_module_by_a_python_not_on_path(self):
		self.assertEqual(detect_wn_command("/src/wn/wn/__main__.py", lambda name: "/usr/bin/python", "/src/wn/.venv/bin/python"), "/src/wn/.venv/bin/python -m wn")

	def test_the_script_on_path(self):
		self.assertEqual(detect_wn_command(self.script, lambda name: self.script, PYTHON), SCRIPT_NAME)

	def test_a_symlink_on_path_to_the_script(self):
		link = os.path.join(self.directory.name, "link")
		os.symlink(self.script, link)
		self.assertEqual(detect_wn_command(self.script, lambda name: link, PYTHON), SCRIPT_NAME)

	def test_a_script_that_is_not_on_path(self):
		self.assertEqual(detect_wn_command(self.script, lambda name: None, PYTHON), shlex.quote(self.script))

	def test_another_wn_on_path(self):
		self.assertEqual(detect_wn_command(self.script, lambda name: "/usr/local/bin/wn", PYTHON), shlex.quote(self.script))

	def test_a_relative_path_becomes_absolute(self):
		self.addCleanup(os.chdir, os.getcwd())
		os.chdir(self.directory.name)
		self.assertEqual(detect_wn_command("wn", lambda name: None, PYTHON), shlex.quote(os.path.abspath("wn")))

	def test_a_path_with_a_space_is_quoted(self):
		script = os.path.join(self.directory.name, "My Tools wn")
		open(script, "w").close()
		self.assertEqual(detect_wn_command(script, lambda name: None, PYTHON), shlex.quote(script))

	def test_python_c_is_wn(self):
		self.assertEqual(detect_wn_command("-c", lambda name: None, PYTHON), SCRIPT_NAME)

	def test_an_empty_argv0_is_wn(self):
		self.assertEqual(detect_wn_command("", lambda name: None, PYTHON), SCRIPT_NAME)


class CacheTests(unittest.TestCase):
	def test_works_it_out_once(self):
		with mock.patch.object(invocation, "_command", None), mock.patch("sys.argv", ["/bin/wn"]), mock.patch("os.path.isfile", return_value=True), mock.patch("shutil.which", return_value="/bin/wn") as which:
			self.assertEqual(wn_command(), SCRIPT_NAME)
			self.assertEqual(wn_command(), SCRIPT_NAME)
		self.assertEqual(which.call_count, 1)
