import os
import tempfile
import unittest
import xml.etree.ElementTree as ET

from wn.apps import APP_NAMES, App, apps_named
from wn.downloads import IOT_ENTERPRISE_LTSC_ISO, Url
from wn.unattend import (
	EDITIONS,
	PAYLOAD_TAG,
	PRIVACY_SETTINGS,
	PRIVACY_SETTING_NAMES,
	SETUP_DRIVERS,
	UnattendError,
	UnattendOptions,
	_app_command,
	build_unattend,
	computer_name_for,
	mac_time_zone,
	privacy_label,
	setup_commands,
	username_for,
	windows_time_zone,
)

UNATTEND = "urn:schemas-microsoft-com:unattend"
WCM = "http://schemas.microsoft.com/WMIConfig/2002/State"
NS = {"u": UNATTEND}
PUBLIC_KEY_TOKEN = "31bf3856ad364e35"

COMPONENT_PASSES = {
	"Microsoft-Windows-International-Core-WinPE": {"windowsPE"},
	"Microsoft-Windows-Setup": {"windowsPE"},
	"Microsoft-Windows-Shell-Setup": {"specialize", "oobeSystem", "auditSystem", "auditUser", "offlineServicing", "generalize"},
	"Microsoft-Windows-International-Core": {"specialize", "oobeSystem"},
	"Microsoft-Windows-Deployment": {"specialize", "auditSystem", "auditUser", "oobeSystem", "generalize"},
}
SETTING_PASSES = {
	("Microsoft-Windows-Setup", "DiskConfiguration"): {"windowsPE"},
	("Microsoft-Windows-Setup", "ImageInstall"): {"windowsPE"},
	("Microsoft-Windows-Setup", "UserData"): {"windowsPE"},
	("Microsoft-Windows-Shell-Setup", "ComputerName"): {"specialize", "offlineServicing"},
	("Microsoft-Windows-Shell-Setup", "TimeZone"): {"specialize", "oobeSystem", "auditSystem"},
	("Microsoft-Windows-Shell-Setup", "OOBE"): {"oobeSystem"},
	("Microsoft-Windows-Shell-Setup", "UserAccounts"): {"oobeSystem", "auditSystem"},
	("Microsoft-Windows-Shell-Setup", "AutoLogon"): {"specialize", "oobeSystem", "auditSystem"},
	("Microsoft-Windows-Shell-Setup", "FirstLogonCommands"): {"oobeSystem"},
	("Microsoft-Windows-Deployment", "RunSynchronous"): {"specialize", "auditSystem", "auditUser", "generalize"},
}


def options(**overrides):
	values = {"username": "carter", "password": "", "computer_name": "WINDOWS", "time_zone": "UTC", "first_logon_commands": ("cmd /c one", "cmd /c two")}
	values.update(overrides)
	return UnattendOptions(**values)


def parse(unattend_options=None):
	return ET.fromstring(build_unattend(unattend_options or options()))


def component(root, pass_name, name):
	for settings in root.findall("u:settings", NS):
		if settings.get("pass") != pass_name:
			continue
		for element in settings.findall("u:component", NS):
			if element.get("name") == name:
				return element
	raise AssertionError("no {} in {}".format(name, pass_name))


def text(element, path):
	found = element.find(path, NS)
	if found is None:
		raise AssertionError("missing " + path)
	return found.text or ""


class StructureTests(unittest.TestCase):
	def test_root_and_passes(self):
		root = parse()
		self.assertEqual(root.tag, "{%s}unattend" % UNATTEND)
		self.assertEqual([settings.get("pass") for settings in root.findall("u:settings", NS)], ["windowsPE", "specialize", "oobeSystem"])

	def test_every_component_is_arm64_and_allowed_in_its_pass(self):
		root = parse()
		for settings in root.findall("u:settings", NS):
			for element in settings.findall("u:component", NS):
				name = element.get("name")
				self.assertIn(name, COMPONENT_PASSES)
				self.assertIn(settings.get("pass"), COMPONENT_PASSES[name])
				self.assertEqual(element.get("processorArchitecture"), "arm64")
				self.assertEqual(element.get("publicKeyToken"), PUBLIC_KEY_TOKEN)
				self.assertEqual(element.get("language"), "neutral")
				self.assertEqual(element.get("versionScope"), "nonSxS")
				for setting in element:
					key = (name, setting.tag.split("}")[1])
					if key in SETTING_PASSES:
						self.assertIn(settings.get("pass"), SETTING_PASSES[key], key)

	def test_list_items_use_wcm_add(self):
		root = parse()
		for tag in ("Disk", "CreatePartition", "ModifyPartition", "MetaData", "LocalAccount", "SynchronousCommand", "RunSynchronousCommand"):
			for element in root.iter("{%s}%s" % (UNATTEND, tag)):
				self.assertEqual(element.get("{%s}action" % WCM), "add", tag)


