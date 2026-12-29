"""Install or update UTM, the app that runs the VM."""

import os
import plistlib
import subprocess
import tempfile

from wn.downloads import BYTES_PER_MB, fetch_utm, latest_utm
from wn.errors import WnError
from wn.setup import UTM_APP_PATH, open_utm, quit_utm

MINIMUM_VERSION = "5.0.8"
UTM_URL = "https://mac.getutm.app"
SIGNATURE_REQUIREMENT = "=notarized and certificate leaf[subject.OU] = WDNLXAD4W8"


def installed_version():
	try:
		with open(os.path.join(UTM_APP_PATH, "Contents", "Info.plist"), "rb") as plist:
			return plistlib.load(plist)["CFBundleShortVersionString"]
	except FileNotFoundError:
		return None


def _version_numbers(version):
	return [int(part) for part in version.split(".")]


def require_utm(output, ask, check_no_running_vms):
	"""Make sure that a UTM version that wn supports is installed. ``ask`` asks a yes or no question, or is None when nobody can answer. Raise WnError when UTM stays missing or too old."""
	version = installed_version()
	if version is not None and _version_numbers(version) >= _version_numbers(MINIMUM_VERSION):
		return
	problem = "UTM is not installed" if version is None else "UTM {} is too old. wn needs UTM {} or later".format(version, MINIMUM_VERSION)
	if os.path.exists(os.path.join(UTM_APP_PATH, "Contents", "_MASReceipt")):
		raise WnError("{}. Update UTM in the App Store".format(problem))
	if not os.access(os.path.dirname(UTM_APP_PATH), os.W_OK):
		raise WnError("{}. Your Mac account cannot add apps. Ask an administrator to install UTM from {}".format(problem, UTM_URL))
	manual = WnError("{}. Get UTM from {} and put it in /Applications".format(problem, UTM_URL))
	if ask is None:
		raise manual
	if version is not None:
		check_no_running_vms()
	new_version, size, source = latest_utm()
	output.write("{}. UTM is the free app that runs the Windows VM.\n".format(problem))
	if not ask("Download UTM {} ({} MB) from its official GitHub page and install it in /Applications?".format(new_version, size // BYTES_PER_MB)):
		raise manual
	with tempfile.TemporaryDirectory(prefix="wn-utm-") as directory:
		_install(fetch_utm(directory, source, output), os.path.join(directory, "mount"), replace=version is not None)
	output.write("Installed UTM {}\n".format(new_version))
	open_utm()


def _run(*command):
	result = subprocess.run(command, capture_output=True, text=True)
	if result.returncode != 0:
		raise WnError("cannot install UTM. {} failed: {}".format(command[0], result.stderr.strip()))


def _install(image, mount, replace):
	_run("hdiutil", "attach", "-nobrowse", "-readonly", "-mountpoint", mount, image)
	try:
		app = os.path.join(mount, "UTM.app")
		_run("codesign", "--verify", "--strict", "--deep", "-R", SIGNATURE_REQUIREMENT, app)
		with tempfile.TemporaryDirectory(dir=os.path.dirname(UTM_APP_PATH), prefix=".wn-utm-") as staging:
			staged_app = os.path.join(staging, "UTM.app")
			_run("ditto", app, staged_app)
			if replace:
				quit_utm()
				try:
					_run("trash", UTM_APP_PATH)
				except WnError:
					open_utm()
					raise
			os.rename(staged_app, UTM_APP_PATH)
	finally:
		subprocess.run(["hdiutil", "detach", mount], capture_output=True)
