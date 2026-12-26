import io
import os
import unittest
from unittest import mock

from wn.progress import LOG_INTERVAL_SECONDS, LOG_PERCENT_STEP, Progress


class Terminal(io.StringIO):
	def isatty(self):
		return True


class ProgressTestCase(unittest.TestCase):
	def setUp(self):
		self.now = 0
		self.lines = []

	def progress(self, output=None, **options):
		return Progress("Windows ISO", output, self.lines.append, clock=lambda: self.now, **options)


class InPlaceTests(ProgressTestCase):
	def setUp(self):
		super().setUp()
		self.terminal = Terminal()

	def drawn(self):
		return [part.replace("\x1b[K", "") for part in self.terminal.getvalue().split("\r")[1:]]

	def run_to_full(self, seconds_per_percent, **options):
		with self.progress(self.terminal, **options) as progress:
			for percent in range(101):
				progress.update(percent, "x")
				self.now += seconds_per_percent

	def test_line_changes_every_percent_by_default(self):
		self.run_to_full(1)
		self.assertEqual(self.drawn()[:2], ["Windows ISO: 0%, x", "Windows ISO: 1%, x"])
		self.assertEqual(len(self.drawn()), 101)
		self.assertEqual(self.lines, [])

	def test_percent_step_is_customizable(self):
		self.run_to_full(1, percent_step=25)
		self.assertEqual(self.drawn(), ["Windows ISO: {}%, x".format(percent) for percent in (0, 25, 50, 75)] + ["Windows ISO: 100%, x\n"])

	def test_fast_progress_changes_at_most_once_a_second_and_shows_the_end(self):
		self.run_to_full(0.125)
		self.assertEqual(self.drawn()[1], "Windows ISO: 8%, x")
		self.assertEqual(self.drawn()[-1], "Windows ISO: 100%, x\n")
		self.assertEqual(len(self.drawn()), 14)

	def test_same_percent_is_not_drawn_again(self):
		progress = self.progress(self.terminal)
		progress.update(3, "x")
		self.now = 1000
		progress.update(3, "y")
		self.assertEqual(self.drawn(), ["Windows ISO: 3%, x"])

	def test_unknown_total(self):
		progress = self.progress(self.terminal)
		progress.update(None, "1.0 MB")
		progress.update(None, "2.0 MB")
		self.now = LOG_INTERVAL_SECONDS
		progress.update(None, "3.0 MB")
		self.assertEqual(self.drawn(), ["Windows ISO: 1.0 MB", "Windows ISO: 3.0 MB"])

	def test_error_starts_on_a_new_line(self):
		with self.assertRaises(KeyboardInterrupt), self.progress(self.terminal) as progress:
			progress.update(3, "x")
			raise KeyboardInterrupt
		self.assertTrue(self.terminal.getvalue().endswith("\n"))

	def test_nothing_is_written_without_an_update(self):
		with self.progress(self.terminal):
			pass
		self.assertEqual(self.terminal.getvalue(), "")

	def test_line_fits_the_terminal(self):
		with mock.patch("shutil.get_terminal_size", return_value=os.terminal_size((10, 24))):
			self.progress(self.terminal).update(3, "x")
		self.assertEqual(self.drawn(), ["Windows I"])


class SeparateLinesTests(ProgressTestCase):
	def test_lines_are_throttled_by_percent(self):
		output = io.StringIO()
		with self.progress(output) as progress:
			for percent in range(1, 101):
				progress.update(percent, "x")
		self.assertEqual(len(self.lines), 100 // LOG_PERCENT_STEP)
		self.assertEqual(self.lines[-1], "Windows ISO: 100% (x)")
		self.assertEqual(output.getvalue(), "")

	def test_larger_percent_step_applies(self):
		progress = self.progress(percent_step=50)
		for percent in range(1, 101):
			progress.update(percent, "x")
		self.assertEqual(self.lines, ["Windows ISO: 50% (x)", "Windows ISO: 100% (x)"])

	def test_line_after_interval_without_percent_step(self):
		progress = self.progress()
		self.now = LOG_INTERVAL_SECONDS
		progress.update(0, "0.0 of 8.5 GB")
		self.assertEqual(self.lines, ["Windows ISO: 0% (0.0 of 8.5 GB)"])

	def test_unknown_total(self):
		progress = self.progress()
		progress.update(None, "1.0 MB")
		self.now = LOG_INTERVAL_SECONDS
		progress.update(None, "42.0 MB")
		self.assertEqual(self.lines, ["Windows ISO: 42.0 MB"])


if __name__ == "__main__":
	unittest.main()