class WindowsPETests(unittest.TestCase):
	def setUp(self):
		self.root = parse(options(locale="de-DE"))
		self.setup = component(self.root, "windowsPE", "Microsoft-Windows-Setup")

	def test_language(self):
		international = component(self.root, "windowsPE", "Microsoft-Windows-International-Core-WinPE")
		self.assertEqual(text(international, "u:SetupUILanguage/u:UILanguage"), "de-DE")
		for setting in ("InputLocale", "SystemLocale", "UILanguage", "UserLocale"):
			self.assertEqual(text(international, "u:" + setting), "de-DE")

	def test_partitions(self):
		disk = self.setup.find("u:DiskConfiguration/u:Disk", NS)
		self.assertEqual(text(disk, "u:DiskID"), "0")
		self.assertEqual(text(disk, "u:WillWipeDisk"), "true")
		created = [(text(p, "u:Order"), text(p, "u:Type"), p.findtext("u:Size", None, NS), p.findtext("u:Extend", None, NS)) for p in disk.findall("u:CreatePartitions/u:CreatePartition", NS)]
		self.assertEqual(created, [("1", "EFI", "100", None), ("2", "MSR", "16", None), ("3", "Primary", None, "true")])
		formats = {text(p, "u:PartitionID"): p.findtext("u:Format", None, NS) for p in disk.findall("u:ModifyPartitions/u:ModifyPartition", NS)}
		self.assertEqual(formats, {"1": "FAT32", "2": None, "3": "NTFS"})

	def test_install_target_and_edition(self):
		image = self.setup.find("u:ImageInstall/u:OSImage", NS)
		self.assertEqual(text(image, "u:InstallTo/u:DiskID"), "0")
		self.assertEqual(text(image, "u:InstallTo/u:PartitionID"), "3")
		self.assertEqual(text(image, "u:InstallFrom/u:MetaData/u:Key"), "/IMAGE/NAME")
		self.assertEqual(text(image, "u:InstallFrom/u:MetaData/u:Value"), "Windows 11 Pro")

	def test_edition_by_name(self):
		setup = component(parse(options(edition="Home")), "windowsPE", "Microsoft-Windows-Setup")
		self.assertEqual(text(setup, "u:ImageInstall/u:OSImage/u:InstallFrom/u:MetaData/u:Value"), "Windows 11 Home")

	def test_eula_and_generic_key(self):
		self.assertEqual(text(self.setup, "u:UserData/u:AcceptEula"), "true")
		self.assertEqual(text(self.setup, "u:UserData/u:ProductKey/u:Key"), "VK7JG-NPHTM-C97JM-9MPGT-3V66T")
		self.assertEqual(text(self.setup, "u:UserData/u:ProductKey/u:WillShowUI"), "OnError")

	def test_consumer_editions_keep_their_image_names_and_generic_keys(self):
		keys = {
			"Home": "YTMG3-N6DKC-DKB77-7M9GH-8HVX7",
			"Home N": "4CPRK-NM3K3-X6XXQ-RXX86-WXCHW",
			"Home Single Language": "BT79Q-G7N6G-PGBYW-4YWX6-6F4BT",
			"Pro": "VK7JG-NPHTM-C97JM-9MPGT-3V66T",
			"Pro N": "2B87N-8KFHP-DKV6R-Y2C8J-PKCKT",
			"Pro Education": "8PTT6-RNW4C-6V7J2-C2D3X-MHBPB",
			"Pro for Workstations": "DXG7C-N36C4-C4HTG-X4T3X-2YV77",
			"Education": "YNMGQ-8RYV3-4PGQ3-C8XTP-7CFBY",
			"Education N": "84NGF-MHBT6-FXBX8-QWJK7-DRR8H",
		}
		for edition, key in keys.items():
			with self.subTest(edition=edition):
				setup = component(parse(options(edition=edition)), "windowsPE", "Microsoft-Windows-Setup")
				self.assertEqual(text(setup, "u:ImageInstall/u:OSImage/u:InstallFrom/u:MetaData/u:Value"), "Windows 11 " + edition)
				self.assertEqual(text(setup, "u:UserData/u:ProductKey/u:Key"), key)
				self.assertIsNone(EDITIONS[edition].pinned_iso)

	def test_iot_enterprise_ltsc_has_its_image_name_and_product_key(self):
		setup = component(parse(options(edition="IoT Enterprise LTSC")), "windowsPE", "Microsoft-Windows-Setup")
		self.assertEqual(text(setup, "u:ImageInstall/u:OSImage/u:InstallFrom/u:MetaData/u:Value"), "Windows 11 IoT Enterprise LTSC 2024")
		self.assertEqual(text(setup, "u:UserData/u:ProductKey/u:Key"), "KBN8V-HFGQ4-MGXVD-347P6-PDQGT")
		self.assertEqual(text(setup, "u:UserData/u:ProductKey/u:WillShowUI"), "OnError")
		self.assertEqual(EDITIONS["IoT Enterprise LTSC"].pinned_iso, IOT_ENTERPRISE_LTSC_ISO)

	def test_unknown_edition(self):
		with self.assertRaises(UnattendError) as context:
			build_unattend(options(edition="Ultimate"))
		self.assertIn("Pro", str(context.exception))


