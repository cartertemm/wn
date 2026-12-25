import os
import shutil
import subprocess
import tempfile
import unittest
import zipfile
from unittest import mock

from wn.payload import (
	PayloadError,
	VOLUME_NAME,
	build_payload_iso,
	clone_file,
	mounted,
	stage_payload,
	write_iso_image,
)
import xml.etree.ElementTree as ET

from wn.downloads import GuestScript
from wn.unattend import FIRST_LOGON_DRIVERS, PAYLOAD_TAG, SETUP_DRIVERS, WINPE_DRIVER_FOLDER, UnattendOptions

ISO_SECTOR_SIZE = 2048
ISO_PRIMARY_DESCRIPTOR_OFFSET = 16 * ISO_SECTOR_SIZE
HAS_HDIUTIL = shutil.which("hdiutil") is not None
REPO_ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))


def write_file(path, content=b"x"):
	os.makedirs(os.path.dirname(path), exist_ok=True)
	with open(path, "wb") as output:
		output.write(content)


def make_iso(folder, iso_path):
	for parent, directories, _ in os.walk(folder):
		for directory in directories:
			os.chmod(os.path.join(parent, directory), 0o555)
	subprocess.run(["hdiutil", "makehybrid", "-quiet", "-udf", "-iso", "-joliet", "-o", iso_path, folder], check=True)
	subprocess.run(["chmod", "-R", "u+w", folder], check=True)


