"""Generate an ``autounattend.xml`` that installs Windows 11 ARM64 with no questions."""

import ctypes
import dataclasses
import os
import re
import xml.etree.ElementTree as ET
from typing import Optional, Tuple

from wn.downloads import IOT_ENTERPRISE_LTSC_ISO, PinnedIso
from wn.apps import apps_named
from wn.errors import WnError

UNATTEND_NAMESPACE = "urn:schemas-microsoft-com:unattend"
WCM_NAMESPACE = "http://schemas.microsoft.com/WMIConfig/2002/State"
COMPONENT_ATTRIBUTES = {
	"processorArchitecture": "arm64",
	"publicKeyToken": "31bf3856ad364e35",
	"language": "neutral",
	"versionScope": "nonSxS",
}
DEFAULT_LOCALE = "en-US"
DEFAULT_EDITION = "Pro"
DEFAULT_TIME_ZONE = "UTC"
EFI_PARTITION_MIB = 100
MSR_PARTITION_MIB = 16
INSTALL_DISK_ID = 0
WINDOWS_PARTITION_ID = 3
ADMINISTRATORS_GROUP = "Administrators"
AUTO_LOGON_COUNT = 1
DISABLE_EXPRESS_SETTINGS = 3
COMMAND_LINE_MAX_LENGTH = 1024
COMPUTER_NAME_MAX_LENGTH = 15
USERNAME_MAX_LENGTH = 20
USERNAME_FORBIDDEN_CHARACTERS = '"/\\[]:;|=,+*?<>@'
WINDOWS_ACCOUNT_NAMES = (
	"administrator", "administrators", "defaultaccount", "defaultuser0", "everyone", "guest", "guests", "local service",
	"network service", "none", "system", "users", "wdagutilityaccount",
)
FALLBACK_USERNAMES = ("user", "winuser")
FALLBACK_COMPUTER_NAME = "WINDOWS-VM"
COMPUTER_NAME_PATTERN = re.compile(r"^[A-Za-z0-9-]+$")
LOCALTIME_PATH = "/etc/localtime"
ZONEINFO_MARKER = "zoneinfo/"
ICU_PATH = "/usr/lib/libicucore.dylib"
WINDOWS_TIME_ZONE_MAX_LENGTH = 128

PAYLOAD_TAG = r"wn\payload.tag"
VIRTIO_FOLDER = "virtio"
TOOLS_FOLDER = "tools"
APPS_FOLDER = "apps"
EFI_FOLDER = "efi"
MIC_SPEAKER_SCRIPT = "hide-mic-speaker.ps1"
BATTERY_INSTALLER = "install-wn-acpi.ps1"
BATTERY_NOTIFY_INSTALLER = "install-wn-battery-notify.ps1"
BATTERY_NOTIFY_SOURCE = "wn-battery-notify.cs"
NUM_LOCK_OFF_INDICATORS = 2147483648
WINPE_DRIVER_FOLDER = "$WinPEDriver$"
DRIVER_SUBPATH = ("w11", "ARM64")
FIRST_LOGON_DRIVERS = ("NetKVM", "viogpudo", "vioinput", "viostor", "vioscsi", "vioserial", "Balloon", "viorng")
SETUP_DRIVERS = tuple(name for name in FIRST_LOGON_DRIVERS if name != "viogpudo")
PAYLOAD_DRIVE_LETTERS = "DEFGHIJKLMNOPQRSTUVWXYZ"
SETUP_LOG = r"C:\wn-setup.log"
SETUP_DONE_MARKER = r"C:\wn-setup-done"
SETUP_DONE_TEXT = "done"
SETUP_REBOOTING_TEXT = "rebooting"
DONE_TASK_NAME = "wn-setup-done"
DISPLAY_SETTLE_PINGS = 11
REBOOT_DELAY_SECONDS = 5
POWER_BUTTON_SHUT_DOWN = 3
DISPLAY_NEVER_OFF = 0
POWER_SETTINGS = (
	"/setacvalueindex SCHEME_CURRENT SUB_BUTTONS PBUTTONACTION {}".format(POWER_BUTTON_SHUT_DOWN),
	"/setdcvalueindex SCHEME_CURRENT SUB_BUTTONS PBUTTONACTION {}".format(POWER_BUTTON_SHUT_DOWN),
	"/setactive SCHEME_CURRENT",
	"/change monitor-timeout-ac {}".format(DISPLAY_NEVER_OFF),
	"/change monitor-timeout-dc {}".format(DISPLAY_NEVER_OFF),
)


