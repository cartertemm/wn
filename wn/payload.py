"""Build the ISO image that carries the answer file, virtio drivers, and installers into Windows Setup."""

import contextlib
import dataclasses
import fnmatch
import os
import shutil
import subprocess
import tempfile
import zipfile

from wn.errors import WnError
from wn.unattend import (
	APPS_FOLDER,
	BATTERY_INSTALLER,
	BATTERY_NOTIFY_INSTALLER,
	BATTERY_NOTIFY_SOURCE,
	DRIVER_SUBPATH,
	EFI_FOLDER,
	FIRST_LOGON_DRIVERS,
	MIC_SPEAKER_SCRIPT,
	PAYLOAD_TAG,
	SETUP_DRIVERS,
	TOOLS_FOLDER,
	VIRTIO_FOLDER,
	WINPE_DRIVER_FOLDER,
	build_unattend,
	setup_commands,
)

VOLUME_NAME = "WNSETUP"
ANSWER_FILE_NAME = "autounattend.xml"
GUEST_TOOLS_PATTERN = "utm-guest-tools-*.exe"
GUEST_DIRECTORY = os.path.join(os.path.dirname(os.path.abspath(__file__)), "guest")
MIC_SPEAKER_SCRIPT_PATH = os.path.join(GUEST_DIRECTORY, MIC_SPEAKER_SCRIPT)
BATTERY_DRIVER = os.path.join(os.path.dirname(os.path.abspath(__file__)), "efi", "wn-acpi.efi")
BATTERY_FILES = (
	BATTERY_DRIVER,
	os.path.join(GUEST_DIRECTORY, BATTERY_INSTALLER),
	os.path.join(GUEST_DIRECTORY, BATTERY_NOTIFY_INSTALLER),
	os.path.join(GUEST_DIRECTORY, BATTERY_NOTIFY_SOURCE),
)
ZIP_SUFFIX = ".zip"


class PayloadError(WnError):
	"""Raised when the payload cannot be staged or the disk image cannot be written."""


def _hdiutil(*arguments):
	result = subprocess.run(["hdiutil"] + list(arguments), capture_output=True, text=True)
	if result.returncode != 0:
		detail = result.stderr.strip() or result.stdout.strip() or "no output"
		raise PayloadError("hdiutil {} failed: {}".format(arguments[0], detail))
	return result.stdout


@contextlib.contextmanager
def mounted(image_path):
	"""Attach a disk image read-only without showing it in Finder and yield its mount point."""
	with tempfile.TemporaryDirectory(prefix="wn-mount-") as mount_point:
		_hdiutil("attach", "-readonly", "-nobrowse", "-noautoopen", "-mountpoint", mount_point, image_path)
		try:
			yield mount_point
		finally:
			try:
				_hdiutil("detach", mount_point)
			except PayloadError:
				_hdiutil("detach", "-force", mount_point)


def clone_file(source, destination, run=subprocess.run):
	"""Copy with an APFS clone, which takes no space until either file changes. Fall back to a plain copy."""
	if run(["cp", "-c", source, destination], capture_output=True).returncode != 0:
		shutil.copyfile(source, destination)


def _copy_tree(source, destination):
	"""Copy file contents only, so read-only modes from an ISO do not follow the files."""
	for parent, _, names in os.walk(source):
		target = os.path.join(destination, os.path.relpath(parent, source))
		os.makedirs(target, exist_ok=True)
		for name in names:
			shutil.copyfile(os.path.join(parent, name), os.path.join(target, name))


def _stage_drivers(staging, virtio_mount):
	for driver in FIRST_LOGON_DRIVERS:
		source = os.path.join(virtio_mount, driver, *DRIVER_SUBPATH)
		if not os.path.isdir(source):
			raise PayloadError("the virtio-win ISO has no {} folder".format(os.path.join(driver, *DRIVER_SUBPATH)))
		_copy_tree(source, os.path.join(staging, VIRTIO_FOLDER, driver, *DRIVER_SUBPATH))
		if driver in SETUP_DRIVERS:
			_copy_tree(source, os.path.join(staging, WINPE_DRIVER_FOLDER, driver))


def _stage_guest_tools(tools_folder, guest_tools_mount):
	installers = sorted(fnmatch.filter(os.listdir(guest_tools_mount), GUEST_TOOLS_PATTERN))
	if not installers:
		raise PayloadError("the UTM guest tools ISO has no {} installer".format(GUEST_TOOLS_PATTERN))
	installer = installers[-1]
	shutil.copyfile(os.path.join(guest_tools_mount, installer), os.path.join(tools_folder, installer))
	return installer


