"""The keymap command: list the key names, and list, set, and unset the Mac keys that the VM gets as other keys."""

import os

from wn.agent import launch_agent_path, start_stopped_agent
from wn.appbundle import keymap_executable_path
from wn.config import REMOVE_SETTING, load_config_skipping_bad_entries, update_config_file
from wn.errors import WnError
from wn.invocation import wn_command
from wn.keymap import HID_USAGES, KEYPAD_PREFIX, UTM_DROPPED_TARGETS, canonical_key
from wn.keys import ALIASES, DIGIT_QCODES, LETTER_QCODES, MODIFIER_QCODES

KEYMAP_COMMAND = "keymap"
NUM_LOCK_NOTE = "Keep Num Lock off in Windows, or this key types a digit."
DROPPED_TARGET_WARNING = "UTM drops {}. The mapping works only in wn grab."
INSTALL_HINT = "Run {wn} agent --install so the key map works in the UTM window."
SKIPPED_ENTRY_NOTE = "Ignoring a bad entry: {}. The next change made with wn keymap set or unset drops it."


def _print(output, line):
	output.write(line + "\n")


def _mapping_line(source, target):
	return "{} -> {}".format(source, target)


def _load_keymap(output):
	config, problems = load_config_skipping_bad_entries()
	for problem in problems:
		_print(output, SKIPPED_ENTRY_NOTE.format(problem))
	return dict(config.keymap)


def _save(keymap, output):
	update_config_file({"keymap": keymap or REMOVE_SETTING})
	installed = os.path.exists(launch_agent_path())
	if installed:
		start_stopped_agent(output)
	if not installed or not os.path.exists(keymap_executable_path()):
		_print(output, INSTALL_HINT.format(wn=wn_command()))


def list_mappings(output):
	keymap = _load_keymap(output)
	if not keymap:
		_print(output, "No key mappings")
	for source in sorted(keymap):
		_print(output, _mapping_line(source, keymap[source]))


def list_keys(output):
	others = [name for name in HID_USAGES if name not in MODIFIER_QCODES + LETTER_QCODES + DIGIT_QCODES]
	for name in MODIFIER_QCODES + tuple(others):
		aliases = [alias for alias, target in ALIASES.items() if target == name]
		_print(output, "{} ({})".format(name, ", ".join(aliases)) if aliases else name)
	_print(output, "Any letter or number")


def set_mapping(source, target, output):
	source = canonical_key(source)
	target = canonical_key(target)
	keymap = dict(_load_keymap(output), **{source: target})
	_print(output, _mapping_line(source, target))
	if target.startswith(KEYPAD_PREFIX):
		_print(output, NUM_LOCK_NOTE)
	if target in UTM_DROPPED_TARGETS:
		_print(output, DROPPED_TARGET_WARNING.format(target))
	_save(keymap, output)


def unset_mapping(source, output):
	source = canonical_key(source)
	keymap = _load_keymap(output)
	if source not in keymap:
		raise WnError("{} is not in the key map. Run {wn} {} list to see the mappings".format(source, KEYMAP_COMMAND, wn=wn_command()))
	_print(output, "Removed {}".format(_mapping_line(source, keymap.pop(source))))
	_save(keymap, output)
