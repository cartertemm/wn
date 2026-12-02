"""Work out the command that started wn, so printed hints name the command the user typed."""

import os
import shlex
import shutil
import sys

DEFAULT_PYTHON = "python3"
SCRIPT_NAME = "wn"

_command = None


def python_command(executable, which):
	"""Return the name of ``executable`` when ``which`` finds that same path, else its quoted full path."""
	executable = executable or DEFAULT_PYTHON
	name = os.path.basename(executable)
	found = which(name)
	if found is not None and os.path.abspath(found) == os.path.abspath(executable):
		return name
	return shlex.quote(executable)


def detect_wn_command(argv0, which, executable):
	"""Return the Python that ran wn followed by -m wn when ``argv0`` is wn's __main__.py, wn when ``which`` finds the script that ran or ``argv0`` is not a file, else the script's quoted full path."""
	if os.path.basename(argv0) == "__main__.py":
		return python_command(executable, which) + " -m wn"
	if not os.path.isfile(argv0):
		return SCRIPT_NAME
	path = os.path.abspath(argv0)
	found = which(SCRIPT_NAME)
	if found is not None and os.path.realpath(found) == os.path.realpath(path):
		return SCRIPT_NAME
	return shlex.quote(path)


def wn_command():
	"""Return the command that started this process, worked out on the first call."""
	global _command
	if _command is None:
		_command = detect_wn_command(sys.argv[0], shutil.which, sys.executable)
	return _command
