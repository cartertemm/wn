"""The apps wn setup can install in a new VM. To add an app, add an entry to ``APPS``."""

import dataclasses
from typing import Optional, Tuple, Union

from wn.downloads import GitHubAsset, GuestScript, NvdaRelease, Url, WingetPackage

Source = Union[NvdaRelease, WingetPackage, GitHubAsset, GuestScript, Url]

ACCESSIBILITY_KEY = r"Software\Microsoft\Windows NT\CurrentVersion\Accessibility"
NVDA_AT_NAME = "nvda_nvda_v1"
NVDA_INSTALLED_PATH = r"C:\Program Files\NVDA\nvda.exe"
NVDA_INSTALL_WAIT_ROUNDS = 60
JAWS_VERSION = "2026"
JAWS_PACKAGE_ID = "FreedomScientific.JAWS." + JAWS_VERSION
JAWS_EXE = r"C:\Program Files\Freedom Scientific\JAWS\{}\jfw.exe".format(JAWS_VERSION)
JAWS_RUN_KEY = r"HKLM\Software\Microsoft\Windows\CurrentVersion\Run"
JAWS_SETTINGS_KEY = r"HKCU\Software\Freedom Scientific\JAWS"
SCOOP_INSTALLER_URL = "https://raw.githubusercontent.com/ScoopInstaller/Install/e983215f03f87e63e341337fe106fb5fc9c35bd1/install.ps1"
SCOOP_INSTALLER_SHA256 = "4d2e09ddc6deba5268dc8125f5234c16327cc3f39b104172e91fe3838ac9c639"
NOTEPAD2_URL = "https://www.flos-freeware.ch/zip/notepad2_4.2.25_x64.zip"
NOTEPAD2_SHA256 = "37a62f7e891335a1e671f444cefe761fcd814a2fa1a3141fe2501d8433d8920b"
NOTEPAD2_FOLDER = r"C:\Program Files\Notepad2"
NOTEPAD2_EXE = NOTEPAD2_FOLDER + r"\Notepad2.exe"
NOTEPAD_IFEO_KEY = r"HKLM\SOFTWARE\Microsoft\Windows NT\CurrentVersion\Image File Execution Options\notepad.exe"
STORE_NOTEPAD_PACKAGE = "Microsoft.WindowsNotepad"
NOTEPAD_ALIAS = r"%LOCALAPPDATA%\Microsoft\WindowsApps\notepad.exe"
TASK_MANAGER_URL = "https://win7games.com/download/tm_cfg_win8_win10.zip"
TASK_MANAGER_SHA256 = "516c20ed4e2c3dd6024789af6066df95b62d675926a44f54ce97964108f92a6a"
TASK_MANAGER_REFERER = "https://win7games.com/"
TASK_MANAGER = "Task Manager"
TASKMON_EXE = r"C:\Program Files\Taskmon\taskmon.exe"
TASK_MANAGER_IFEO_KEY = r"HKLM\SOFTWARE\Microsoft\Windows NT\CurrentVersion\Image File Execution Options\Taskmgr.exe"


@dataclasses.dataclass(frozen=True)
class App:
	"""An app wn setup can install.

	``commands`` install it at first logon. ``{dir}`` stands for the app's folder on the setup disc and ``{file}`` for the downloaded file. Setup extracts a zip, and its commands name the files inside it.
	``start_commands`` mark a screen reader. They run only for the screen reader chosen to start at sign-in.
	``replaces`` names the Windows program the app takes over. Only one app can replace each program.
	"""
	name: str
	label: str
	source: Source
	commands: Tuple[str, ...]
	default: bool = False
	start_commands: Tuple[str, ...] = ()
	replaces: Optional[str] = None


def _start_at_sign_in(hive, at_name):
	return r'cmd /c reg add "{}\{}" /v Configuration /t REG_SZ /d {} /f'.format(hive, ACCESSIBILITY_KEY, at_name)


