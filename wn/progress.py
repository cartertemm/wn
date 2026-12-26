"""Show the progress of a long task."""

import shutil
import time

DEFAULT_PERCENT_STEP = 1
REDRAW_SECONDS = 1
LOG_PERCENT_STEP = 5
LOG_INTERVAL_SECONDS = 10
FULL_PERCENT = 100
FALLBACK_COLUMNS = 80
CLEAR_TO_LINE_END = "\x1b[K"


class Progress:
	"""Show progress as one line that updates in place when ``output`` is a terminal, else as separate lines through ``report``.

	The line changes each time the progress grows by ``percent_step``, at most once a second. Separate lines are at least ``LOG_PERCENT_STEP`` percent or ``LOG_INTERVAL_SECONDS`` apart.
	Use it as a context manager so that later output starts on a new line.
	"""

	def __init__(self, label, output=None, report=print, percent_step=DEFAULT_PERCENT_STEP, clock=time.monotonic):
		self._label = label
		self._output = output
		self._report = report
		self._percent_step = percent_step
		self._clock = clock
		self._in_place = output is not None and output.isatty()
		self._drawn = False
		self._last_percent = 0
		self._last_time = clock()

	def __enter__(self):
		return self

	def __exit__(self, *_):
		if self._drawn:
			self._output.write("\n")
			self._output.flush()

	def update(self, percent, detail):
		"""Show ``percent`` and ``detail``, such as "3.8 of 8.5 GB", if a change is due. ``percent`` is None when the total is unknown."""
		now = self._clock()
		if not self._is_due(percent, now - self._last_time):
			return
		if self._in_place:
			self._draw(detail if percent is None else "{}%, {}".format(percent, detail))
		else:
			self._report("{}: {}".format(self._label, detail if percent is None else "{}% ({})".format(percent, detail)))
		self._last_percent = percent or 0
		self._last_time = now

	def _is_due(self, percent, elapsed):
		if self._in_place and not self._drawn:
			return True
		if percent is None:
			return elapsed >= LOG_INTERVAL_SECONDS
		if percent >= FULL_PERCENT > self._last_percent:
			return True
		growth = percent - self._last_percent
		if self._in_place:
			return growth >= self._percent_step and elapsed >= REDRAW_SECONDS
		return growth >= max(self._percent_step, LOG_PERCENT_STEP) or elapsed >= LOG_INTERVAL_SECONDS

	def _draw(self, text):
		columns = shutil.get_terminal_size().columns or FALLBACK_COLUMNS
		line = "{}: {}".format(self._label, text)[:columns - 1]
		self._output.write("\r" + line + CLEAR_TO_LINE_END)
		self._output.flush()
		self._drawn = True
