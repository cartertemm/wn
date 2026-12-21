"""Rename a VM in UTM and everywhere wn uses its name on the Mac."""

import dataclasses
import functools
import os
import shlex
from typing import Callable

from wn.clipboard import secret_path
from wn.config import check_vm_name, check_vm_name_case, config_path, rename_vm_settings, vm_names
from wn.errors import WnError
from wn.invocation import wn_command
from wn.setup import STOPPED_STATE, open_utm, quit_utm, wait_for_vm
from wn.share_sftp import remove_file, share_paths
from wn.utm_config import BUNDLE_SUFFIX, CONFIG_FILE_NAME, DEFAULT_BUNDLE_DIRECTORY, camera_socket_file, check_battery_file, check_qmp_socket_files, default_battery_file, qmp_socket_file, rename_bundle_config

EXIT_SUCCESS = 0
EXIT_FAILURE = 1


class RenameError(WnError):
	"""Raised when a VM cannot be renamed."""


@dataclasses.dataclass(frozen=True)
class RenameStep:
	"""A thing to change. ``label`` is printed when ``run`` succeeds."""
	label: str
	run: Callable[[], object]


def bundle_path(name):
	return os.path.join(os.path.expanduser(DEFAULT_BUNDLE_DIRECTORY), name + BUNDLE_SUFFIX)


def exists_exactly(path):
	"""Return True when ``path`` exists with this letter case. macOS file names ignore case, so os.path.exists cannot tell Work.utm from work.utm."""
	try:
		return os.path.basename(path) in os.listdir(os.path.dirname(path))
	except FileNotFoundError:
		return False
	except OSError as error:
		raise RenameError("cannot read {}: {}".format(os.path.dirname(path), error)) from None


def _is_taken(source, destination):
	"""Return True when a file other than ``source`` is at ``destination``. Paths that differ only in letter case are the same file."""
	return source.casefold() != destination.casefold() and os.path.lexists(destination)


def _uses_default_battery_file(settings):
	return settings.battery_file is None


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


def _check_settings(old, new, settings):
	if settings.battery_sync and _uses_default_battery_file(settings):
		check_battery_file(default_battery_file(new))
	if settings.qmp_socket in (qmp_socket_file(old), qmp_socket_file(old, session=True)):
		raise RenameError("the qmp_socket setting of {} in {} uses the old name. Remove the setting, because wn finds the socket without it, then try again".format(old, config_path()))


def _check_first_run(old, new, settings, names):
	if not exists_exactly(bundle_path(old)):
		raise RenameError("cannot find the UTM bundle {}. {} rename works only with VMs in the UTM documents folder".format(bundle_path(old), wn_command()))
	if old not in names:
		raise RenameError("UTM has no VM named '{}'".format(old))
	if new in names:
		raise RenameError("UTM already has a VM named '{}'. Pick another name".format(new))
	if _is_taken(bundle_path(old), bundle_path(new)):
		raise RenameError("{} already exists. Move it away or pick another name".format(bundle_path(new)))
	for source, destination in _file_moves(old, new, settings):
		if _is_taken(source, destination):
			raise RenameError("{} is left from an earlier VM named '{}'. Run {} delete {} to remove it, or pick another name".format(destination, new, wn_command(), shlex.quote(new)))


def check_rename(old, new, config, machines):
	"""Raise when VM ``old`` cannot be renamed to ``new``. ``machines`` holds ``(uuid, state, name)`` for every VM in UTM. A bundle that a failed run already moved is accepted, unless UTM lists both names, which means they are two VMs."""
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
	_check_settings(old, new, settings)
	names = {name for _, _, name in machines}
	resumed = not exists_exactly(bundle_path(old)) and exists_exactly(bundle_path(new)) and not {old, new} <= names
	if not resumed:
		_check_first_run(old, new, settings, names)
	running = [name for _, state, name in machines if state != STOPPED_STATE]
	if running:
		raise RenameError("{wn} rename restarts UTM, which stops every running VM. Stop each VM with {wn} stop NAME, then run {wn} rename again. Running: {}".format(", ".join(running), wn=wn_command()))


def _move_step(source, destination):
	return RenameStep("Moved {} to {}".format(source, destination), functools.partial(os.rename, source, destination))


def _remove_step(path):
	return RenameStep("Removed {}".format(path), functools.partial(remove_file, path))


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
		functools.partial(rename_bundle_config, bundle_path(new), old, new, rename_battery_file=_uses_default_battery_file(settings)),
	))
	for source, destination in _file_moves(old, new, settings):
		if exists_exactly(source):
			steps.append(_remove_step(source) if _is_taken(source, destination) else _move_step(source, destination))
	for socket in (qmp_socket_file(old), qmp_socket_file(old, session=True), camera_socket_file(old)):
		if exists_exactly(socket):
			steps.append(_remove_step(socket))
	steps.append(RenameStep("Opened UTM, which now lists {}".format(new), functools.partial(_open_utm_and_wait, new_backend, new)))
	steps.append(RenameStep("Renamed {} to {} in {}".format(old, new, config_path()), functools.partial(rename_vm_settings, old, new)))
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