@dataclasses.dataclass(frozen=True)
class Edition:
	"""An edition wn can install. ``pinned_iso`` is None for the multi-edition ISO from Microsoft's download page."""
	image_name: str
	product_key: str
	pinned_iso: Optional[PinnedIso] = None


EDITIONS = {
	"Home": Edition("Windows 11 Home", "YTMG3-N6DKC-DKB77-7M9GH-8HVX7"),
	"Home N": Edition("Windows 11 Home N", "4CPRK-NM3K3-X6XXQ-RXX86-WXCHW"),
	"Home Single Language": Edition("Windows 11 Home Single Language", "BT79Q-G7N6G-PGBYW-4YWX6-6F4BT"),
	"Pro": Edition("Windows 11 Pro", "VK7JG-NPHTM-C97JM-9MPGT-3V66T"),
	"Pro N": Edition("Windows 11 Pro N", "2B87N-8KFHP-DKV6R-Y2C8J-PKCKT"),
	"Pro Education": Edition("Windows 11 Pro Education", "8PTT6-RNW4C-6V7J2-C2D3X-MHBPB"),
	"Pro for Workstations": Edition("Windows 11 Pro for Workstations", "DXG7C-N36C4-C4HTG-X4T3X-2YV77"),
	"Education": Edition("Windows 11 Education", "YNMGQ-8RYV3-4PGQ3-C8XTP-7CFBY"),
	"Education N": Edition("Windows 11 Education N", "84NGF-MHBT6-FXBX8-QWJK7-DRR8H"),
	"IoT Enterprise LTSC": Edition("Windows 11 IoT Enterprise LTSC 2024", "KBN8V-HFGQ4-MGXVD-347P6-PDQGT", IOT_ENTERPRISE_LTSC_ISO),
}


DIAGNOSTIC_DATA = "diagnostic-data"
DIAGNOSTIC_DATA_OFF_EDITIONS = ("Education", "Education N", "IoT Enterprise LTSC")


@dataclasses.dataclass(frozen=True)
class PrivacySetting:
	"""A Windows privacy setting that a documented Group Policy registry value turns off. ``user`` settings live in the signed-in user's hive."""
	name: str
	label: str
	key: str
	value_name: str
	data: int
	user: bool = False

	def command(self):
		return 'reg add "{}" /v {} /t REG_DWORD /d {} /f'.format(self.key, self.value_name, self.data)


PRIVACY_SETTINGS = (
	PrivacySetting("location", "Location", r"HKLM\SOFTWARE\Policies\Microsoft\Windows\LocationAndSensors", "DisableLocation", 1),
	PrivacySetting("find-my-device", "Find my device", r"HKLM\SOFTWARE\Policies\Microsoft\FindMyDevice", "AllowFindMyDevice", 0),
	PrivacySetting(DIAGNOSTIC_DATA, "Diagnostic data", r"HKLM\SOFTWARE\Policies\Microsoft\Windows\DataCollection", "AllowTelemetry", 0),
	PrivacySetting("inking-typing", "Inking and typing", r"HKLM\SOFTWARE\Microsoft\Windows\CurrentVersion\Policies\TextInput", "AllowLinguisticDataCollection", 0),
	PrivacySetting("advertising-id", "Advertising ID", r"HKLM\SOFTWARE\Policies\Microsoft\Windows\AdvertisingInfo", "DisabledByGroupPolicy", 1),
	PrivacySetting("tailored-experiences", "Tailored experiences", r"HKCU\SOFTWARE\Policies\Microsoft\Windows\CloudContent", "DisableTailoredExperiencesWithDiagnosticData", 1, user=True),
)
PRIVACY_SETTING_NAMES = tuple(setting.name for setting in PRIVACY_SETTINGS)