def _stage_battery(staging):
	efi_folder = os.path.join(staging, EFI_FOLDER)
	os.makedirs(efi_folder, exist_ok=True)
	for source in BATTERY_FILES:
		shutil.copyfile(source, os.path.join(efi_folder, os.path.basename(source)))


def _zip_member_paths(archive):
	"""Map each file in ``archive`` to its path with ``/`` separators and without a top folder that every file shares.

	Zips made on Windows can use ``\\`` as the separator, and release zips often put every file in a versioned folder.
	Raise ``PayloadError`` when a path would land outside the app's folder.
	"""
	paths = {member: member.filename.replace("\\", "/") for member in archive.infolist() if not member.is_dir() and not member.filename.endswith("\\")}
	for member, path in paths.items():
		if path.startswith("/") or ".." in path.split("/"):
			raise PayloadError("{} has an unsafe path: {}".format(archive.filename, member.filename))
	tops = {path.split("/")[0] for path in paths.values()}
	if len(tops) == 1 and all("/" in path for path in paths.values()):
		prefix = tops.pop() + "/"
		paths = {member: path[len(prefix):] for member, path in paths.items()}
	return paths


def _extract_zip(path, folder):
	with zipfile.ZipFile(path) as archive:
		for member, relative in _zip_member_paths(archive).items():
			target = os.path.join(folder, *relative.split("/"))
			os.makedirs(os.path.dirname(target), exist_ok=True)
			with archive.open(member) as source, open(target, "wb") as destination:
				shutil.copyfileobj(source, destination)


def _stage_apps(tools_folder, app_paths):
	"""Put each app in its own folder. Extract each zip here. The first-logon commands do not unzip files."""
	for name, path in app_paths.items():
		folder = os.path.join(tools_folder, APPS_FOLDER, name)
		os.makedirs(folder)
		if path.lower().endswith(ZIP_SUFFIX):
			_extract_zip(path, folder)
		else:
			clone_file(path, os.path.join(folder, os.path.basename(path)))


def stage_payload(staging, virtio_iso, guest_tools_iso, app_paths, battery=True):
	"""Fill ``staging`` with the drivers, guest tools, the apps in ``app_paths``, the mic speaker script, and the battery driver. Return the guest tools installer name.

	``app_paths`` maps each app's name to its downloaded file. The caller writes ``autounattend.xml`` into ``staging`` before calling ``write_iso_image``.
	"""
	tools_folder = os.path.join(staging, TOOLS_FOLDER)
	os.makedirs(tools_folder, exist_ok=True)
	tag_path = os.path.join(staging, *PAYLOAD_TAG.split("\\"))
	os.makedirs(os.path.dirname(tag_path), exist_ok=True)
	with open(tag_path, "w") as tag:
		tag.write("wn setup payload\n")
	with mounted(virtio_iso) as virtio_mount:
		_stage_drivers(staging, virtio_mount)
	with mounted(guest_tools_iso) as guest_tools_mount:
		installer = _stage_guest_tools(tools_folder, guest_tools_mount)
	_stage_apps(tools_folder, app_paths)
	shutil.copyfile(MIC_SPEAKER_SCRIPT_PATH, os.path.join(tools_folder, MIC_SPEAKER_SCRIPT))
	if battery:
		_stage_battery(staging)
	return installer


def write_iso_image(staging, image_path):
	"""Write the contents of ``staging`` to a new UDF, ISO 9660, and Joliet image at ``image_path``.

	Windows reads the UDF part, which keeps file names longer than the 64 characters Joliet allows.

	Windows Setup looks for ``autounattend.xml`` on removable media. UTM attaches a USB disk image as a fixed
	disk, which Setup does not search, so the payload goes on a CD instead.
	"""
	if os.path.exists(image_path):
		raise PayloadError("{} already exists".format(image_path))
	_hdiutil("makehybrid", "-quiet", "-udf", "-iso", "-joliet", "-default-volume-name", VOLUME_NAME, "-o", image_path, staging)
	return image_path


def build_payload_iso(image_path, unattend_options, virtio_iso, guest_tools_iso, app_paths, start_screen_reader=None, battery=True):
	"""Write the complete setup disc: drivers, apps, and an answer file whose first-logon steps install them."""
	with tempfile.TemporaryDirectory(prefix="wn-payload-") as staging:
		guest_tools_name = stage_payload(staging, virtio_iso, guest_tools_iso, app_paths, battery)
		app_files = {name: os.path.basename(path) for name, path in app_paths.items()}
		commands = tuple(setup_commands(guest_tools_name, app_files, start_screen_reader, battery, unattend_options.num_lock_off))
		answer_file = build_unattend(dataclasses.replace(unattend_options, first_logon_commands=commands))
		with open(os.path.join(staging, ANSWER_FILE_NAME), "wb") as output:
			output.write(answer_file)
		return write_iso_image(staging, image_path)