class SpecializeTests(unittest.TestCase):
	def test_computer_name_and_time_zone(self):
		shell = component(parse(options(computer_name="MYPC", time_zone="US Mountain Standard Time")), "specialize", "Microsoft-Windows-Shell-Setup")
		self.assertEqual(text(shell, "u:ComputerName"), "MYPC")
		self.assertEqual(text(shell, "u:TimeZone"), "US Mountain Standard Time")

	def test_network_and_privacy_bypass(self):
		deployment = component(parse(), "specialize", "Microsoft-Windows-Deployment")
		paths = [text(command, "u:Path") for command in deployment.findall("u:RunSynchronous/u:RunSynchronousCommand", NS)]
		self.assertTrue(any("BypassNRO" in path for path in paths))
		self.assertTrue(any("DisablePrivacyExperience" in path for path in paths))

	def test_device_encryption_prevented(self):
		deployment = component(parse(), "specialize", "Microsoft-Windows-Deployment")
		paths = [text(command, "u:Path") for command in deployment.findall("u:RunSynchronous/u:RunSynchronousCommand", NS)]
		self.assertIn(r"reg add HKLM\SYSTEM\CurrentControlSet\Control\BitLocker /v PreventDeviceEncryption /t REG_DWORD /d 1 /f", paths)


	def test_fast_startup_off(self):
		deployment = component(parse(), "specialize", "Microsoft-Windows-Deployment")
		paths = [text(command, "u:Path") for command in deployment.findall("u:RunSynchronous/u:RunSynchronousCommand", NS)]
		self.assertIn(r'reg add "HKLM\SYSTEM\CurrentControlSet\Control\Session Manager\Power" /v HiberbootEnabled /t REG_DWORD /d 0 /f', paths)

	def test_num_lock_stays_on_by_default(self):
		deployment = component(parse(), "specialize", "Microsoft-Windows-Deployment")
		paths = [text(command, "u:Path") for command in deployment.findall("u:RunSynchronous/u:RunSynchronousCommand", NS)]
		self.assertFalse(any("InitialKeyboardIndicators" in path for path in paths))

	def test_num_lock_off_for_the_default_user(self):
		deployment = component(parse(options(num_lock_off=True)), "specialize", "Microsoft-Windows-Deployment")
		paths = [text(command, "u:Path") for command in deployment.findall("u:RunSynchronous/u:RunSynchronousCommand", NS)]
		self.assertIn(r'reg add "HKU\.DEFAULT\Control Panel\Keyboard" /v InitialKeyboardIndicators /t REG_SZ /d 2147483648 /f', paths)
		orders = [text(command, "u:Order") for command in deployment.findall("u:RunSynchronous/u:RunSynchronousCommand", NS)]
		self.assertEqual(orders, [str(order) for order in range(1, len(paths) + 1)])