def privacy_label(setting, edition):
	"""Return the label for ``setting``. Windows turns diagnostic data fully off only on some editions, and lowers it to Required on the rest."""
	if setting.name != DIAGNOSTIC_DATA:
		return setting.label
	return "{} ({})".format(setting.label, "turn off" if edition in DIAGNOSTIC_DATA_OFF_EDITIONS else "lower to Required")


def _privacy_commands(options, user):
	return [setting.command() for setting in PRIVACY_SETTINGS if setting.name in options.privacy_off and setting.user == user]


class UnattendError(WnError):
	"""Raised when the answer file options are not valid for Windows Setup."""


@dataclasses.dataclass(frozen=True)
class UnattendOptions:
	username: str
	password: str = ""
	computer_name: str = "WINDOWS"
	locale: str = DEFAULT_LOCALE
	edition: str = DEFAULT_EDITION
	time_zone: str = DEFAULT_TIME_ZONE
	first_logon_commands: Tuple[str, ...] = ()
	num_lock_off: bool = False
	privacy_off: Tuple[str, ...] = ()


def windows_time_zone(iana_name):
	"""Return the Windows time zone ID that macOS has for ``iana_name``, or None when it has none."""
	windows_id = (ctypes.c_uint16 * WINDOWS_TIME_ZONE_MAX_LENGTH)()
	status = ctypes.c_int()
	try:
		length = ctypes.CDLL(ICU_PATH).ucal_getWindowsTimeZoneID(iana_name.encode("utf-16-le"), len(iana_name), windows_id, len(windows_id), ctypes.byref(status))
	except (OSError, AttributeError):
		return None
	if status.value > 0:
		return None
	return "".join(map(chr, windows_id[:length])) or None


def mac_time_zone(localtime_path=LOCALTIME_PATH):
	"""Return the Windows time zone ID that matches the Mac's time zone, or None when it is not known."""
	try:
		target = os.readlink(localtime_path)
	except OSError:
		return None
	_, marker, iana_name = target.partition(ZONEINFO_MARKER)
	return windows_time_zone(iana_name) if marker else None


def computer_name_for(vm_name):
	name = re.sub(r"[^A-Za-z0-9-]", "", vm_name).upper()[:COMPUTER_NAME_MAX_LENGTH].strip("-")
	return name if name and not name.isdigit() else FALLBACK_COMPUTER_NAME


def check_username(username, computer_name):
	"""Raise UnattendError when Windows cannot create the user ``username`` on the computer ``computer_name``."""
	if not username or len(username) > USERNAME_MAX_LENGTH or any(character in USERNAME_FORBIDDEN_CHARACTERS for character in username) or not username.strip(". "):
		raise UnattendError("user name '{}' must be 1 to {} characters and must not contain {}".format(username, USERNAME_MAX_LENGTH, USERNAME_FORBIDDEN_CHARACTERS))
	if username.endswith("."):
		raise UnattendError("user name '{}' must not end in a dot".format(username))
	if username.lower() in WINDOWS_ACCOUNT_NAMES:
		raise UnattendError("Windows already uses the name '{}'. Pick another user name".format(username))
	if username.lower() == computer_name.lower():
		raise UnattendError("user name '{}' must differ from the Windows computer name {}, which comes from the VM name".format(username, computer_name))