@unittest.skipUnless(HAS_HDIUTIL, "needs macOS hdiutil")
class PayloadImageTests(unittest.TestCase):
	def setUp(self):
		self.directory = tempfile.TemporaryDirectory()
		self.addCleanup(self.directory.cleanup)
		root = self.directory.name
		virtio = os.path.join(root, "virtio-src")
		for driver in FIRST_LOGON_DRIVERS + ("viosock",):
			write_file(os.path.join(virtio, driver, "w11", "ARM64", driver.lower() + ".inf"), b"inf")
			write_file(os.path.join(virtio, driver, "w10", "ARM64", "old.inf"), b"old")
		self.virtio_iso = os.path.join(root, "virtio.iso")
		make_iso(virtio, self.virtio_iso)
		tools = os.path.join(root, "tools-src")
		write_file(os.path.join(tools, "utm-guest-tools-0.1.271.exe"), b"guest tools")
		write_file(os.path.join(tools, "Drivers", "big.sys"), b"ignored")
		self.guest_tools_iso = os.path.join(root, "tools.iso")
		make_iso(tools, self.guest_tools_iso)
		self.nvda = os.path.join(root, "nvda_2026.3.1.exe")
		write_file(self.nvda, b"nvda")
		self.staging = os.path.join(root, "staging")
		self.notepad2_zip = os.path.join(root, "notepad2_4.2.25_x64.zip")
		with zipfile.ZipFile(self.notepad2_zip, "w") as archive:
			archive.writestr("Notepad2.exe", b"notepad2")
			archive.writestr("Notepad2.ini", b"[Settings]")

	def test_stage_layout(self):
		guest_tools_name = stage_payload(self.staging, self.virtio_iso, self.guest_tools_iso, {"nvda": self.nvda})
		self.assertEqual(guest_tools_name, "utm-guest-tools-0.1.271.exe")
		listing = sorted(os.path.relpath(os.path.join(folder, name), self.staging) for folder, _, names in os.walk(self.staging) for name in names)
		expected = [os.path.join("tools", "apps", "nvda", "nvda_2026.3.1.exe"), os.path.join("tools", "utm-guest-tools-0.1.271.exe"), os.path.join("tools", "hide-mic-speaker.ps1"), PAYLOAD_TAG.replace("\\", os.sep)]
		expected += [os.path.join("virtio", driver, "w11", "ARM64", driver.lower() + ".inf") for driver in FIRST_LOGON_DRIVERS]
		expected += [os.path.join(WINPE_DRIVER_FOLDER, driver, driver.lower() + ".inf") for driver in SETUP_DRIVERS]
		expected += [os.path.join("efi", name) for name in ("wn-acpi.efi", "install-wn-acpi.ps1", "install-wn-battery-notify.ps1", "wn-battery-notify.cs")]
		self.assertEqual(listing, sorted(expected))

	def test_battery_files_match_repo(self):
		stage_payload(self.staging, self.virtio_iso, self.guest_tools_iso, {})
		for name, repo_path in (("wn-acpi.efi", ("wn", "efi", "wn-acpi.efi")), ("install-wn-acpi.ps1", ("wn", "guest", "install-wn-acpi.ps1")), ("install-wn-battery-notify.ps1", ("wn", "guest", "install-wn-battery-notify.ps1")), ("wn-battery-notify.cs", ("wn", "guest", "wn-battery-notify.cs"))):
			with open(os.path.join(self.staging, "efi", name), "rb") as staged, open(os.path.join(REPO_ROOT, *repo_path), "rb") as source:
				self.assertEqual(staged.read(), source.read(), name)

	def test_stage_without_battery(self):
		stage_payload(self.staging, self.virtio_iso, self.guest_tools_iso, {}, battery=False)
		self.assertFalse(os.path.exists(os.path.join(self.staging, "efi")))

	def test_staging_can_be_deleted(self):
		stage_payload(self.staging, self.virtio_iso, self.guest_tools_iso, {"nvda": self.nvda})
		shutil.rmtree(self.staging)
		self.assertFalse(os.path.exists(self.staging))

	def test_missing_guest_tools_installer(self):
		with self.assertRaises(PayloadError):
			stage_payload(self.staging, self.virtio_iso, self.virtio_iso, {})

	def test_iso_round_trip(self):
		stage_payload(self.staging, self.virtio_iso, self.guest_tools_iso, {"nvda": self.nvda})
		write_file(os.path.join(self.staging, "autounattend.xml"), b"<unattend/>")
		image = os.path.join(self.directory.name, "payload.iso")
		write_iso_image(self.staging, image)
		with open(image, "rb") as raw:
			raw.seek(ISO_PRIMARY_DESCRIPTOR_OFFSET)
			descriptor = raw.read(ISO_SECTOR_SIZE)
		self.assertEqual(descriptor[1:6], b"CD001")
		self.assertEqual(descriptor[40:72].rstrip(b"\x00 "), VOLUME_NAME.encode())
		with mounted(image) as mount_point:
			with open(os.path.join(mount_point, "autounattend.xml"), "rb") as answer_file:
				self.assertEqual(answer_file.read(), b"<unattend/>")
			with open(os.path.join(mount_point, "tools", "apps", "nvda", "nvda_2026.3.1.exe"), "rb") as nvda:
				self.assertEqual(nvda.read(), b"nvda")
			self.assertTrue(os.path.isdir(os.path.join(mount_point, WINPE_DRIVER_FOLDER, "NetKVM")))

	def test_iso_keeps_long_file_names(self):
		long_name = "Hide_duplicate_removable_drives_from_navigation_pane_of_File_Explorer.reg"
		write_file(os.path.join(self.staging, "tools", "apps", "debloat", "Regfiles", long_name), b"reg")
		image = os.path.join(self.directory.name, "payload.iso")
		write_iso_image(self.staging, image)
		with mounted(image) as mount_point:
			self.assertEqual(os.listdir(os.path.join(mount_point, "tools", "apps", "debloat", "Regfiles")), [long_name])

	def test_build_payload_iso(self):
		image = os.path.join(self.directory.name, "wnsetup.iso")
		build_payload_iso(image, UnattendOptions(username="carter"), self.virtio_iso, self.guest_tools_iso, {"nvda": self.nvda}, "nvda")
		with mounted(image) as mount_point:
			with open(os.path.join(mount_point, "autounattend.xml"), "rb") as answer_file:
				root = ET.fromstring(answer_file.read())
			self.assertTrue(os.path.exists(os.path.join(mount_point, "tools", "apps", "nvda", "nvda_2026.3.1.exe")))
		command_lines = [element.text for element in root.iter("{urn:schemas-microsoft-com:unattend}CommandLine")]
		self.assertTrue(any("utm-guest-tools-0.1.271.exe /S" in line for line in command_lines))
		self.assertTrue(any("apps\\nvda\\nvda_2026.3.1.exe --install-silent" in line for line in command_lines))
		self.assertTrue(any("nvda_nvda_v1" in line for line in command_lines))
		self.assertTrue(any("efi\\install-wn-acpi.ps1" in line for line in command_lines))
		self.assertTrue(any("efi\\install-wn-battery-notify.ps1" in line for line in command_lines))

	def test_build_payload_iso_without_battery(self):
		image = os.path.join(self.directory.name, "wnsetup.iso")
		build_payload_iso(image, UnattendOptions(username="carter"), self.virtio_iso, self.guest_tools_iso, {}, battery=False)
		with mounted(image) as mount_point:
			with open(os.path.join(mount_point, "autounattend.xml"), "rb") as answer_file:
				root = ET.fromstring(answer_file.read())
			self.assertFalse(os.path.exists(os.path.join(mount_point, "efi")))
		command_lines = [element.text for element in root.iter("{urn:schemas-microsoft-com:unattend}CommandLine")]
		self.assertFalse(any("install-wn-acpi" in line for line in command_lines))

	def test_build_payload_iso_with_num_lock_off(self):
		image = os.path.join(self.directory.name, "wnsetup.iso")
		build_payload_iso(image, UnattendOptions(username="carter", num_lock_off=True), self.virtio_iso, self.guest_tools_iso, {})
		with mounted(image) as mount_point:
			with open(os.path.join(mount_point, "autounattend.xml"), "rb") as answer_file:
				root = ET.fromstring(answer_file.read())
		command_lines = [element.text for element in root.iter("{urn:schemas-microsoft-com:unattend}CommandLine")]
		self.assertTrue(any("HKCU\\Control Panel\\Keyboard" in line for line in command_lines))

	def test_build_payload_iso_without_apps(self):
		image = os.path.join(self.directory.name, "wnsetup.iso")
		build_payload_iso(image, UnattendOptions(username="carter"), self.virtio_iso, self.guest_tools_iso, {})
		with mounted(image) as mount_point:
			self.assertEqual(sorted(os.listdir(os.path.join(mount_point, "tools"))), ["hide-mic-speaker.ps1", "utm-guest-tools-0.1.271.exe"])

	def test_zip_app_is_extracted(self):
		stage_payload(self.staging, self.virtio_iso, self.guest_tools_iso, {"notepad2": self.notepad2_zip})
		folder = os.path.join(self.staging, "tools", "apps", "notepad2")
		self.assertEqual(sorted(os.listdir(folder)), ["Notepad2.exe", "Notepad2.ini"])
		with open(os.path.join(folder, "Notepad2.exe"), "rb") as program:
			self.assertEqual(program.read(), b"notepad2")

	def test_guest_script_is_copied_and_stays_in_the_repo(self):
		script = GuestScript("install-store.ps1").path
		stage_payload(self.staging, self.virtio_iso, self.guest_tools_iso, {"store": script})
		staged = os.path.join(self.staging, "tools", "apps", "store", "install-store.ps1")
		with open(staged, "rb") as copy, open(script, "rb") as source:
			self.assertEqual(copy.read(), source.read())

	def test_zip_with_an_upper_case_suffix_is_extracted(self):
		upper_zip = os.path.join(self.directory.name, "Tool.ZIP")
		with zipfile.ZipFile(upper_zip, "w") as archive:
			archive.writestr("tool.exe", b"tool")
		stage_payload(self.staging, self.virtio_iso, self.guest_tools_iso, {"tool": upper_zip})
		self.assertEqual(os.listdir(os.path.join(self.staging, "tools", "apps", "tool")), ["tool.exe"])

	def test_zip_with_windows_separators_and_a_top_folder_is_flattened(self):
		debloat_zip = os.path.join(self.directory.name, "Win11Debloat.zip")
		with zipfile.ZipFile(debloat_zip, "w") as archive:
			archive.writestr("Win11Debloat-2026.10.30\\Assets\\", b"")
			archive.writestr("Win11Debloat-2026.10.30\\Win11Debloat.ps1", b"script")
			archive.writestr("Win11Debloat-2026.10.30\\Config\\Apps.json", b"{}")
		stage_payload(self.staging, self.virtio_iso, self.guest_tools_iso, {"debloat": debloat_zip})
		folder = os.path.join(self.staging, "tools", "apps", "debloat")
		with open(os.path.join(folder, "Win11Debloat.ps1"), "rb") as script:
			self.assertEqual(script.read(), b"script")
		self.assertTrue(os.path.exists(os.path.join(folder, "Config", "Apps.json")))

	def test_zip_with_a_path_outside_its_folder_is_refused(self):
		bad_zip = os.path.join(self.directory.name, "bad.zip")
		with zipfile.ZipFile(bad_zip, "w") as archive:
			archive.writestr("..\\evil.exe", b"evil")
		with self.assertRaises(PayloadError):
			stage_payload(self.staging, self.virtio_iso, self.guest_tools_iso, {"bad": bad_zip})

	def test_other_app_is_cloned(self):
		with mock.patch("wn.payload.clone_file", wraps=clone_file) as clone:
			stage_payload(self.staging, self.virtio_iso, self.guest_tools_iso, {"nvda": self.nvda})
		destination = os.path.join(self.staging, "tools", "apps", "nvda", "nvda_2026.3.1.exe")
		clone.assert_called_once_with(self.nvda, destination)
		with open(destination, "rb") as installer:
			self.assertEqual(installer.read(), b"nvda")

	def test_refuses_existing_image(self):
		image = os.path.join(self.directory.name, "payload.iso")
		write_file(image)
		os.makedirs(self.staging)
		with self.assertRaises(PayloadError):
			write_iso_image(self.staging, image)


if __name__ == "__main__":
	unittest.main()