class OOBETests(unittest.TestCase):
	def setUp(self):
		self.shell = component(parse(options(password="s3cret")), "oobeSystem", "Microsoft-Windows-Shell-Setup")

	def test_oobe_pages_hidden(self):
		oobe = self.shell.find("u:OOBE", NS)
		for setting in ("HideEULAPage", "HideOEMRegistrationScreen", "HideOnlineAccountScreens", "HideWirelessSetupInOOBE"):
			self.assertEqual(text(oobe, "u:" + setting), "true")
		self.assertEqual(text(oobe, "u:ProtectYourPC"), "3")

	def test_local_admin_account(self):
		account = self.shell.find("u:UserAccounts/u:LocalAccounts/u:LocalAccount", NS)
		self.assertEqual(text(account, "u:Name"), "carter")
		self.assertEqual(text(account, "u:Group"), "Administrators")
		self.assertEqual(text(account, "u:Password/u:Value"), "s3cret")
		self.assertEqual(text(account, "u:Password/u:PlainText"), "true")

	def test_empty_password(self):
		shell = component(parse(options(password="")), "oobeSystem", "Microsoft-Windows-Shell-Setup")
		self.assertEqual(text(shell, "u:UserAccounts/u:LocalAccounts/u:LocalAccount/u:Password/u:Value"), "")

	def test_autologon_once(self):
		logon = self.shell.find("u:AutoLogon", NS)
		self.assertEqual(text(logon, "u:Enabled"), "true")
		self.assertEqual(text(logon, "u:LogonCount"), "1")
		self.assertEqual(text(logon, "u:Username"), "carter")
		self.assertEqual(text(logon, "u:Password/u:Value"), "s3cret")

	def test_first_logon_commands_in_order(self):
		commands = self.shell.findall("u:FirstLogonCommands/u:SynchronousCommand", NS)
		self.assertEqual([text(c, "u:Order") for c in commands], ["1", "2"])
		self.assertEqual([text(c, "u:CommandLine") for c in commands], ["cmd /c one", "cmd /c two"])

	def test_special_characters_are_escaped(self):
		root = parse(options(password="a<b&c", first_logon_commands=("cmd /c echo x >> C:\\log 2>&1",)))
		shell = component(root, "oobeSystem", "Microsoft-Windows-Shell-Setup")
		self.assertEqual(text(shell, "u:FirstLogonCommands/u:SynchronousCommand/u:CommandLine"), "cmd /c echo x >> C:\\log 2>&1")
		self.assertEqual(text(shell, "u:AutoLogon/u:Password/u:Value"), "a<b&c")


MACHINE_PRIVACY_COMMANDS = [
	r'reg add "HKLM\SOFTWARE\Policies\Microsoft\Windows\LocationAndSensors" /v DisableLocation /t REG_DWORD /d 1 /f',
	r'reg add "HKLM\SOFTWARE\Policies\Microsoft\FindMyDevice" /v AllowFindMyDevice /t REG_DWORD /d 0 /f',
	r'reg add "HKLM\SOFTWARE\Policies\Microsoft\Windows\DataCollection" /v AllowTelemetry /t REG_DWORD /d 0 /f',
	r'reg add "HKLM\SOFTWARE\Microsoft\Windows\CurrentVersion\Policies\TextInput" /v AllowLinguisticDataCollection /t REG_DWORD /d 0 /f',
	r'reg add "HKLM\SOFTWARE\Policies\Microsoft\Windows\AdvertisingInfo" /v DisabledByGroupPolicy /t REG_DWORD /d 1 /f',
]
USER_PRIVACY_COMMAND = r'reg add "HKCU\SOFTWARE\Policies\Microsoft\Windows\CloudContent" /v DisableTailoredExperiencesWithDiagnosticData /t REG_DWORD /d 1 /f'


def specialize_paths(root):
	deployment = component(root, "specialize", "Microsoft-Windows-Deployment")
	return [text(command, "u:Path") for command in deployment.findall("u:RunSynchronous/u:RunSynchronousCommand", NS)]


def first_logon_lines(root):
	shell = component(root, "oobeSystem", "Microsoft-Windows-Shell-Setup")
	return [text(command, "u:CommandLine") for command in shell.findall("u:FirstLogonCommands/u:SynchronousCommand", NS)]


