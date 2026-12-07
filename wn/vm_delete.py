"""Find and remove everything wn made on the Mac for one VM, or for every VM."""

import dataclasses
import functools
import os
import shutil
from typing import Callable

from wn.agent import LOG_PATH, camera_pid_file_path, launch_agent_path, uninstall_launch_agent
from wn.battery_file import battery_file_path
from wn.clipboard import secret_path
from wn.config import config_path, remove_vm_settings
from wn.downloads import DEFAULT_DOWNLOADS_DIR
from wn.errors import WnError
from wn.invocation import wn_command
from wn.share_sftp import remove_file, remove_host_key, share_paths
from wn.shares import SUPPORT_DIRECTORY, shares_for_vm
from wn.utm_config import camera_socket_file, qmp_socket_file

EXIT_SUCCESS = 0
EXIT_FAILURE = 1


@dataclasses.dataclass(frozen=True)
class DeleteItem:
	"""A thing to remove. An item with ``needs_success`` is kept when an item before it failed, so that the next run finds the same items."""
	label: str
	remove: Callable[[], object]
	needs_success: bool = False


def _vm_items(name, config, backend, in_utm, battery_files_kept=()):
	items = []
	if in_utm:
		items.append(DeleteItem("the VM {} in UTM, with its disk".format(name), backend.delete))
	files = [
		("the QMP socket", qmp_socket_file(name)),
		("the session QMP socket", qmp_socket_file(name, session=True)),
		("the camera socket", camera_socket_file(name)),
		("the clipboard token", secret_path(name)),
	]
	battery_file = battery_file_path(name, config.vm(name))
	if battery_file not in battery_files_kept:
		files.append(("the battery file", battery_file))
	for label, path in files:
		if os.path.exists(path):
			items.append(DeleteItem("{} {}".format(label, path), functools.partial(remove_file, path)))
	paths = share_paths()
	for share in shares_for_vm(config.shares, name):
		items.append(_share_item(paths, share))
	if os.path.exists(paths.client_key(name)) or os.path.exists(paths.client_public_key(name)):
		items.append(DeleteItem("the share client key {}".format(paths.client_key(name)), functools.partial(_remove_client_key, paths, name)))
	pid_file = camera_pid_file_path(name)
	if os.path.exists(pid_file):
		items.append(DeleteItem("the camera pid file {}".format(pid_file), functools.partial(remove_file, pid_file)))
	return items


def _share_item(paths, share):
	return DeleteItem("the host keys and the log of share {}".format(share.name), functools.partial(_remove_share_files, paths, share.name))


def _agent_items():
	if not os.path.exists(launch_agent_path()):
		return []
	return [DeleteItem("the wn agent launch agent, {}, and its log {}".format(launch_agent_path(), os.path.expanduser(LOG_PATH)), _uninstall_agent)]


def plan_delete(name, config, backend, in_utm):
	"""Return the items to remove for VM ``name``, in removal order. Only things that exist are listed. A battery file that another VM in the config also uses stays. The agent goes with the last VM in the config, unless the key map needs it. The VM's settings go last, and only when every other item was removed, so that a failed run can be repeated."""
	others = {battery_file_path(other, settings) for other, settings in config.vms.items() if other != name}
	items = _vm_items(name, config, backend, in_utm, others)
	if not set(config.vms) - {name} and not config.keymap:
		items += _agent_items()
	if os.path.exists(config_path()) and (name in config.vms or shares_for_vm(config.shares, name)):
		items.append(DeleteItem("the settings for {} in {}".format(name, config_path()), functools.partial(remove_vm_settings, name), needs_success=True))
	return items


def plan_delete_all(config, machines):
	"""Return the items to remove every VM in the config, the host keys and logs of every share, the agent, the wn support folder, and the config file. ``machines`` maps each VM name to its backend and whether UTM has it. The config file goes only when every other item was removed."""
	items = []
	removed_battery_files = set()
	for name in config.vms:
		backend, in_utm = machines[name]
		items += _vm_items(name, config, backend, in_utm, removed_battery_files)
		removed_battery_files.add(battery_file_path(name, config.vm(name)))
	paths = share_paths()
	items += [_share_item(paths, share) for share in config.shares if share.vm not in config.vms]
	items += _agent_items()
	support = os.path.expanduser(SUPPORT_DIRECTORY)
	if os.path.exists(support):
		items.append(DeleteItem("the folder {} with the download cache, the share files, and wn-agent.app".format(support), functools.partial(shutil.rmtree, support)))
	if os.path.exists(config_path()):
		items.append(DeleteItem("the config file {}".format(config_path()), functools.partial(remove_file, config_path()), needs_success=True))
	return items


def plan_cache_delete():
	"""Return the item that removes the download cache, or no items when there is no cache."""
	cache = os.path.expanduser(DEFAULT_DOWNLOADS_DIR)
	if not os.path.exists(cache):
		return []
	return [DeleteItem("the download cache {}".format(cache), functools.partial(shutil.rmtree, cache))]


def run_delete(items, output, errors):
	"""Remove each item in order. Report a failure and go on with the rest. Return the exit code."""
	failed = False
	for item in items:
		if failed and item.needs_success:
			output.write("Kept {}, so that wn delete can run again\n".format(item.label))
			continue
		try:
			item.remove()
		except (OSError, WnError) as error:
			errors.write("wn: error: cannot remove {}: {}\n".format(item.label, error))
			failed = True
			continue
		output.write("Removed {}\n".format(item.label))
	if failed:
		errors.write("wn: error: some items were not removed. Fix the errors above, then run {} delete again\n".format(wn_command()))
		return EXIT_FAILURE
	return EXIT_SUCCESS


def _uninstall_agent():
	uninstall_launch_agent()
	remove_file(os.path.expanduser(LOG_PATH))


def _remove_share_files(paths, name):
	remove_host_key(paths, name)
	remove_file(paths.log_file(name))


def _remove_client_key(paths, name):
	remove_file(paths.client_key(name))
	remove_file(paths.client_public_key(name))