APPS = (
	App(
		name="nvda",
		label="NVDA screen reader",
		source=NvdaRelease(),
		commands=(
			r"{dir}\{file} --install-silent --enable-start-on-logon=False",
			r'cmd /c for /l %i in (1,1,{}) do @if not exist "{}" ping -n 3 127.0.0.1 >nul'.format(NVDA_INSTALL_WAIT_ROUNDS, NVDA_INSTALLED_PATH),
		),
		default=True,
		start_commands=(_start_at_sign_in("HKLM", NVDA_AT_NAME), _start_at_sign_in("HKCU", NVDA_AT_NAME)),
	),
	App(
		name="jaws",
		label="JAWS screen reader",
		source=WingetPackage(JAWS_PACKAGE_ID),
		commands=(r"{dir}\{file} /type silent",),
		start_commands=(
			r'cmd /c reg add "{}" /v JAWS /t REG_SZ /d "\"{}\" /run" /f'.format(JAWS_RUN_KEY, JAWS_EXE),
			r'cmd /c reg add "{}" /v Run /t REG_DWORD /d 1 /f'.format(JAWS_SETTINGS_KEY),
		),
	),
	App(
		name="store",
		label="Microsoft Store",
		source=GuestScript("install-store.ps1"),
		commands=(r"powershell -ExecutionPolicy Bypass -File {dir}\{file} <nul",),
	),
	App(
		name="winget",
		label="Winget",
		source=GitHubAsset("asheroto", "winget-install", "winget-install.ps1"),
		commands=(r"powershell -ExecutionPolicy Bypass -File {dir}\{file} -Force <nul",),
	),
	App(
		name="scoop",
		label="Scoop",
		source=Url(SCOOP_INSTALLER_URL, SCOOP_INSTALLER_SHA256),
		commands=(r"powershell -ExecutionPolicy Bypass -File {dir}\{file} -RunAsAdmin <nul",),
	),
	App(
		name="notepad2",
		label="Notepad2 by Flo's Freeware",
		source=Url(NOTEPAD2_URL, NOTEPAD2_SHA256),
		commands=(
			'xcopy {dir} "' + NOTEPAD2_FOLDER + '" /E /I /Y',
			'cmd /c reg delete "{}" /v UseFilter /f'.format(NOTEPAD_IFEO_KEY),
			r'cmd /c reg add "{}" /v Debugger /t REG_SZ /d "\"{}\" /z" /f'.format(NOTEPAD_IFEO_KEY, NOTEPAD2_EXE),
			'cmd /c powershell -NoProfile -Command "Get-AppxPackage -AllUsers {0} | Remove-AppxPackage -AllUsers; Get-AppxProvisionedPackage -Online | Where-Object DisplayName -eq {0} | Remove-AppxProvisionedPackage -Online" <nul'.format(STORE_NOTEPAD_PACKAGE),
			'cmd /c del "{}"'.format(NOTEPAD_ALIAS),
		),
	),
	App(
		name="taskmgr",
		label="Classic Windows 7 Task Manager",
		source=Url(TASK_MANAGER_URL, TASK_MANAGER_SHA256, {"Referer": TASK_MANAGER_REFERER}),
		commands=(r"{dir}\tm_cfg_win8-win10.exe /VERYSILENT /SUPPRESSMSGBOXES /NORESTART",),
		replaces=TASK_MANAGER,
	),
	App(
		name="taskmon",
		label="Taskmon task manager",
		source=GitHubAsset("trypsynth", "taskmon", "taskmon-setup-arm64.exe"),
		commands=(
			r"{dir}\{file} /S",
			r'cmd /c reg add "{}" /v Debugger /t REG_SZ /d "\"{}\"" /f'.format(TASK_MANAGER_IFEO_KEY, TASKMON_EXE),
		),
		replaces=TASK_MANAGER,
	),
	App(
		name="debloat",
		label="Win11Debloat",
		source=GitHubAsset("Raphire", "Win11Debloat", "Win11Debloat.zip"),
		commands=(r"powershell -ExecutionPolicy Bypass -File {dir}\Win11Debloat.ps1 -Silent -RunDefaults <nul",),
	),
)
APP_NAMES = tuple(app.name for app in APPS)
DEFAULT_APP_NAMES = tuple(app.name for app in APPS if app.default)


def apps_named(names):
	"""Return the apps in ``names`` in catalog order."""
	return tuple(app for app in APPS if app.name in names)


def screen_readers(names):
	"""Return the names of the screen readers in ``names`` in catalog order."""
	return tuple(app.name for app in apps_named(names) if app.start_commands)


def check_replacements(names):
	"""Raise ValueError when two apps in ``names`` replace the same Windows program."""
	chosen = [app for app in apps_named(names) if app.replaces]
	for app in chosen:
		rivals = [other.label for other in chosen if other.replaces == app.replaces]
		if len(rivals) > 1:
			raise ValueError("Choose only one app that replaces {}: {}".format(app.replaces, ", ".join(rivals)))