class PrivacyTests(unittest.TestCase):
	def test_names_in_table_order(self):
		self.assertEqual(PRIVACY_SETTING_NAMES, ("location", "find-my-device", "diagnostic-data", "inking-typing", "advertising-id", "tailored-experiences"))

	def test_nothing_is_written_by_default(self):
		root = parse()
		self.assertFalse(set(specialize_paths(root)) & set(MACHINE_PRIVACY_COMMANDS))
		self.assertEqual(first_logon_lines(root), ["cmd /c one", "cmd /c two"])

	def test_all_settings_write_their_policy_keys(self):
		root = parse(options(privacy_off=PRIVACY_SETTING_NAMES))
		self.assertEqual(specialize_paths(root)[-len(MACHINE_PRIVACY_COMMANDS):], MACHINE_PRIVACY_COMMANDS)
		self.assertEqual(first_logon_lines(root), [USER_PRIVACY_COMMAND, "cmd /c one", "cmd /c two"])

	def test_each_machine_setting_writes_only_its_key(self):
		for name, command in zip(PRIVACY_SETTING_NAMES, MACHINE_PRIVACY_COMMANDS):
			with self.subTest(name=name):
				root = parse(options(privacy_off=(name,)))
				self.assertEqual([path for path in specialize_paths(root) if path in MACHINE_PRIVACY_COMMANDS], [command])
				self.assertEqual(first_logon_lines(root), ["cmd /c one", "cmd /c two"])

	def test_user_setting_runs_first_at_logon(self):
		root = parse(options(privacy_off=("tailored-experiences",)))
		self.assertFalse(set(specialize_paths(root)) & set(MACHINE_PRIVACY_COMMANDS))
		shell = component(root, "oobeSystem", "Microsoft-Windows-Shell-Setup")
		commands = shell.findall("u:FirstLogonCommands/u:SynchronousCommand", NS)
		self.assertEqual([text(c, "u:Order") for c in commands], ["1", "2", "3"])
		self.assertEqual([text(c, "u:CommandLine") for c in commands], [USER_PRIVACY_COMMAND, "cmd /c one", "cmd /c two"])

	def test_specialize_orders_stay_in_sequence(self):
		deployment = component(parse(options(privacy_off=PRIVACY_SETTING_NAMES, num_lock_off=True)), "specialize", "Microsoft-Windows-Deployment")
		orders = [text(command, "u:Order") for command in deployment.findall("u:RunSynchronous/u:RunSynchronousCommand", NS)]
		self.assertEqual(orders, [str(order) for order in range(1, len(orders) + 1)])

	def test_unknown_setting_is_rejected(self):
		with self.assertRaises(UnattendError) as context:
			build_unattend(options(privacy_off=("location", "cortana")))
		self.assertEqual(str(context.exception), "unknown privacy setting 'cortana'. Known settings: {}".format(", ".join(PRIVACY_SETTING_NAMES)))

	def test_diagnostic_data_label_follows_the_edition(self):
		diagnostic_data = PRIVACY_SETTINGS[PRIVACY_SETTING_NAMES.index("diagnostic-data")]
		for edition in ("Education", "Education N", "IoT Enterprise LTSC"):
			with self.subTest(edition=edition):
				self.assertEqual(privacy_label(diagnostic_data, edition), "Diagnostic data (turn off)")
		for edition in ("Home", "Pro", "Pro Education", "Pro for Workstations"):
			with self.subTest(edition=edition):
				self.assertEqual(privacy_label(diagnostic_data, edition), "Diagnostic data (lower to Required)")

	def test_other_labels_do_not_change(self):
		labels = [privacy_label(setting, "Pro") for setting in PRIVACY_SETTINGS if setting.name != "diagnostic-data"]
		self.assertEqual(labels, ["Location", "Find my device", "Inking and typing", "Advertising ID", "Tailored experiences"])


class ValidationTests(unittest.TestCase):
	def test_rejects_bad_computer_name(self):
		for name in ("", "A" * 16, "has space", "12345"):
			with self.assertRaises(UnattendError):
				build_unattend(options(computer_name=name))

	def test_rejects_bad_username(self):
		for name in ("", "a/b", "x" * 21, "bob.", "Administrator", "SYSTEM", "windows"):
			with self.subTest(name=name), self.assertRaises(UnattendError):
				build_unattend(options(username=name))

	def test_username_for_mac_username(self):
		for mac_username, username in (("carter", "carter"), ("a+b", "ab"), ("x" * 19 + ".yz", "x" * 19), ("bob.", "bob"), ("guest", "user"), ("windows", "user"), ("@", "user")):
			with self.subTest(mac_username=mac_username):
				self.assertEqual(username_for(mac_username, "WINDOWS"), username)
		self.assertEqual(username_for("user", "USER"), "winuser")

	def test_rejects_long_command(self):
		with self.assertRaises(UnattendError):
			build_unattend(options(first_logon_commands=("x" * 1025,)))

	def test_computer_name_for_vm_name(self):
		self.assertEqual(computer_name_for("Windows"), "WINDOWS")
		self.assertEqual(computer_name_for("My Windows 11 Machine"), "MYWINDOWS11MACH")
		self.assertEqual(computer_name_for("123"), "WINDOWS-VM")


