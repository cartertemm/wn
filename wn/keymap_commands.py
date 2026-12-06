"""The keymap command: list, set, and unset the Mac keys that the VM gets as other keys."""

import os

from wn.agent import launch_agent_path, start_stopped_agent
from wn.appbundle import keymap_executable_path
from wn.config import REMOVE_SETTING, load_config, update_config_file
from wn.errors import WnError
from wn.invocation import wn_command
from wn.keymap import KEYPAD_PREFIX, UTM_DROPPED_TARGETS, canonical_key

KEYMAP_COMMAND = "keymap"
NUM_LOCK_NOTE = "Keep Num Lock off in Windows, or this key types a digit."
DROPPED_TARGET_WARNING = "UTM drops {}. The mapping works only in wn grab."
INSTALL_HINT = "Run {wn} agent --install so the key map works in the UTM window."


def _print(output, line):
	output.write(line + "\n")


def _mapping_line(source, target):
	return "{} -> {}".format(source, target)


def _save(keymap, output):
	update_config_file({"keymap": keymap or REMOVE_SETTING})
	installed = os.path.exists(launch_agent_path())
	if installed:
		start_stopped_agent(output)
	if not installed or not os.path.exists(keymap_executable_path()):
		_print(output, INSTALL_HINT.format(wn=wn_command()))


def list_mappings(output):
	keymap = load_config().keymap
	if not keymap:
		_print(output, "No key mappings")
	for source in sorted(keymap):
		_print(output, _mapping_line(source, keymap[source]))


def set_mapping(source, target, output):
	source = canonical_key(source)
	target = canonical_key(target)
	keymap = dict(load_config().keymap, **{source: target})
	_print(output, _mapping_line(source, target))
	if target.startswith(KEYPAD_PREFIX):
		_print(output, NUM_LOCK_NOTE)
	if target in UTM_DROPPED_TARGETS:
		_print(output, DROPPED_TARGET_WARNING.format(target))
	_save(keymap, output)


def unset_mapping(source, output):
	source = canonical_key(source)
	keymap = dict(load_config().keymap)
	if source not in keymap:
		raise WnError("{} is not in the key map. Run {wn} {} list to see the mappings".format(source, KEYMAP_COMMAND, wn=wn_command()))
	_print(output, "Removed {}".format(_mapping_line(source, keymap.pop(source))))
	_save(keymap, output)
