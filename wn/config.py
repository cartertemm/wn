"""Load the wn config file from ``~/.config/wn/config.json``."""

import dataclasses
import json
import os
import shlex
import tempfile
import unicodedata
from typing import Dict, Optional, Tuple

from wn.backends.utm import DEFAULT_UTMCTL_PATH
from wn.errors import WnError
from wn.invocation import wn_command
from wn.keymap import KeymapError, check_keymap, keymap_entry_problem
from wn.shares import CONFIG_DIRECTORY, Share, split_shares
from wn.text_input import DEFAULT_KEY_DELAY_MS
from wn.utm_config import QMP_SESSION_SUFFIX

CONFIG_RELATIVE_PATH = os.path.join(CONFIG_DIRECTORY, "config.json")
NO_VMS_MESSAGE = "wn knows no VMs. Create one with {wn} setup, or add a VM from UTM with {wn} default NAME"


class ConfigError(WnError):
	"""Raised when the config file cannot be read or has bad values."""


class VMResolutionError(WnError):
	"""Raised when no single VM can be picked for a command."""


@dataclasses.dataclass(frozen=True)
class VMSettings:
	camera: bool = False
	battery_sync: bool = True
	clipboard: bool = False
	screen_size: Optional[str] = None
	battery_file: Optional[str] = None
	qmp_socket: Optional[str] = None


@dataclasses.dataclass(frozen=True)
class Config:
	backend: str = "utm"
	utmctl_path: str = DEFAULT_UTMCTL_PATH
	key_delay_ms: int = DEFAULT_KEY_DELAY_MS
	keygrab_binary: Optional[str] = None
	keygrab_keycodes: Optional[str] = None
	keygrab_send_repeats: bool = True
	shares: Tuple[Share, ...] = ()
	default_vm: Optional[str] = None
	vms: Dict[str, VMSettings] = dataclasses.field(default_factory=dict)
	keymap: Dict[str, str] = dataclasses.field(default_factory=dict)

	def vm(self, name):
		"""Return the settings of VM ``name``, or the defaults when the config does not list it."""
		return self.vms.get(name, VMSettings())


FIELD_TYPES = {
	"backend": (str,),
	"utmctl_path": (str,),
	"key_delay_ms": (int,),
	"keygrab_binary": (str, type(None)),
	"keygrab_keycodes": (str, type(None)),
	"keygrab_send_repeats": (bool,),
	"shares": (list,),
	"default_vm": (str, type(None)),
	"vms": (dict,),
	"keymap": (dict,),
}
VM_FIELD_TYPES = {
	"camera": (bool,),
	"battery_sync": (bool,),
	"clipboard": (bool,),
	"screen_size": (str, type(None)),
	"battery_file": (str, type(None)),
	"qmp_socket": (str, type(None)),
}
OBSOLETE_FIELDS = ("qmp_port", "qmp_session_port")
PATH_FIELDS = ("utmctl_path", "keygrab_binary", "keygrab_keycodes")
VM_PATH_FIELDS = ("battery_file", "qmp_socket")
VM_NAME_FORBIDDEN = "/"
REMOVE_SETTING = object()


def config_path():
	return os.path.expanduser(CONFIG_RELATIVE_PATH)


def _read_json(path):
	try:
		with open(path) as config_file:
			return json.load(config_file)
	except json.JSONDecodeError as error:
		raise ConfigError("{} is not valid JSON: {}".format(path, error)) from None
	except UnicodeDecodeError as error:
		raise ConfigError("{} is not valid UTF-8: {}".format(path, error)) from None
	except OSError as error:
		raise ConfigError("cannot read {}: {}".format(path, error)) from None


def _has_type(value, allowed_types):
	return isinstance(value, allowed_types) and (not isinstance(value, bool) or bool in allowed_types)


def check_vm_name(name, path=None):
	"""Raise ConfigError when ``name`` cannot be a key in vms. With ``path``, the message names the config file."""
	if not name or VM_NAME_FORBIDDEN in name:
		message = "the VM name '{}' must not be empty or contain '/'".format(name)
	elif name.endswith(QMP_SESSION_SUFFIX):
		message = "the VM name '{}' must not end in '{}'".format(name, QMP_SESSION_SUFFIX)
	elif name.startswith("-") or any(character == "," or unicodedata.category(character) == "Cc" for character in name):
		message = "the VM name {!r} must not start with '-' or contain a comma or a control character".format(name)
	else:
		return
	raise ConfigError("{}: vms: {}".format(path, message) if path else message)


def check_vm_name_case(name, names, path=None):
	"""Raise ConfigError when ``names`` has another VM whose name differs from ``name`` only in letter case. macOS file names ignore case, so the two VMs would share files."""
	for other in names:
		if other != name and other.casefold() == name.casefold():
			message = "the VM name '{}' differs from the VM '{}' only in letter case. VM names must differ in more than letter case".format(name, other)
			raise ConfigError("{}: vms: {}".format(path, message) if path else message)