def username_for(mac_username, computer_name):
	"""Return ``mac_username`` changed as little as needed to be a valid Windows user name."""
	allowed = "".join(character for character in mac_username if character not in USERNAME_FORBIDDEN_CHARACTERS)
	for username in (mac_username, allowed[:USERNAME_MAX_LENGTH].strip(". ")) + FALLBACK_USERNAMES:
		try:
			check_username(username, computer_name)
			return username
		except UnattendError:
			continue


def _on_payload_drive(command):
	"""Wrap ``command`` so it runs once with ``%d:`` set to the drive that holds the wn payload."""
	letters = " ".join(PAYLOAD_DRIVE_LETTERS)
	return "cmd /c for %d in ({}) do @if exist %d:\\{} {}".format(letters, PAYLOAD_TAG, command)


def _logged(command):
	return "{} >> {} 2>&1".format(command, SETUP_LOG)


def _app_command(app, file_name, command):
	"""Fill in ``{dir}`` and ``{file}``. Log the command unless it redirects its own output, and run it on the payload drive when it uses a file from there."""
	uses_disc = "{dir}" in command or "{file}" in command
	folder = "%d:\\{}\\{}\\{}".format(TOOLS_FOLDER, APPS_FOLDER, app.name)
	filled = command.replace("{dir}", folder).replace("{file}", file_name)
	if ">" not in filled:
		filled = _logged(filled)
	return _on_payload_drive(filled) if uses_disc else filled


def _app_commands(app_files, start_screen_reader):
	apps = apps_named(app_files)
	install = [(app, command) for app in apps for command in app.commands]
	start = [(app, command) for app in apps if app.name == start_screen_reader for command in app.start_commands]
	return [_app_command(app, app_files[app.name], command) for app, command in install + start]


def setup_commands(guest_tools_name, app_files, start_screen_reader=None, battery=True, num_lock_off=False):
	"""Return the first-logon commands that finish the VM.

	``app_files`` maps each chosen app's name to its file name on the setup disc.
	"""
	driver_folder = "\\".join(DRIVER_SUBPATH)
	commands = [
		_on_payload_drive(_logged("pnputil /add-driver %d:\\{}\\{}\\{}\\*.inf /install".format(VIRTIO_FOLDER, driver, driver_folder)))
		for driver in FIRST_LOGON_DRIVERS
	]
	commands.append("cmd /c ping -n {} 127.0.0.1 >nul & DisplaySwitch.exe /internal".format(DISPLAY_SETTLE_PINGS))
	commands.append(_on_payload_drive(_logged("%d:\\{}\\{} /S".format(TOOLS_FOLDER, guest_tools_name))))
	commands += _app_commands(app_files, start_screen_reader)
	if num_lock_off:
		commands.append(_logged("cmd /c reg add \"HKCU\\Control Panel\\Keyboard\" /v InitialKeyboardIndicators /t REG_SZ /d {} /f".format(NUM_LOCK_OFF_INDICATORS)))
	commands += [_logged("cmd /c powercfg {}".format(setting)) for setting in POWER_SETTINGS]
	commands.append(_on_payload_drive(_logged("powershell -ExecutionPolicy Bypass -File %d:\\{}\\{}".format(TOOLS_FOLDER, MIC_SPEAKER_SCRIPT))))
	if battery:
		for installer in (BATTERY_INSTALLER, BATTERY_NOTIFY_INSTALLER):
			commands.append(_on_payload_drive(_logged("powershell -ExecutionPolicy Bypass -File %d:\\{}\\{}".format(EFI_FOLDER, installer))))
	done_task = "schtasks /create /f /tn {name} /sc onstart /ru SYSTEM /tr \"cmd /c echo {done}>{marker} & schtasks /delete /tn {name} /f\"".format(
		name=DONE_TASK_NAME, done=SETUP_DONE_TEXT, marker=SETUP_DONE_MARKER)
	commands.append("cmd /c echo {}>{} & {} & shutdown /r /t {}".format(SETUP_REBOOTING_TEXT, SETUP_DONE_MARKER, done_task, REBOOT_DELAY_SECONDS))
	return commands


