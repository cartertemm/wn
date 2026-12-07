"""Map Mac keys to other keys for the VM with macOS UserKeyMapping."""

from wn.errors import WnError
from wn.keys import DIGIT_QCODES, FUNCTION_QCODES, LETTER_QCODES, KeyNameError, name_to_qcode

UTM_DROPPED_TARGETS = ("insert",)
KEYPAD_PREFIX = "kp_"
HIDUTIL_KEYBOARD_PAGE = 0x700000000
KEYPAD_DIGITS = tuple(KEYPAD_PREFIX + digit for digit in "1234567890")


def _usage_run(names, first):
	return {name: first + offset for offset, name in enumerate(names)}


HID_USAGES = {
	**_usage_run(LETTER_QCODES, 0x04),
	**_usage_run(DIGIT_QCODES[1:] + DIGIT_QCODES[:1], 0x1E),
	**_usage_run(("ret", "esc", "backspace", "tab", "spc", "minus", "equal", "bracket_left", "bracket_right", "backslash"), 0x28),
	**_usage_run(("semicolon", "apostrophe", "grave_accent", "comma", "dot", "slash", "caps_lock"), 0x33),
	**_usage_run(FUNCTION_QCODES, 0x3A),
	**_usage_run(("print", "scroll_lock", "pause", "insert", "home", "pgup", "delete", "end", "pgdn", "right", "left", "down", "up"), 0x46),
	**_usage_run(("kp_divide", "kp_multiply", "kp_subtract", "kp_add", "kp_enter") + KEYPAD_DIGITS + ("kp_decimal",), 0x54),
	"menu": 0x65,
	"kp_equals": 0x67,
	**_usage_run(("audiomute", "volumeup", "volumedown"), 0x7F),
	"kp_comma": 0x85,
	**_usage_run(("ctrl", "shift", "alt", "meta_l", "ctrl_r", "shift_r", "alt_r", "meta_r"), 0xE0),
}


class KeymapError(WnError):
	"""Raised when a key map has a bad entry."""


def canonical_key(name):
	"""Return the canonical wn key name for ``name`` or one of its aliases."""
	qcode = name_to_qcode(name.strip().lower())
	if qcode not in HID_USAGES:
		raise KeyNameError("the key '{}' has no HID usage, so it cannot be in the key map".format(name))
	return qcode


def keymap_entry_problem(source, target):
	"""Return what is wrong with the key map entry ``source``: ``target``, or None when both are canonical key names that have HID usages."""
	if not isinstance(target, str):
		return "the value for '{}' must be a key name".format(source)
	for name in (source, target):
		if name in HID_USAGES:
			continue
		try:
			return "use the key name '{}' in place of '{}'".format(canonical_key(name), name)
		except KeyNameError as error:
			return str(error)
	return None


def _keymap_problem(mapping):
	if not isinstance(mapping, dict):
		return "must be an object"
	for source, target in mapping.items():
		problem = keymap_entry_problem(source, target)
		if problem:
			return problem
	return None


def check_keymap(mapping, path=None):
	"""Raise KeymapError when ``mapping`` is not an object of canonical key names that have HID usages. With ``path``, the message names the config file."""
	problem = _keymap_problem(mapping)
	if problem:
		raise KeymapError("{}: keymap: {}".format(path, problem) if path else "keymap: {}".format(problem))


def apply_to_keycode_table(table, keymap):
	"""Return ``table`` with each qcode replaced by its target in ``keymap``."""
	return {keycode: keymap.get(qcode, qcode) for keycode, qcode in table.items()}


def helper_arguments(keymap):
	"""Return the wn-keymap arguments for ``keymap``: one --map SOURCE:TARGET per entry, as hidutil usages in hex, sorted by source name."""
	arguments = []
	for source in sorted(keymap):
		arguments += ["--map", "{:#x}:{:#x}".format(HIDUTIL_KEYBOARD_PAGE | HID_USAGES[source], HIDUTIL_KEYBOARD_PAGE | HID_USAGES[keymap[source]])]
	return arguments