def _vm_problem(path, name, entry):
	if not isinstance(entry, dict):
		return "{}: vms.{} must be an object".format(path, name)
	for key, value in entry.items():
		if key not in VM_FIELD_TYPES:
			return "{}: vms.{}: unknown setting '{}'. Known settings: {}".format(path, name, key, ", ".join(VM_FIELD_TYPES))
		if not _has_type(value, VM_FIELD_TYPES[key]):
			return "{}: vms.{}: setting '{}' has the wrong type".format(path, name, key)
	return None


def _validate(path, values):
	if not isinstance(values, dict):
		raise ConfigError("{} must contain a JSON object".format(path))
	for key, value in values.items():
		if key not in FIELD_TYPES:
			raise ConfigError("{}: unknown setting '{}'. Known settings: {}".format(path, key, ", ".join(FIELD_TYPES)))
		if not _has_type(value, FIELD_TYPES[key]):
			raise ConfigError("{}: setting '{}' has the wrong type".format(path, key))
	for name, entry in values.get("vms", {}).items():
		check_vm_name(name, path)
		check_vm_name_case(name, values["vms"], path)
		problem = _vm_problem(path, name, entry)
		if problem:
			raise ConfigError(problem)
	default = values.get("default_vm")
	if default is not None and default not in values.get("vms", {}):
		raise ConfigError("{}: default_vm '{}' is not in vms".format(path, default))
	try:
		check_keymap(values.get("keymap", {}), path)
	except KeymapError as error:
		raise ConfigError(str(error)) from None
	if "shares" in values:
		problems = split_shares(path, values["shares"])[1]
		if problems:
			raise ConfigError(problems[0])


def _read_values(path):
	values = _read_json(path)
	if isinstance(values, dict):
		values = {key: value for key, value in values.items() if key not in OBSOLETE_FIELDS}
	return values


def _vm_settings(entry):
	values = dict(entry)
	for field in VM_PATH_FIELDS:
		if values.get(field):
			values[field] = os.path.expanduser(values[field])
	return VMSettings(**values)


def _build(path, values):
	_validate(path, values)
	for field in PATH_FIELDS:
		if values.get(field):
			values[field] = os.path.expanduser(values[field])
	if "shares" in values:
		values["shares"] = tuple(Share(**item) for item in values["shares"])
	vms = {name: _vm_settings(entry) for name, entry in values.pop("vms", {}).items()}
	return Config(vms=vms, **values)


def load_config(path=None):
	"""Return the config, using defaults for anything the file does not set."""
	path = path or config_path()
	if not os.path.exists(path):
		return Config()
	return _build(path, _read_values(path))


def load_config_skipping_bad_entries(path=None):
	"""Return the config without its invalid VMs, shares, and key map entries, and a message for each one left out. When default_vm names a VM left out, default_vm is left out too. Every other setting is checked as load_config checks it."""
	path = path or config_path()
	if not os.path.exists(path):
		return Config(), []
	values = _read_values(path)
	problems = []
	if isinstance(values, dict) and "shares" in values:
		if isinstance(values["shares"], list):
			values["shares"], problems = split_shares(path, values["shares"])
		else:
			del values["shares"]
			problems = ["{}: setting 'shares' has the wrong type".format(path)]
	if isinstance(values, dict) and isinstance(values.get("vms"), dict):
		for name, entry in list(values["vms"].items()):
			try:
				check_vm_name(name, path)
				problem = _vm_problem(path, name, entry)
			except ConfigError as error:
				problem = str(error)
			if problem:
				problems.append(problem)
				del values["vms"][name]
				if values.get("default_vm") == name:
					del values["default_vm"]
	if isinstance(values, dict) and "keymap" in values:
		problems += _skip_bad_keymap_entries(path, values)
	return _build(path, values), problems


def _skip_bad_keymap_entries(path, values):
	keymap = values["keymap"]
	if not isinstance(keymap, dict):
		del values["keymap"]
		return ["{}: setting 'keymap' has the wrong type".format(path)]
	problems = []
	for source, target in list(keymap.items()):
		problem = keymap_entry_problem(source, target)
		if problem:
			problems.append("{}: keymap: {}".format(path, problem))
			del keymap[source]
	return problems


def update_config_file(values, path=None):
	"""Write ``values`` into the config file and keep every other setting. Create the file when it is missing. A value of REMOVE_SETTING removes that setting."""
	path = path or config_path()
	current = _current_values(path)
	for key, value in values.items():
		if value is REMOVE_SETTING:
			current.pop(key, None)
		else:
			current[key] = value
	directory = os.path.dirname(path)
	os.makedirs(directory, exist_ok=True)
	with tempfile.NamedTemporaryFile("w", dir=directory, prefix=".config-", suffix=".json", delete=False) as config_file:
		try:
			json.dump(current, config_file, indent="\t")
			config_file.write("\n")
		except BaseException:
			config_file.close()
			os.unlink(config_file.name)
			raise
	os.replace(config_file.name, path)