class TimeZoneTests(unittest.TestCase):
	def test_known_zone(self):
		self.assertEqual(windows_time_zone("America/Phoenix"), "US Mountain Standard Time")
		self.assertEqual(windows_time_zone("Europe/Berlin"), "W. Europe Standard Time")
		self.assertEqual(windows_time_zone("Asia/Kolkata"), "India Standard Time")
		self.assertEqual(windows_time_zone("Europe/Kyiv"), "FLE Standard Time")
		self.assertEqual(windows_time_zone("UTC"), "UTC")

	def test_unknown_zone_is_none(self):
		self.assertIsNone(windows_time_zone("Mars/Olympus"))

	def test_mac_time_zone_from_link(self):
		with tempfile.TemporaryDirectory() as directory:
			link = os.path.join(directory, "localtime")
			os.symlink("/var/db/timezone/zoneinfo/America/New_York", link)
			self.assertEqual(mac_time_zone(link), "Eastern Standard Time")

	def test_mac_time_zone_missing_link(self):
		self.assertIsNone(mac_time_zone("/nonexistent/localtime"))


GUEST_TOOLS = "utm-guest-tools-0.1.271.exe"
NVDA_FILES = {"nvda": "nvda_2026.3.1.exe"}
ALL_APP_FILES = {name: name + ".exe" for name in APP_NAMES}
PAYLOAD_LOOP = "cmd /c for %d in (D E F G H I J K L M N O P Q R S T U V W X Y Z) do @if exist %d:\\wn\\payload.tag "
LOG = " >> C:\\wn-setup.log 2>&1"
JAWS_RUN_COMMAND = 'cmd /c reg add "HKLM\\Software\\Microsoft\\Windows\\CurrentVersion\\Run" /v JAWS /t REG_SZ /d "\\"C:\\Program Files\\Freedom Scientific\\JAWS\\2026\\jfw.exe\\" /run" /f' + LOG
JAWS_SETTING_COMMAND = 'cmd /c reg add "HKCU\\Software\\Freedom Scientific\\JAWS" /v Run /t REG_DWORD /d 1 /f' + LOG


def first_index(commands, text):
	return next(index for index, command in enumerate(commands) if text in command)