def _validate(options):
	if options.edition not in EDITIONS:
		raise UnattendError("unknown edition '{}'. Known editions: {}".format(options.edition, ", ".join(EDITIONS)))
	name = options.computer_name
	if not name or len(name) > COMPUTER_NAME_MAX_LENGTH or not COMPUTER_NAME_PATTERN.match(name) or name.isdigit():
		raise UnattendError("computer name '{}' must be 1 to {} letters, digits, or hyphens, and not only digits".format(name, COMPUTER_NAME_MAX_LENGTH))
	check_username(options.username, name)
	for command in options.first_logon_commands:
		if len(command) > COMMAND_LINE_MAX_LENGTH:
			raise UnattendError("first logon command is longer than {} characters: {}".format(COMMAND_LINE_MAX_LENGTH, command[:80]))
	for name in options.privacy_off:
		if name not in PRIVACY_SETTING_NAMES:
			raise UnattendError("unknown privacy setting '{}'. Known settings: {}".format(name, ", ".join(PRIVACY_SETTING_NAMES)))


def _tag(name):
	return "{%s}%s" % (UNATTEND_NAMESPACE, name)


def _add(parent, name, value=None, list_item=False):
	element = ET.SubElement(parent, _tag(name))
	if list_item:
		element.set("{%s}action" % WCM_NAMESPACE, "add")
	if value is not None:
		element.text = str(value).lower() if isinstance(value, bool) else str(value)
	return element


def _add_values(parent, values):
	for name, value in values:
		_add(parent, name, value)


def _component(settings, name):
	element = _add(settings, "component")
	element.set("name", name)
	for attribute, value in COMPONENT_ATTRIBUTES.items():
		element.set(attribute, value)
	return element


def _locales(parent, locale):
	_add_values(parent, [(name, locale) for name in ("InputLocale", "SystemLocale", "UILanguage", "UserLocale")])


def _password(parent, password):
	element = _add(parent, "Password")
	_add_values(element, [("Value", password), ("PlainText", True)])


def _disk_configuration(setup):
	disk = _add(_add(setup, "DiskConfiguration"), "Disk", list_item=True)
	_add_values(disk, [("DiskID", INSTALL_DISK_ID), ("WillWipeDisk", True)])
	created = _add(disk, "CreatePartitions")
	for order, partition_type, size in ((1, "EFI", EFI_PARTITION_MIB), (2, "MSR", MSR_PARTITION_MIB), (3, "Primary", None)):
		partition = _add(created, "CreatePartition", list_item=True)
		_add_values(partition, [("Order", order), ("Type", partition_type)])
		if size is None:
			_add(partition, "Extend", True)
		else:
			_add(partition, "Size", size)
	modified = _add(disk, "ModifyPartitions")
	for order, extra in ((1, [("Format", "FAT32"), ("Label", "System")]), (2, []), (3, [("Format", "NTFS"), ("Label", "Windows"), ("Letter", "C")])):
		partition = _add(modified, "ModifyPartition", list_item=True)
		_add_values(partition, [("Order", order), ("PartitionID", order)] + extra)


def _windows_pe(root, options):
	settings = _add(root, "settings")
	settings.set("pass", "windowsPE")
	international = _component(settings, "Microsoft-Windows-International-Core-WinPE")
	_add(_add(international, "SetupUILanguage"), "UILanguage", options.locale)
	_locales(international, options.locale)
	setup = _component(settings, "Microsoft-Windows-Setup")
	_disk_configuration(setup)
	image = _add(_add(setup, "ImageInstall"), "OSImage")
	install_from = _add(image, "InstallFrom")
	metadata = _add(install_from, "MetaData", list_item=True)
	edition = EDITIONS[options.edition]
	_add_values(metadata, [("Key", "/IMAGE/NAME"), ("Value", edition.image_name)])
	_add_values(_add(image, "InstallTo"), [("DiskID", INSTALL_DISK_ID), ("PartitionID", WINDOWS_PARTITION_ID)])
	user_data = _add(setup, "UserData")
	_add(user_data, "AcceptEula", True)
	product_key = _add(user_data, "ProductKey")
	_add_values(product_key, [("Key", edition.product_key), ("WillShowUI", "OnError")])