def _current_values(path):
	current = _read_json(path) if os.path.exists(path) else {}
	if not isinstance(current, dict):
		raise ConfigError("{} must contain a JSON object".format(path))
	return current


def update_vm_settings(name, values, path=None):
	"""Write ``values`` into the entry of VM ``name`` in vms, and create the entry when it is missing. The first VM in vms becomes the default VM."""
	path = path or config_path()
	check_vm_name(name, path)
	vms = dict(_current_values(path).get("vms") or {})
	check_vm_name_case(name, vms, path)
	update = {}
	if not vms:
		update["default_vm"] = name
	vms[name] = dict(vms.get(name, {}), **values)
	update["vms"] = vms
	update_config_file(update, path)


def remove_vm_setting(name, key, path=None):
	"""Remove setting ``key`` from the entry of VM ``name`` in vms. Do nothing when the entry or the setting is missing."""
	path = path or config_path()
	vms = dict(_current_values(path).get("vms") or {})
	entry = vms.get(name)
	if not isinstance(entry, dict) or key not in entry:
		return
	vms[name] = {setting: value for setting, value in entry.items() if setting != key}
	update_config_file({"vms": vms}, path)


def set_default_vm(name, path=None):
	update_config_file({"default_vm": name}, path)


def remove_vm_settings(name, path=None):
	"""Remove VM ``name`` and its shares from the config. When it was the default VM, the last VM left becomes the default, or the default is cleared when more than one is left."""
	path = path or config_path()
	current = _current_values(path)
	vms = dict(current.get("vms") or {})
	vms.pop(name, None)
	shares = [item for item in current.get("shares", []) if not (isinstance(item, dict) and item.get("vm") == name)]
	update = {"vms": vms, "shares": shares or REMOVE_SETTING}
	if current.get("default_vm") == name:
		update["default_vm"] = next(iter(vms)) if len(vms) == 1 else REMOVE_SETTING
	update_config_file(update, path)


def rename_vm_settings(old, new, path=None):
	"""Rename VM ``old`` to ``new`` in vms, in its shares, and in default_vm. The entry keeps its settings and its place in vms."""
	path = path or config_path()
	current = _current_values(path)
	update = {"vms": {new if name == old else name: entry for name, entry in (current.get("vms") or {}).items()}}
	if "shares" in current:
		update["shares"] = [dict(item, vm=new) if isinstance(item, dict) and item.get("vm") == old else item for item in current["shares"]]
	if current.get("default_vm") == old:
		update["default_vm"] = new
	update_config_file(update, path)


def agent_has_work(config):
	"""Return True when a VM in the config has battery_sync, camera, or clipboard on, or has shares, or the key map is not empty, so the agent has something to serve."""
	if config.keymap:
		return True
	if any(settings.battery_sync or settings.camera or settings.clipboard for settings in config.vms.values()):
		return True
	return any(share.vm in config.vms for share in config.shares)


def vm_names(config):
	return ", ".join(config.vms)


def _bare_vm(config):
	"""Return the VM that a command with no VM name acts on: default_vm, then the only VM in vms, else None."""
	if config.default_vm is not None:
		return config.default_vm
	if len(config.vms) == 1:
		return next(iter(config.vms))
	return None


def vm_hint(config, name, option=False):
	"""Return the text a printed wn command needs to act on VM ``name``: nothing when a command with no VM name acts on it, else a space and the quoted name, with --vm before it when ``option`` is true."""
	if name == _bare_vm(config):
		return ""
	return " {}{}".format("--vm " if option else "", shlex.quote(name))


def resolve_vm_name(config, vm_option, vm_argument, command, registered_only=True):
	"""Return the VM a command acts on: --vm, then the bare name, then default_vm, then the only VM in vms. With ``registered_only``, a given name must be in vms."""
	if vm_option is not None and vm_argument is not None and vm_option != vm_argument:
		raise VMResolutionError("--vm {} and the VM name {} do not match. Give only one of them".format(vm_option, vm_argument))
	name = vm_option if vm_option is not None else vm_argument
	if name is not None:
		check_vm_name(name)
		if registered_only and name not in config.vms:
			if not config.vms:
				raise VMResolutionError(NO_VMS_MESSAGE.format(wn=wn_command()))
			raise VMResolutionError("unknown VM '{}'. VMs: {}".format(name, vm_names(config)))
		return name
	bare = _bare_vm(config)
	if bare is not None:
		return bare
	if not config.vms:
		raise VMResolutionError(NO_VMS_MESSAGE.format(wn=wn_command()))
	raise VMResolutionError("more than one VM and no default. Name one, such as {wn} {} --vm {}, or set a default with {wn} default NAME. VMs: {}".format(command, shlex.quote(next(iter(config.vms))), vm_names(config), wn=wn_command()))
