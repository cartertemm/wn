"""Work out the command that started wn, so printed hints name the command the user typed."""

import os
import shlex
import shutil
import sys

MODULE_COMMAND = "python3 -m wn"
SCRIPT_NAME = "wn"

_command = None


def detect_wn_command(argv0, which):
	"""Return python3 -m wn when ``argv0`` is wn's __main__.py, wn when ``which`` finds the script that ran, else the script's quoted full path."""
	if os.path.basename(argv0) == "__main__.py":
		return MODULE_COMMAND
	path = os.path.abspath(argv0)
	found = which(SCRIPT_NAME)
	if found is not None and os.path.realpath(found) == os.path.realpath(path):
		return SCRIPT_NAME
	return shlex.quote(path)


def wn_command():
	"""Return the command that started this process, worked out on the first call."""
	global _command
	if _command is None:
		_command = detect_wn_command(sys.argv[0], shutil.which)
	return _command