def _specialize(root, options):
	settings = _add(root, "settings")
	settings.set("pass", "specialize")
	shell = _component(settings, "Microsoft-Windows-Shell-Setup")
	_add_values(shell, [("ComputerName", options.computer_name), ("TimeZone", options.time_zone)])
	deployment = _component(settings, "Microsoft-Windows-Deployment")
	commands = _add(deployment, "RunSynchronous")
	paths = [
		r"reg add HKLM\SOFTWARE\Microsoft\Windows\CurrentVersion\OOBE /v BypassNRO /t REG_DWORD /d 1 /f",
		r"reg add HKLM\SOFTWARE\Policies\Microsoft\Windows\OOBE /v DisablePrivacyExperience /t REG_DWORD /d 1 /f",
		r"reg add HKLM\SYSTEM\CurrentControlSet\Control\BitLocker /v PreventDeviceEncryption /t REG_DWORD /d 1 /f",
		r'reg add "HKLM\SYSTEM\CurrentControlSet\Control\Session Manager\Power" /v HiberbootEnabled /t REG_DWORD /d 0 /f',
	]
	if options.num_lock_off:
		paths.append(r'reg add "HKU\.DEFAULT\Control Panel\Keyboard" /v InitialKeyboardIndicators /t REG_SZ /d {} /f'.format(NUM_LOCK_OFF_INDICATORS))
	paths.extend(_privacy_commands(options, user=False))
	for order, path in enumerate(paths, start=1):
		_add_values(_add(commands, "RunSynchronousCommand", list_item=True), [("Order", order), ("Path", path)])


def _oobe_system(root, options):
	settings = _add(root, "settings")
	settings.set("pass", "oobeSystem")
	_locales(_component(settings, "Microsoft-Windows-International-Core"), options.locale)
	shell = _component(settings, "Microsoft-Windows-Shell-Setup")
	_add_values(_add(shell, "OOBE"), [
		("HideEULAPage", True),
		("HideOEMRegistrationScreen", True),
		("HideOnlineAccountScreens", True),
		("HideWirelessSetupInOOBE", True),
		("ProtectYourPC", DISABLE_EXPRESS_SETTINGS),
	])
	account = _add(_add(_add(shell, "UserAccounts"), "LocalAccounts"), "LocalAccount", list_item=True)
	_password(account, options.password)
	_add_values(account, [("DisplayName", options.username), ("Group", ADMINISTRATORS_GROUP), ("Name", options.username)])
	logon = _add(shell, "AutoLogon")
	_password(logon, options.password)
	_add_values(logon, [("Enabled", True), ("LogonCount", AUTO_LOGON_COUNT), ("Username", options.username)])
	commands = _add(shell, "FirstLogonCommands")
	for order, command_line in enumerate(_privacy_commands(options, user=True) + list(options.first_logon_commands), start=1):
		command = _add(commands, "SynchronousCommand", list_item=True)
		_add_values(command, [("Order", order), ("CommandLine", command_line), ("RequiresUserInput", False)])


def build_unattend(options):
	"""Return the answer file as UTF-8 XML bytes."""
	_validate(options)
	ET.register_namespace("", UNATTEND_NAMESPACE)
	ET.register_namespace("wcm", WCM_NAMESPACE)
	root = ET.Element(_tag("unattend"))
	_windows_pe(root, options)
	_specialize(root, options)
	_oobe_system(root, options)
	ET.indent(root, space="\t")
	return ET.tostring(root, encoding="utf-8", xml_declaration=True)
