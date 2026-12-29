import io
import os
import plistlib
import shutil
import subprocess
import tempfile
import unittest
from unittest import mock

from wn.errors import WnError
from wn.utm_app import require_utm


class RequireUTMTests(unittest.TestCase):
	def setUp(self):
		directory = tempfile.TemporaryDirectory()
		self.addCleanup(directory.cleanup)
		self.app = os.path.join(directory.name, "UTM.app")
		self.output = io.StringIO()
		self.commands = []
		self.failing_tool = None
		self.check_vms = mock.Mock()
		self.ask = mock.Mock(return_value=True)
		for target, replacement in (
			("wn.utm_app.UTM_APP_PATH", self.app),
			("wn.utm_app.latest_utm", lambda: ("5.0.9-2", 304699821, "source")),
			("wn.utm_app.subprocess.run", self.run_tool),
		):
			self.patch(target, replacement)
		self.fetch = self.patch("wn.utm_app.fetch_utm", mock.Mock(return_value="UTM.dmg"))
		self.quit = self.patch("wn.utm_app.quit_utm", mock.Mock())
		self.open = self.patch("wn.utm_app.open_utm", mock.Mock())

	def patch(self, target, replacement):
		patcher = mock.patch(target, replacement)
		self.addCleanup(patcher.stop)
		return patcher.start()

	def run_tool(self, command, **_):
		self.commands.append(command[0])
		if command[0] == "ditto":
			os.makedirs(command[2])
		if command[0] == "trash" and self.failing_tool != "trash":
			shutil.rmtree(command[1])
		return subprocess.CompletedProcess(command, int(command[0] == self.failing_tool), "", "it broke\n")

	def install(self, version, app_store=False):
		os.makedirs(os.path.join(self.app, "Contents", "_MASReceipt") if app_store else os.path.join(self.app, "Contents"))
		with open(os.path.join(self.app, "Contents", "Info.plist"), "wb") as plist:
			plistlib.dump({"CFBundleShortVersionString": version}, plist)

	def require(self, ask="ask"):
		require_utm(self.output, self.ask if ask == "ask" else ask, self.check_vms)

	def assert_refused(self, message, ask="ask"):
		with self.assertRaises(WnError) as context:
			self.require(ask)
		self.assertEqual(str(context.exception), message)
		self.fetch.assert_not_called()
		self.assertEqual(self.commands, [])

	def test_supported_versions_need_nothing(self):
		for version in ("5.0.8", "5.0.10", "5.1", "6.0.0"):
			with self.subTest(version=version), mock.patch("wn.utm_app.installed_version", return_value=version):
				self.require(None)
		self.assertEqual(self.output.getvalue(), "")

	def test_installs_a_missing_utm(self):
		self.require()
		self.ask.assert_called_once_with("Download UTM 5.0.9-2 (304 MB) from its official GitHub page and install it in /Applications?")
		self.assertEqual(self.commands, ["hdiutil", "codesign", "ditto", "hdiutil"])
		self.assertEqual(self.output.getvalue(), "UTM is not installed. UTM is the free app that runs the Windows VM.\nInstalled UTM 5.0.9-2\n")
		self.open.assert_called_once_with()
		self.check_vms.assert_not_called()

	def test_replaces_an_old_utm(self):
		self.install("5.0.7")
		self.require()
		self.assertEqual(self.commands, ["hdiutil", "codesign", "ditto", "trash", "hdiutil"])
		self.check_vms.assert_called_once_with()
		self.quit.assert_called_once_with()

	def test_running_vm_stops_the_update_before_the_question(self):
		self.install("5.0.7")
		self.check_vms.side_effect = WnError("a VM is running")
		self.assert_refused("a VM is running")
		self.ask.assert_not_called()

	def test_no_and_nobody_to_ask_show_the_link(self):
		self.ask.return_value = False
		for ask in ("ask", None):
			with self.subTest(ask=ask):
				self.assert_refused("UTM is not installed. Get UTM from https://mac.getutm.app and put it in /Applications", ask)

	def test_app_store_copy_is_left_alone(self):
		self.install("5.0.7", app_store=True)
		self.assert_refused("UTM 5.0.7 is too old. wn needs UTM 5.0.8 or later. Update UTM in the App Store")

	def test_account_that_cannot_add_apps(self):
		with mock.patch("wn.utm_app.os.access", return_value=False):
			self.assert_refused("UTM is not installed. Your Mac account cannot add apps. Ask an administrator to install UTM from https://mac.getutm.app")

	def test_bad_signature_keeps_the_old_utm(self):
		self.install("5.0.7")
		self.failing_tool = "codesign"
		with self.assertRaisesRegex(WnError, "cannot install UTM. codesign failed: it broke"):
			self.require()
		self.assertEqual(self.commands, ["hdiutil", "codesign", "hdiutil"])
		self.assertTrue(os.path.exists(self.app))

	def test_failed_copy_leaves_no_partial_app(self):
		self.failing_tool = "ditto"
		with self.assertRaisesRegex(WnError, "ditto failed"):
			self.require()
		self.assertFalse(os.path.exists(self.app))

	def test_failed_copy_keeps_the_old_utm(self):
		self.install("5.0.7")
		self.failing_tool = "ditto"
		with self.assertRaisesRegex(WnError, "ditto failed"):
			self.require()
		self.assertEqual(self.commands, ["hdiutil", "codesign", "ditto", "hdiutil"])
		self.assertTrue(os.path.exists(os.path.join(self.app, "Contents", "Info.plist")))
		self.assertEqual(os.listdir(os.path.dirname(self.app)), ["UTM.app"])
		self.quit.assert_not_called()

	def test_failed_trash_keeps_the_old_utm_and_opens_it_again(self):
		self.install("5.0.7")
		self.failing_tool = "trash"
		with self.assertRaisesRegex(WnError, "trash failed"):
			self.require()
		self.assertTrue(os.path.exists(os.path.join(self.app, "Contents", "Info.plist")))
		self.assertEqual(os.listdir(os.path.dirname(self.app)), ["UTM.app"])
		self.quit.assert_called_once_with()
		self.open.assert_called_once_with()
