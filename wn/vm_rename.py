"""Rename a VM in UTM and everywhere wn uses its name on the Mac."""

import contextlib
import dataclasses
import functools
import json
import os
import shlex
import unicodedata
from typing import Callable

from wn.backends.utm import STOPPED_STATE
from wn.battery_file import battery_file_path
from wn.clipboard import secret_path
from wn.config import check_vm_name, check_vm_name_case, config_path, rename_vm_settings, vm_names
from wn.errors import WnError
from wn.invocation import wn_command
from wn.setup import open_utm, quit_utm, wait_for_vm
from wn.share_sftp import remove_file, share_paths
from wn.shares import REMOVE_COMMAND, shares_for_vm
from wn.utm_config import BUNDLE_SUFFIX, CONFIG_FILE_NAME, DEFAULT_BUNDLE_DIRECTORY, bundle_uses_default_battery_file, bundle_uses_vm_name, camera_socket_file, check_battery_file, check_qmp_socket_files, default_battery_file, qmp_socket_file, rename_bundle_config

EXIT_SUCCESS = 0
EXIT_FAILURE = 1
MARKER_FILE_NAME = "wn-rename.json"


class RenameError(WnError):
	"""Raised when a VM cannot be renamed."""


@dataclasses.dataclass(frozen=True)
class RenameStep:
	"""A thing to change. ``label`` is printed when ``run`` succeeds."""
	label: str
	run: Callable[[], object]


def bundle_path(name):
	return os.path.join(os.path.expanduser(DEFAULT_BUNDLE_DIRECTORY), name + BUNDLE_SUFFIX)


def _composed(text):
	return unicodedata.normalize("NFC", text)


def exists_exactly(path):
	"""Return True when ``path`` exists with this letter case. macOS file names ignore case, so os.path.exists cannot tell Work.utm from work.utm. UTM can store an accented letter as two characters, so both names are composed first."""
	try:
		return _composed(os.path.basename(path)) in map(_composed, os.listdir(os.path.dirname(path)))
	except FileNotFoundError:
		return False
	except OSError as error:
		raise RenameError("cannot read {}: {}".format(os.path.dirname(path), error)) from None


def _is_taken(source, destination):
	"""Return True when a file other than ``source`` is at ``destination``. Paths that differ only in letter case are the same file."""
	return source.casefold() != destination.casefold() and os.path.lexists(destination)


def _uses_default_battery_file(settings):
	return not settings.battery_file


def _marker_path(name):
	return os.path.join(bundle_path(name), MARKER_FILE_NAME)


def _write_marker(old, new):
	"""Record in the bundle that wn is renaming ``old`` to ``new``. Files that already have the new name then come from this rename."""
	with open(_marker_path(new), "w") as marker:
		json.dump([old, new], marker)


def _has_marker(old, new):
	try:
		with open(_marker_path(new)) as marker:
			return json.load(marker) == [old, new]
	except (OSError, ValueError):
		return False


def _file_moves(old, new, settings):
	"""Return ``(source, destination)`` for each file outside the bundle. The public share key goes before the private key, because the agent makes a new pair when the private key is gone."""
	paths = share_paths()
	moves = [
		(secret_path(old), secret_path(new)),
		(paths.client_public_key(old), paths.client_public_key(new)),
		(paths.client_key(old), paths.client_key(new)),
	]
	if _uses_default_battery_file(settings):
		moves.append((default_battery_file(old), default_battery_file(new)))
	return moves


def _check_battery_file_not_shared(old, new, config):
	if not _uses_default_battery_file(config.vm(old)):
		return
	for other, settings in config.vms.items():
		path = battery_file_path(other, settings)
		if other != old and path in (default_battery_file(old), default_battery_file(new)):
			raise RenameError("the battery_file setting of {} in {} is {}, which the rename needs to move or replace. Change that setting, then try again".format(other, config_path(), path))


def _check_bundle(old, new, settings, bundle):
	uses_default = bundle_uses_default_battery_file(bundle, old)
	if uses_default and _uses_default_battery_file(settings):
		check_battery_file(default_battery_file(new))


def _check_settings(old, new, config):
	settings = config.vm(old)
	shares = shares_for_vm(config.shares, new)
	if shares:
		raise RenameError("the config still has shares for an earlier VM named '{}': {}. Remove each one with {} {} SHARE, or pick another name".format(new, ", ".join(share.name for share in shares), wn_command(), REMOVE_COMMAND))
	_check_battery_file_not_shared(old, new, config)
	if settings.qmp_socket in (qmp_socket_file(old), qmp_socket_file(old, session=True)):
		raise RenameError("the qmp_socket setting of {} in {} uses the old name. Remove the setting, because wn finds the socket without it, then try again".format(old, config_path()))


def _check_bundle_can_move(old, new, names):
	if not exists_exactly(bundle_path(old)):
		raise RenameError("cannot find the UTM bundle {}. {} rename works only with VMs in the UTM documents folder".format(bundle_path(old), wn_command()))
	if old not in names:
		raise RenameError("UTM has no VM named '{}'".format(old))
	if new in names:
		raise RenameError("UTM already has a VM named '{}'. Pick another name".format(new))
	if _is_taken(bundle_path(old), bundle_path(new)):
		raise RenameError("{} already exists. Move it away or pick another name".format(bundle_path(new)))


