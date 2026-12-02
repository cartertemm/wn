import os
import shlex
import tempfile
import unittest
from unittest import mock

from wn import invocation
from wn.invocation import MODULE_COMMAND, SCRIPT_NAME, detect_wn_command, wn_command


class DetectTests(unittest.TestCase):
	def setUp(self):
		self.directory = tempfile.TemporaryDirectory()
		self.addCleanup(self.directory.cleanup)
		self.script = os.path.join(self.directory.name, "wn")
		open(self.script, "w").close()

	def test_run_as_a_module(self):
		self.assertEqual(detect_wn_command("/src/wn/wn/__main__.py", lambda name: None), MODULE_COMMAND)

	def test_the_script_on_path(self):
		self.assertEqual(detect_wn_command(self.script, lambda name: self.script), SCRIPT_NAME)

	def test_a_symlink_on_path_to_the_script(self):
		link = os.path.join(self.directory.name, "link")
		os.symlink(self.script, link)
		self.assertEqual(detect_wn_command(self.script, lambda name: link), SCRIPT_NAME)

	def test_a_script_that_is_not_on_path(self):
		self.assertEqual(detect_wn_command(self.script, lambda name: None), shlex.quote(self.script))

	def test_another_wn_on_path(self):
		self.assertEqual(detect_wn_command(self.script, lambda name: "/usr/local/bin/wn"), shlex.quote(self.script))

	def test_a_relative_path_becomes_absolute(self):
		self.addCleanup(os.chdir, os.getcwd())
		os.chdir(self.directory.name)
		self.assertEqual(detect_wn_command("wn", lambda name: None), shlex.quote(os.path.abspath("wn")))

	def test_a_path_with_a_space_is_quoted(self):
		self.assertEqual(detect_wn_command("/My Tools/wn", lambda name: None), "'/My Tools/wn'")


class CacheTests(unittest.TestCase):
	def test_works_it_out_once(self):
		with mock.patch.object(invocation, "_command", None), mock.patch("sys.argv", ["/bin/wn"]), mock.patch("shutil.which", return_value="/bin/wn") as which:
			self.assertEqual(wn_command(), SCRIPT_NAME)
			self.assertEqual(wn_command(), SCRIPT_NAME)
		self.assertEqual(which.call_count, 1)