class SetupCommandTests(unittest.TestCase):
	def setUp(self):
		self.commands = setup_commands(GUEST_TOOLS, NVDA_FILES, "nvda")

	def test_drivers_first_in_order(self):
		drivers = ["NetKVM", "viogpudo", "vioinput", "viostor", "vioscsi", "vioserial", "Balloon", "viorng"]
		for index, driver in enumerate(drivers):
			self.assertIn("pnputil /add-driver %d:\\virtio\\{}\\w11\\ARM64\\*.inf /install".format(driver), self.commands[index])
			self.assertIn(PAYLOAD_TAG, self.commands[index])
		self.assertIn("DisplaySwitch.exe /internal", self.commands[len(drivers)])

	def test_guest_tools_then_apps_then_reboot(self):
		joined = "\n".join(self.commands)
		guest_tools = joined.index("utm-guest-tools-0.1.271.exe /S")
		nvda = joined.index("apps\\nvda\\nvda_2026.3.1.exe --install-silent")
		start_after_sign_in = joined.index("nvda_nvda_v1")
		self.assertLess(guest_tools, nvda)
		self.assertLess(nvda, start_after_sign_in)
		self.assertIn("C:\\wn-setup-done", self.commands[-1])
		self.assertTrue(self.commands[-1].endswith("shutdown /r /t 5"))

	def test_redirections_run_in_cmd(self):
		for command in self.commands:
			if ">" in command:
				self.assertTrue(command.startswith("cmd /c "), command)

	def test_without_apps(self):
		commands = setup_commands(GUEST_TOOLS, {})
		self.assertNotIn("nvda", "\n".join(commands).lower())
		self.assertNotIn("\\apps\\", "\n".join(commands))

	def test_battery_driver_before_reboot(self):
		battery = [index for index, command in enumerate(self.commands) if "install-wn-acpi.ps1" in command]
		self.assertEqual(battery, [len(self.commands) - 3])
		command = self.commands[battery[0]]
		self.assertIn(PAYLOAD_TAG, command)
		self.assertIn("powershell -ExecutionPolicy Bypass -File %d:\\efi\\install-wn-acpi.ps1", command)
		self.assertTrue(command.endswith(">> C:\\wn-setup.log 2>&1"))

	def test_battery_service_after_driver(self):
		service = [index for index, command in enumerate(self.commands) if "install-wn-battery-notify.ps1" in command]
		self.assertEqual(service, [len(self.commands) - 2])
		command = self.commands[service[0]]
		self.assertIn(PAYLOAD_TAG, command)
		self.assertIn("powershell -ExecutionPolicy Bypass -File %d:\\efi\\install-wn-battery-notify.ps1", command)
		self.assertTrue(command.endswith(">> C:\\wn-setup.log 2>&1"))

	def test_mic_speaker_script_before_battery(self):
		scripts = [index for index, command in enumerate(self.commands) if "hide-mic-speaker.ps1" in command]
		self.assertEqual(scripts, [len(self.commands) - 4])
		command = self.commands[scripts[0]]
		self.assertIn(PAYLOAD_TAG, command)
		self.assertIn("powershell -ExecutionPolicy Bypass -File %d:\\tools\\hide-mic-speaker.ps1", command)
		self.assertTrue(command.endswith(">> C:\\wn-setup.log 2>&1"))

	def test_power_settings_before_mic_speaker_script(self):
		power = [command for command in self.commands if "powercfg" in command]
		self.assertEqual(power, [
			"cmd /c powercfg /setacvalueindex SCHEME_CURRENT SUB_BUTTONS PBUTTONACTION 3 >> C:\\wn-setup.log 2>&1",
			"cmd /c powercfg /setdcvalueindex SCHEME_CURRENT SUB_BUTTONS PBUTTONACTION 3 >> C:\\wn-setup.log 2>&1",
			"cmd /c powercfg /setactive SCHEME_CURRENT >> C:\\wn-setup.log 2>&1",
			"cmd /c powercfg /change monitor-timeout-ac 0 >> C:\\wn-setup.log 2>&1",
			"cmd /c powercfg /change monitor-timeout-dc 0 >> C:\\wn-setup.log 2>&1",
		])
		self.assertEqual(self.commands.index(power[-1]), len(self.commands) - 5)

	def test_without_battery(self):
		commands = setup_commands(GUEST_TOOLS, NVDA_FILES, "nvda", battery=False)
		joined = "\n".join(commands)
		self.assertNotIn("install-wn-acpi", joined)
		self.assertNotIn("install-wn-battery-notify", joined)
		self.assertEqual(len(commands), len(self.commands) - 2)

	def test_num_lock_stays_on_by_default(self):
		self.assertNotIn("InitialKeyboardIndicators", "\n".join(self.commands))

	def test_num_lock_off(self):
		commands = setup_commands(GUEST_TOOLS, NVDA_FILES, "nvda", num_lock_off=True)
		self.assertIn("cmd /c reg add \"HKCU\\Control Panel\\Keyboard\" /v InitialKeyboardIndicators /t REG_SZ /d 2147483648 /f >> C:\\wn-setup.log 2>&1", commands)
		self.assertEqual(len(commands), len(self.commands) + 1)
		self.assertTrue(commands[-1].endswith("shutdown /r /t 5"))

	def test_commands_fit_unattend_limit(self):
		build_unattend(options(first_logon_commands=tuple(self.commands)))

	def test_app_commands_on_the_disc_are_logged_and_find_the_disc(self):
		self.assertIn(PAYLOAD_LOOP + "%d:\\tools\\apps\\nvda\\nvda_2026.3.1.exe --install-silent --enable-start-on-logon=False" + LOG, self.commands)

	def test_command_that_writes_its_own_output_is_not_logged(self):
		self.assertIn('cmd /c for /l %i in (1,1,60) do @if not exist "C:\\Program Files\\NVDA\\nvda.exe" ping -n 3 127.0.0.1 >nul', self.commands)

	def test_command_off_the_disc_is_logged_but_not_wrapped(self):
		self.assertIn('cmd /c reg add "HKCU\\Software\\Microsoft\\Windows NT\\CurrentVersion\\Accessibility" /v Configuration /t REG_SZ /d nvda_nvda_v1 /f' + LOG, self.commands)

	def test_nvda_chosen_to_start_also_runs_at_the_sign_in_screen(self):
		self.assertIn('cmd /c reg add "HKLM\\Software\\Microsoft\\Windows NT\\CurrentVersion\\Accessibility" /v Configuration /t REG_SZ /d nvda_nvda_v1 /f' + LOG, self.commands)

	def test_store_script_runs_from_the_disc_before_winget(self):
		commands = setup_commands(GUEST_TOOLS, {"winget": "winget-install.ps1", "store": "install-store.ps1"})
		store = PAYLOAD_LOOP + "powershell -ExecutionPolicy Bypass -File %d:\\tools\\apps\\store\\install-store.ps1 <nul" + LOG
		self.assertIn(store, commands)
		self.assertLess(commands.index(store), first_index(commands, "winget-install.ps1"))

	def test_zip_app_commands_use_the_app_folder(self):
		commands = setup_commands(GUEST_TOOLS, {"notepad2": "notepad2_4.2.25_x64.zip"})
		self.assertIn(PAYLOAD_LOOP + 'xcopy %d:\\tools\\apps\\notepad2 "C:\\Program Files\\Notepad2" /E /I /Y' + LOG, commands)

	def test_notepad2_replaces_windows_11_notepad(self):
		commands = setup_commands(GUEST_TOOLS, {"notepad2": "notepad2_4.2.25_x64.zip"})
		use_filter = next(i for i, command in enumerate(commands) if "/v UseFilter" in command)
		debugger = next(i for i, command in enumerate(commands) if "notepad.exe\" /v Debugger" in command)
		self.assertLess(use_filter, debugger)
		self.assertTrue(any("Remove-AppxPackage -AllUsers" in command and "Remove-AppxProvisionedPackage" in command for command in commands))
		self.assertIn('cmd /c del "%LOCALAPPDATA%\\Microsoft\\WindowsApps\\notepad.exe"' + LOG, commands)

	def test_taskmon_installs_silently_and_replaces_task_manager(self):
		commands = setup_commands(GUEST_TOOLS, {"taskmon": "taskmon-setup-arm64.exe"})
		self.assertIn(PAYLOAD_LOOP + "%d:\\tools\\apps\\taskmon\\taskmon-setup-arm64.exe /S" + LOG, commands)
		self.assertIn('cmd /c reg add "HKLM\\SOFTWARE\\Microsoft\\Windows NT\\CurrentVersion\\Image File Execution Options\\Taskmgr.exe" /v Debugger /t REG_SZ /d "\\"C:\\Program Files\\Taskmon\\taskmon.exe\\"" /f' + LOG, commands)

	def test_app_command_keeps_literal_braces(self):
		app = App(name="braces", label="Braces", source=Url("https://example.com/braces.exe", "0" * 64), commands=())
		command = _app_command(app, "braces.exe", 'powershell -Command "& { {dir}\\{file} }" {GUID}')
		self.assertIn('"& { %d:\\tools\\apps\\braces\\braces.exe }" {GUID}', command)

	def test_apps_run_in_catalog_order(self):
		commands = setup_commands(GUEST_TOOLS, dict(reversed(list(ALL_APP_FILES.items()))), "jaws")
		order = [first_index(commands, "\\apps\\{}".format(name)) for name in sorted(ALL_APP_FILES, key=APP_NAMES.index)]
		self.assertEqual(order, sorted(order))
		self.assertLess(order[-1], first_index(commands, "powercfg"))

	def test_only_the_chosen_screen_reader_starts_after_every_app(self):
		commands = setup_commands(GUEST_TOOLS, ALL_APP_FILES, "jaws")
		joined = "\n".join(commands)
		self.assertNotIn("nvda_nvda_v1", joined)
		self.assertNotIn("Accessibility\" /v Configuration", joined)
		last_app = max(ALL_APP_FILES, key=APP_NAMES.index)
		last_app_entry = apps_named([last_app])[0]
		last_install = commands.index(_app_command(last_app_entry, ALL_APP_FILES[last_app], last_app_entry.commands[-1]))
		self.assertLess(last_install, commands.index(JAWS_RUN_COMMAND))
		self.assertLess(last_install, commands.index(JAWS_SETTING_COMMAND))

	def test_jaws_does_not_start_when_nvda_is_chosen(self):
		commands = setup_commands(GUEST_TOOLS, ALL_APP_FILES, "nvda")
		self.assertNotIn(JAWS_RUN_COMMAND, commands)
		self.assertNotIn(JAWS_SETTING_COMMAND, commands)

	def test_no_screen_reader_starts_when_none_is_chosen(self):
		joined = "\n".join(setup_commands(GUEST_TOOLS, ALL_APP_FILES))
		self.assertNotIn("nvda_nvda_v1", joined)
		self.assertNotIn(JAWS_RUN_COMMAND, joined)
		self.assertNotIn(JAWS_SETTING_COMMAND, joined)

	def test_every_app_fits_the_unattend_limit(self):
		build_unattend(options(first_logon_commands=tuple(setup_commands(GUEST_TOOLS, ALL_APP_FILES, "nvda"))))

	def test_setup_drivers_exclude_display(self):
		self.assertNotIn("viogpudo", SETUP_DRIVERS)
		self.assertIn("NetKVM", SETUP_DRIVERS)
		self.assertIn("viostor", SETUP_DRIVERS)


if __name__ == "__main__":
	unittest.main()