def _check_moved_bundle(old, new):
	"""Raise when nothing shows that the bundle with the new name is VM ``old``. It can be another VM that only has that name."""
	if not _has_marker(old, new) and not bundle_uses_vm_name(bundle_path(new), old):
		raise RenameError("cannot find the UTM bundle {}, and {} looks like a different VM. If it is the same VM, rename it back to '{}' in UTM, then try again".format(bundle_path(old), bundle_path(new), old))


def _check_no_leftover_files(old, new, settings, moved):
	"""Raise when a file already has the new name. When the bundle has the new name too, the message must not suggest wn delete, because that would delete the VM."""
	if moved:
		advice = "Move it away, then try again"
	else:
		advice = "Run {} delete {} to remove it, or pick another name".format(wn_command(), shlex.quote(new))
	for source, destination in _file_moves(old, new, settings):
		if _is_taken(source, destination):
			raise RenameError("{} is left from an earlier VM named '{}'. {}".format(destination, new, advice))


def check_rename(old, new, config, machines):
	"""Raise when VM ``old`` cannot be renamed to ``new``. ``machines`` holds ``(uuid, state, name)`` for every VM in UTM. A bundle that already has the new name is accepted, because a failed run or a rename in UTM moved it, unless UTM lists both names or nothing in the bundle uses the old name, which means they are two VMs. Other files with the new name are accepted only when the bundle has the marker of a failed run."""
	check_vm_name(new)
	check_qmp_socket_files(new)
	if old not in config.vms:
		raise RenameError("the config has no VM named '{}'. VMs: {}".format(old, vm_names(config)))
	if new == old:
		raise RenameError("the VM is already named '{}'".format(new))
	if new in config.vms:
		raise RenameError("the config already has a VM named '{}'. Pick another name".format(new))
	check_vm_name_case(new, [name for name in config.vms if name != old])
	settings = config.vm(old)
	_check_settings(old, new, config)
	names = {name for _, _, name in machines}
	moved = not exists_exactly(bundle_path(old)) and exists_exactly(bundle_path(new)) and not {old, new} <= names
	if moved:
		_check_moved_bundle(old, new)
	else:
		_check_bundle_can_move(old, new, names)
	if not (moved and _has_marker(old, new)):
		_check_no_leftover_files(old, new, settings, moved)
	_check_bundle(old, new, settings, bundle_path(new if moved else old))
	running = [name for _, state, name in machines if state != STOPPED_STATE]
	if running:
		raise RenameError("{wn} rename restarts UTM, which stops every running VM. Stop each VM with {wn} stop NAME, then run {wn} rename again. Running: {}".format(", ".join(running), wn=wn_command()))


def _move_step(source, destination):
	return RenameStep("Moved {} to {}".format(source, destination), functools.partial(os.rename, source, destination))


def _remove_step(path):
	return RenameStep("Removed {}".format(path), functools.partial(remove_file, path))


def _update_bundle(old, new, settings):
	_write_marker(old, new)
	rename_bundle_config(bundle_path(new), old, new, rename_battery_file=_uses_default_battery_file(settings))


def _update_config(old, new):
	rename_vm_settings(old, new)
	with contextlib.suppress(OSError):
		os.remove(_marker_path(new))


def _open_utm_and_wait(backend, name):
	open_utm()
	wait_for_vm(backend, name)


def plan_rename(old, new, settings, new_backend):
	"""Return the steps that rename VM ``old`` to ``new``, in order. ``new_backend`` is the backend for ``new``. A run after a failed one does only what is left, and keeps the files that the failed run moved. The config changes last, so ``old`` stays in it until everything else worked."""
	steps = [RenameStep("Quit UTM", lambda: quit_utm())]
	if exists_exactly(bundle_path(old)):
		steps.append(_move_step(bundle_path(old), bundle_path(new)))
	steps.append(RenameStep(
		"Updated the VM name and the QEMU arguments in {}".format(os.path.join(bundle_path(new), CONFIG_FILE_NAME)),
		functools.partial(_update_bundle, old, new, settings),
	))
	for source, destination in _file_moves(old, new, settings):
		if exists_exactly(source):
			steps.append(_remove_step(source) if _is_taken(source, destination) else _move_step(source, destination))
	for socket in (qmp_socket_file(old), qmp_socket_file(old, session=True), camera_socket_file(old)):
		if exists_exactly(socket):
			steps.append(_remove_step(socket))
	steps.append(RenameStep("Opened UTM, which now lists {}".format(new), functools.partial(_open_utm_and_wait, new_backend, new)))
	steps.append(RenameStep("Renamed {} to {} in {}".format(old, new, config_path()), functools.partial(_update_config, old, new)))
	return steps


def run_rename(steps, old, new, output, errors):
	"""Run each step in order and stop at the first failure. Return the exit code."""
	for step in steps:
		try:
			step.run()
		except (OSError, WnError) as error:
			errors.write("wn: error: {}\n".format(error))
			errors.write("wn: error: fix the error above, then run {} rename {} {} again\n".format(wn_command(), shlex.quote(old), shlex.quote(new)))
			return EXIT_FAILURE
		output.write(step.label + "\n")
		output.flush()
	return EXIT_SUCCESS
