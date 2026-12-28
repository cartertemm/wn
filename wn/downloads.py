"""Fetch and verify the files a Windows 11 ARM64 UTM VM install needs."""

import dataclasses
import hashlib
import http.client
import json
import os
import re
import time
import urllib.error
import urllib.parse
import urllib.request
import uuid
import zipfile
from typing import Dict, Mapping, Optional, Tuple

from wn.errors import WnError
from wn.progress import FULL_PERCENT, Progress

DEFAULT_DOWNLOADS_DIR = os.path.join("~", "Library", "Application Support", "wn", "downloads")
GUEST_DIRECTORY = os.path.join(os.path.dirname(os.path.abspath(__file__)), "guest")
CACHE_FILE_NAME = "verified.json"
PART_SUFFIX = ".part"
USER_AGENT = "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/140.0.0.0 Safari/537.36"
REQUEST_TIMEOUT_SECONDS = 60
CHUNK_SIZE = 1024 * 1024
BYTES_PER_MB = 1000 ** 2
BYTES_PER_GB = 1000 ** 3
MAXIMUM_REDIRECTS = 10
REDIRECT_CODES = (301, 302, 303, 307, 308)
SHA256_PATTERN = re.compile(r"^[0-9a-fA-F]{64}$")

WINDOWS_LABEL = "Windows ISO"
VIRTIO_LABEL = "VirtIO drivers ISO"
GUEST_TOOLS_LABEL = "UTM guest tools ISO"
WINDOWS_ROLE = "windows_iso"
VIRTIO_ROLE = "virtio_iso"
GUEST_TOOLS_ROLE = "guest_tools_iso"
APP_ROLE = "app_{}"

# The Microsoft flow follows Fido (https://github.com/pbatard/Fido), which documents these endpoints and ids.
WINDOWS_PAGE_URL = "https://www.microsoft.com/en-us/software-download/windows11arm64"
WINDOWS_REFERER = "https://www.microsoft.com/software-download/windows11"
MICROSOFT_TAGS_URL = "https://vlscppe.microsoft.com/tags"
MICROSOFT_MDT_URL = "https://ov-df.microsoft.com/mdt.js"
MICROSOFT_FINGERPRINT_URL = "https://ov-df.microsoft.com/"
MICROSOFT_SKU_URL = "https://www.microsoft.com/software-download-connector/api/getskuinformationbyproductedition"
MICROSOFT_LINKS_URL = "https://www.microsoft.com/software-download-connector/api/GetProductDownloadLinksBySku"
MICROSOFT_ORG_ID = "y6jn8c31"
MICROSOFT_PROFILE_ID = "606624d44113"
MICROSOFT_INSTANCE_ID = "560dc9f3-1aa5-4a2f-b63c-9e18f8d0e175"
MICROSOFT_PAGE_ID = "si"
MICROSOFT_LOCALE = "en-US"
MICROSOFT_UNDEFINED = "undefined"
ENGLISH_UNITED_STATES_LANGUAGE = "English"
ENGLISH_HASH_ROW_PATTERN = re.compile(r"^english (64-bit|arm64)$")
ARM64_DOWNLOAD_TYPE = 2
MICROSOFT_BAN_ERROR_TYPE = 9
MICROSOFT_BAN_MARKERS = ("715-123130", "unable to complete your request", "sentinel")
MICROSOFT_BAN_MESSAGE = (
	"Microsoft refused the Windows download request ({}). "
	"Microsoft blocks an IP address for a while after too many ISO download requests or when it is in a sanctioned region "
	"(message code 715-123130). Try again later or from another network."
)

GITHUB_API_HEADERS = {"Accept": "application/vnd.github+json"}
GITHUB_RELEASE_BY_TAG_URL = "https://api.github.com/repos/{owner}/{repo}/releases/tags/{tag}"
GITHUB_RELEASE_DOWNLOAD_PATTERN = re.compile(r"^https://github\.com/([^/]+)/([^/]+)/releases/download/([^/]+)/([^/?#]+)$")
GITHUB_DIGEST_PREFIX = "sha256:"
GITHUB_LATEST_RELEASE_URL = "https://api.github.com/repos/{owner}/{repo}/releases/latest"
WINGET_CONTENTS_URL = "https://api.github.com/repos/microsoft/winget-pkgs/contents/{folder}"
WINGET_MANIFEST_URL = "https://raw.githubusercontent.com/microsoft/winget-pkgs/master/{folder}/{version}/{package_id}.installer.yaml"
WINGET_VERSION_PATTERN = re.compile(r"^[0-9]+(?:\.[0-9]+)*$")
WINGET_KEY_PATTERN = re.compile(r"^\s*(?:-\s+)?(Architecture|InstallerUrl|InstallerSha256):\s*(\S+)\s*$")
WINGET_ARCHITECTURE = "arm64"
WINGET_INSTALLERS_KEY = "Installers:"
VIRTIO_RELEASE_API_URL = "https://api.github.com/repos/qemus/virtiso-arm/releases/latest"
VIRTIO_VERSIONED_ISO_PATTERN = re.compile(r"^virtio-win-[0-9.]+\.iso$")
ISO_SUFFIX = ".iso"
GUEST_TOOLS_LATEST_URL = "https://getutm.app/downloads/utm-guest-tools-latest.iso"
NVDA_DOWNLOAD_PAGE_URL = "https://www.nvaccess.org/download/"
NVDA_VERSION_PATTERN = re.compile(r"releases/([0-9]+(?:\.[0-9]+)+)/nvda_\1\.exe")
NVDA_INSTALLER_URL = "https://download.nvaccess.org/releases/{version}/nvda_{version}.exe"
NVDA_INSTALLER_NAME = "nvda_{version}.exe"
NVDA_GITHUB_OWNER = "nvaccess"
NVDA_GITHUB_REPO = "nvda"
NVDA_RELEASE_TAG = "release-{version}"
NVDA_RELEASE_NOTES_HASH_PATTERN = re.compile(r"SHA256 sum:\s*`?([0-9a-fA-F]{64})")


@dataclasses.dataclass(frozen=True)
class Downloads:
	windows_iso: str
	virtio_iso: str
	guest_tools_iso: str
	apps: Dict[str, str]


class DownloadError(WnError):
	"""Raised when a file cannot be looked up, downloaded, or verified."""


class DiskWriteError(DownloadError):
	"""Raised when a download cannot be written to disk. Another mirror would fail the same way."""


@dataclasses.dataclass(frozen=True)
class _Source:
	url: str
	file_name: str
	sha256: str
	size: Optional[int] = None
	headers: Mapping[str, str] = dataclasses.field(default_factory=dict)


@dataclasses.dataclass(frozen=True)
class PinnedIso:
	"""A Windows ISO that Microsoft does not offer for download, fetched from mirrors and checked against a pinned SHA256 and size."""
	role: str
	urls: Tuple[str, ...]
	file_name: str
	sha256: str
	size: int


IOT_ENTERPRISE_LTSC_ISO = PinnedIso(
	role="windows_iot_enterprise_ltsc_2024_iso",
	urls=(
		"https://archive.org/download/windows-11-enterprise-ltsc-24h2-arm64-ingles/en-us_windows_11_iot_enterprise_ltsc_2024_arm64_dvd_ec517836.iso",
		"https://archive.org/download/windows-10-enterprise-ltsc-full-collection/en-us_windows_11_iot_enterprise_ltsc_2024_arm64_dvd_ec517836.iso",
	),
	file_name="en-us_windows_11_iot_enterprise_ltsc_2024_arm64_dvd_ec517836.iso",
	sha256="f8f068cdc90c894a55d8c8530db7c193234ba57bb11d33b71383839ac41246b4",
	size=5121449984,
)


RCLONE_MAC_LABEL = "rclone for macOS"
RCLONE_WINDOWS_LABEL = "rclone for Windows"
WINFSP_LABEL = "WinFsp installer"
RCLONE_MAC_ROLE = "rclone_mac_zip"
RCLONE_WINDOWS_ROLE = "rclone_windows_zip"
WINFSP_ROLE = "winfsp_msi"
RCLONE_MAC_SOURCE = _Source(
	"https://downloads.rclone.org/v1.76.0/rclone-v1.76.0-osx-arm64.zip",
	"rclone-v1.76.0-osx-arm64.zip",
	"e72dc90b70f4947a7b72b61bde4a4fbba5777b2874fb448951ffdde67ebd0ab7",
)
RCLONE_WINDOWS_SOURCE = _Source(
	"https://downloads.rclone.org/v1.76.0/rclone-v1.76.0-windows-arm64.zip",
	"rclone-v1.76.0-windows-arm64.zip",
	"c406c8a69a5a408e50624aa990fbb0a6266b3a4e83782a94de3cb96f50f86f10",
)
WINFSP_SOURCE = _Source(
	"https://github.com/winfsp/winfsp/releases/download/v2.1/winfsp-2.1.25156.msi",
	"winfsp-2.1.25156.msi",
	"073a70e00f77423e34bed98b86e600def93393ba5822204fac57a29324db9f7a",
)


@dataclasses.dataclass(frozen=True)
class ZipMember:
	name: str
	sha256: str


RCLONE_MAC_BINARY = ZipMember("rclone-v1.76.0-osx-arm64/rclone", "da7c43d491e41966f4af7f5f4ac34f7dac2c8866e3675393ef0316ebc57ccd42")
RCLONE_WINDOWS_BINARY = ZipMember("rclone-v1.76.0-windows-arm64/rclone.exe", "666b57912d75ecc67b38960c4e28448e94b61d7977f5f709e25c0c7a3c6d7fcd")


@dataclasses.dataclass(frozen=True)
class ShareTools:
	rclone_mac_zip: str
	rclone_windows_zip: str
	winfsp_msi: str


def parse_product_edition_id(page_html):
	"""Return the product edition id from the ARM64 download page's edition picker."""
	options = re.findall(r'<option value="([0-9]+)"[^>]*>([^<]*)', page_html)
	for edition_id, text in options:
		if "arm64" in text.lower():
			return edition_id
	if options:
		return options[0][0]
	raise DownloadError("cannot find the Windows 11 ARM64 edition on {}".format(WINDOWS_PAGE_URL))


def parse_windows_english_hash(page_html):
	"""Return the lowercase SHA256 that the download page publishes for English (United States)."""
	for row in re.findall(r"<tr[^>]*>(.*?)</tr>", page_html, re.DOTALL):
		cells = [re.sub(r"<[^>]+>", "", cell) for cell in re.findall(r"<td[^>]*>(.*?)</td>", row, re.DOTALL)]
		if len(cells) != 2:
			continue
		language = " ".join(cells[0].split()).lower()
		sha256 = cells[1].strip()
		if ENGLISH_HASH_ROW_PATTERN.match(language) and SHA256_PATTERN.match(sha256):
			return sha256.lower()
	raise DownloadError("cannot find the English 64-bit SHA256 on {}".format(WINDOWS_PAGE_URL))


def _microsoft_errors(response):
	return response.get("Errors") or (response.get("ValidationContainer") or {}).get("Errors") or []


def _is_microsoft_ban(text):
	return any(marker in text.lower() for marker in MICROSOFT_BAN_MARKERS)


def _raise_microsoft_errors(response, ban_error_types=()):
	errors = _microsoft_errors(response)
	if not errors:
		return
	first = errors[0]
	description = "{}: {}".format(first.get("Key", "error"), first.get("Value", ""))
	if first.get("Type") in ban_error_types or _is_microsoft_ban(description):
		raise DownloadError(MICROSOFT_BAN_MESSAGE.format(description))
	raise DownloadError("Microsoft answered with an error: {}".format(description))


def pick_english_sku(sku_response):
	"""Return the SKU id for English (United States) from a getskuinformationbyproductedition answer."""
	_raise_microsoft_errors(sku_response)
	for sku in sku_response.get("Skus") or []:
		if sku.get("Language") == ENGLISH_UNITED_STATES_LANGUAGE:
			return sku["Id"]
	raise DownloadError("Microsoft did not offer an English (United States) Windows 11 ARM64 ISO")


def pick_arm64_link(links_response):
	"""Return the ARM64 ISO link from a GetProductDownloadLinksBySku answer."""
	_raise_microsoft_errors(links_response, ban_error_types=(MICROSOFT_BAN_ERROR_TYPE,))
	for option in links_response.get("ProductDownloadOptions") or []:
		if option.get("DownloadType") == ARM64_DOWNLOAD_TYPE and option.get("Uri"):
			return option["Uri"]
	raise DownloadError("Microsoft did not offer an ARM64 download link")


def parse_github_digest(asset):
	"""Return the lowercase SHA256 from a GitHub release asset's ``digest`` field."""
	digest = asset.get("digest") or ""
	sha256 = digest[len(GITHUB_DIGEST_PREFIX):]
	if not digest.startswith(GITHUB_DIGEST_PREFIX) or not SHA256_PATTERN.match(sha256):
		raise DownloadError("GitHub has no SHA256 digest for {}".format(asset.get("name")))
	return sha256.lower()


def parse_nvda_version(page_html):
	"""Return the stable NVDA version linked from the NV Access download page."""
	match = NVDA_VERSION_PATTERN.search(page_html)
	if match is None:
		raise DownloadError("cannot find the NVDA version on {}".format(NVDA_DOWNLOAD_PAGE_URL))
	return match.group(1)


def _safe_file_name(name):
	file_name = urllib.parse.unquote(name)
	if file_name in ("", ".", "..") or "/" in file_name or "\\" in file_name:
		raise DownloadError("refusing unsafe file name {!r}".format(name))
	return file_name


def _url_file_name(url):
	return _safe_file_name(urllib.parse.urlsplit(url).path.split("/")[-1])


def _show_progress(progress, done_bytes, total_bytes):
	if not total_bytes:
		progress.update(None, "{:.1f} MB".format(done_bytes / BYTES_PER_MB))
		return
	unit_name, unit_bytes = ("GB", BYTES_PER_GB) if total_bytes >= BYTES_PER_GB else ("MB", BYTES_PER_MB)
	progress.update(done_bytes * FULL_PERCENT // total_bytes, "{:.1f} of {:.1f} {}".format(done_bytes / unit_bytes, total_bytes / unit_bytes, unit_name))


class _NoRedirectHandler(urllib.request.HTTPRedirectHandler):
	def redirect_request(self, request, response, code, message, headers, new_url):
		return None


def _default_opener():
	return urllib.request.build_opener(_NoRedirectHandler())


class _Http:
	"""Send requests with a browser User-Agent and follow redirects by hand so they stay visible."""

	def __init__(self, opener):
		self._open = opener.open if hasattr(opener, "open") else opener

	def _send(self, url, headers):
		request = urllib.request.Request(url, headers=dict(headers or {}, **{"User-Agent": USER_AGENT}))
		try:
			return self._open(request, timeout=REQUEST_TIMEOUT_SECONDS)
		except urllib.error.HTTPError as error:
			if error.code in REDIRECT_CODES:
				return error
			error.close()
			raise DownloadError("{} answered HTTP {} {}".format(url, error.code, error.reason)) from None
		except (urllib.error.URLError, OSError, http.client.HTTPException) as error:
			raise DownloadError("cannot reach {}: {}".format(url, getattr(error, "reason", error))) from None

	def first_redirect(self, url):
		response = self._send(url, None)
		with response:
			if response.getcode() in REDIRECT_CODES:
				return urllib.parse.urljoin(url, response.headers["Location"])
			return response.geturl()

	def open(self, url, headers=None):
		for _ in range(MAXIMUM_REDIRECTS):
			response = self._send(url, headers)
			if response.getcode() not in REDIRECT_CODES:
				return response
			response.close()
			url = urllib.parse.urljoin(url, response.headers["Location"])
		raise DownloadError("too many redirects for {}".format(url))

	def read(self, url, headers=None):
		with self.open(url, headers) as response:
			try:
				return response.read()
			except (OSError, http.client.HTTPException) as error:
				raise DownloadError("cannot read {}: {}".format(url, error)) from None

	def read_json(self, url, headers=None):
		body = self.read(url, headers)
		try:
			return json.loads(body.decode("utf-8"))
		except ValueError:
			raise DownloadError("{} did not answer with JSON".format(url)) from None


def _with_query(url, parameters):
	return url + "?" + urllib.parse.urlencode(parameters)


def _read_microsoft_json(http, url, headers=None):
	body = http.read(url, headers).decode("utf-8", "replace")
	try:
		return json.loads(body)
	except ValueError:
		if _is_microsoft_ban(body):
			raise DownloadError(MICROSOFT_BAN_MESSAGE.format("unable to complete your request")) from None
		raise DownloadError("Microsoft answered {} with something other than JSON".format(url)) from None


def _register_microsoft_session(http, session_id):
	http.read(_with_query(MICROSOFT_TAGS_URL, {"org_id": MICROSOFT_ORG_ID, "session_id": session_id}))
	script = http.read(_with_query(MICROSOFT_MDT_URL, {"instanceId": MICROSOFT_INSTANCE_ID, "PageId": MICROSOFT_PAGE_ID, "session_id": session_id})).decode("utf-8", "replace")
	w_match = re.search(r"[?&]w=([A-F0-9]+)", script)
	rticks_match = re.search(r'rticks="\+?([0-9]+)', script)
	if w_match is None or rticks_match is None:
		raise DownloadError("cannot read Microsoft's download session script from {}".format(MICROSOFT_MDT_URL))
	http.read(_with_query(MICROSOFT_FINGERPRINT_URL, {
		"session_id": session_id,
		"CustomerId": MICROSOFT_INSTANCE_ID,
		"PageId": MICROSOFT_PAGE_ID,
		"w": w_match.group(1),
		"mdt": int(time.time() * 1000),
		"rticks": rticks_match.group(1),
	}))


def _windows_page(http):
	"""Return the ARM64 product edition id and the published English SHA256."""
	page = http.read(WINDOWS_PAGE_URL).decode("utf-8", "replace")
	return parse_product_edition_id(page), parse_windows_english_hash(page)


def _windows_source(http, edition_id, sha256):
	session_id = str(uuid.uuid4())
	_register_microsoft_session(http, session_id)
	sku_id = pick_english_sku(_read_microsoft_json(http, _with_query(MICROSOFT_SKU_URL, {
		"profile": MICROSOFT_PROFILE_ID,
		"productEditionId": edition_id,
		"SKU": MICROSOFT_UNDEFINED,
		"friendlyFileName": MICROSOFT_UNDEFINED,
		"Locale": MICROSOFT_LOCALE,
		"sessionID": session_id,
	})))
	link = pick_arm64_link(_read_microsoft_json(http, _with_query(MICROSOFT_LINKS_URL, {
		"profile": MICROSOFT_PROFILE_ID,
		"productEditionId": MICROSOFT_UNDEFINED,
		"SKU": sku_id,
		"friendlyFileName": MICROSOFT_UNDEFINED,
		"Locale": MICROSOFT_LOCALE,
		"sessionID": session_id,
	}), {"Referer": WINDOWS_REFERER}))
	return _Source(link, _url_file_name(link), sha256)


def _github_asset_source(asset):
	return _Source(asset["browser_download_url"], _safe_file_name(asset["name"]), parse_github_digest(asset))


def _release_asset(release, name):
	for asset in release.get("assets") or []:
		if asset.get("name") == name:
			return asset
	raise DownloadError("release {} has no asset named {}".format(release.get("tag_name"), name))


def _virtio_source(http):
	release = http.read_json(VIRTIO_RELEASE_API_URL, GITHUB_API_HEADERS)
	isos = [asset for asset in release.get("assets") or [] if asset.get("name", "").endswith(ISO_SUFFIX)]
	versioned = [asset for asset in isos if VIRTIO_VERSIONED_ISO_PATTERN.match(asset["name"])]
	if not isos:
		raise DownloadError("virtio-win release {} has no ISO".format(release.get("tag_name")))
	return _github_asset_source((versioned or isos)[0])


def _guest_tools_source(http):
	asset_url = http.first_redirect(GUEST_TOOLS_LATEST_URL)
	match = GITHUB_RELEASE_DOWNLOAD_PATTERN.match(asset_url)
	if match is None:
		raise DownloadError("{} no longer points to a GitHub release ({})".format(GUEST_TOOLS_LATEST_URL, asset_url))
	owner, repo, tag, name = match.groups()
	release = http.read_json(GITHUB_RELEASE_BY_TAG_URL.format(owner=owner, repo=repo, tag=tag), GITHUB_API_HEADERS)
	asset = _release_asset(release, urllib.parse.unquote(name))
	return _Source(asset_url, _safe_file_name(asset["name"]), parse_github_digest(asset))


def _nvda_source(http):
	"""Expected hash: the "SHA256 sum" NV Access writes in the GitHub release notes, cross-checked with GitHub's asset digest."""
	version = parse_nvda_version(http.read(NVDA_DOWNLOAD_PAGE_URL).decode("utf-8", "replace"))
	file_name = NVDA_INSTALLER_NAME.format(version=version)
	release_url = GITHUB_RELEASE_BY_TAG_URL.format(owner=NVDA_GITHUB_OWNER, repo=NVDA_GITHUB_REPO, tag=NVDA_RELEASE_TAG.format(version=version))
	release = http.read_json(release_url, GITHUB_API_HEADERS)
	notes_match = NVDA_RELEASE_NOTES_HASH_PATTERN.search(release.get("body") or "")
	asset_sha256 = parse_github_digest(_release_asset(release, file_name))
	if notes_match and notes_match.group(1).lower() != asset_sha256:
		raise DownloadError("NVDA {} release notes give SHA256 {} but GitHub's asset digest is {}".format(version, notes_match.group(1).lower(), asset_sha256))
	return _Source(NVDA_INSTALLER_URL.format(version=version), file_name, asset_sha256)


@dataclasses.dataclass(frozen=True)
class NvdaRelease:
	"""The stable NVDA installer from NV Access."""

	def resolve(self, http):
		return _nvda_source(http)


@dataclasses.dataclass(frozen=True)
class GitHubAsset:
	"""The asset named ``asset`` in the latest release of ``owner/repo``, checked against GitHub's digest."""
	owner: str
	repo: str
	asset: str

	def resolve(self, http):
		release = http.read_json(GITHUB_LATEST_RELEASE_URL.format(owner=self.owner, repo=self.repo), GITHUB_API_HEADERS)
		return _github_asset_source(_release_asset(release, self.asset))


def _winget_folder(package_id):
	return "manifests/{}/{}".format(package_id[0].lower(), package_id.replace(".", "/"))


def _latest_winget_version(listing, package_id):
	versions = [entry.get("name", "") for entry in listing if WINGET_VERSION_PATTERN.match(entry.get("name", ""))]
	if not versions:
		raise DownloadError("winget-pkgs lists no versions of {}".format(package_id))
	return max(versions, key=lambda version: tuple(int(part) for part in version.split(".")))


def _winget_installers(manifest):
	"""Return one dict per item of a winget manifest's ``Installers`` list, with the item's Architecture, InstallerUrl and InstallerSha256. It reads only those keys, because wn has no YAML library."""
	installers = []
	in_list = False
	item_indent = None
	for line in manifest.splitlines():
		text = line.lstrip()
		if not text or text.startswith("#"):
			continue
		indent = len(line) - len(text)
		if not in_list:
			in_list = indent == 0 and text.startswith(WINGET_INSTALLERS_KEY)
			continue
		if item_indent is None:
			item_indent = indent
		if indent == item_indent and text.startswith("-"):
			installers.append({})
		elif indent <= item_indent or not installers:
			break
		match = WINGET_KEY_PATTERN.match(line)
		if match is not None:
			key, value = match.groups()
			installers[-1][key] = value.strip("'\"")
	return installers


def _winget_installer(manifest, package_id):
	"""Return the arm64 installer URL and lowercase SHA256 from a winget installer manifest."""
	installer = next((item for item in _winget_installers(manifest) if item.get("Architecture") == WINGET_ARCHITECTURE), {})
	url = installer.get("InstallerUrl")
	sha256 = installer.get("InstallerSha256", "")
	if url is None or not SHA256_PATTERN.match(sha256):
		raise DownloadError("the winget manifest of {} has no {} installer with a SHA256".format(package_id, WINGET_ARCHITECTURE))
	return url, sha256.lower()


@dataclasses.dataclass(frozen=True)
class WingetPackage:
	"""The arm64 installer of the newest version of a winget package, checked against the manifest's SHA256."""
	package_id: str

	def resolve(self, http):
		folder = _winget_folder(self.package_id)
		version = _latest_winget_version(http.read_json(WINGET_CONTENTS_URL.format(folder=folder), GITHUB_API_HEADERS), self.package_id)
		manifest = http.read(WINGET_MANIFEST_URL.format(folder=folder, version=version, package_id=self.package_id)).decode("utf-8", "replace")
		url, sha256 = _winget_installer(manifest, self.package_id)
		return _Source(url, _url_file_name(url), sha256)


@dataclasses.dataclass(frozen=True)
class Url:
	"""A fixed link checked against a fixed SHA256. ``headers`` are sent with the request."""
	url: str
	sha256: str
	headers: Mapping[str, str] = dataclasses.field(default_factory=dict)

	def resolve(self, http):
		return _Source(self.url, _url_file_name(self.url), self.sha256, headers=self.headers)


@dataclasses.dataclass(frozen=True)
class GuestScript:
	"""A script in ``wn/guest`` that installs an app. It ships with wn, so nothing is downloaded."""
	name: str

	@property
	def path(self):
		return os.path.join(GUEST_DIRECTORY, self.name)


def sha256_of_file(path):
	digest = hashlib.sha256()
	with open(path, "rb") as file:
		for chunk in iter(lambda: file.read(CHUNK_SIZE), b""):
			digest.update(chunk)
	return digest.hexdigest()


def _disk_write(label, path, operation, *arguments):
	try:
		return operation(*arguments)
	except OSError as error:
		raise DiskWriteError("{}: cannot write {}: {}".format(label, path, error.strerror)) from None


def _remove_if_present(path):
	try:
		os.remove(path)
	except FileNotFoundError:
		pass


def _load_cache(cache_path):
	try:
		with open(cache_path, encoding="utf-8") as file:
			cache = json.load(file)
	except (OSError, ValueError):
		return {}
	return cache if isinstance(cache, dict) else {}


def verified_roles(directory):
	"""Return the role that the verified cache records for each file name in ``directory``."""
	cache = _load_cache(os.path.join(directory, CACHE_FILE_NAME))
	return {name: entry.get("role") for name, entry in cache.items() if isinstance(entry, dict)}


class _Fetcher:
	def __init__(self, directory, http, report, output):
		self._directory = directory
		self._http = http
		self._report = report
		self._output = output
		self._cache_path = os.path.join(directory, CACHE_FILE_NAME)
		self._cache = _load_cache(self._cache_path)

	def _save_cache(self):
		temporary_path = self._cache_path + PART_SUFFIX
		with open(temporary_path, "w", encoding="utf-8") as file:
			json.dump(self._cache, file, indent="\t", sort_keys=True)
		os.replace(temporary_path, self._cache_path)

	def _record_verified(self, role, path, sha256):
		status = os.stat(path)
		self._cache[os.path.basename(path)] = {"role": role, "path": path, "size": status.st_size, "mtime_ns": status.st_mtime_ns, "sha256": sha256}
		self._save_cache()

	def _cached_sha256(self, path):
		entry = self._cache.get(os.path.basename(path))
		if not isinstance(entry, dict):
			return None
		try:
			status = os.stat(path)
		except OSError:
			return None
		if entry.get("size") == status.st_size and entry.get("mtime_ns") == status.st_mtime_ns:
			return entry.get("sha256")
		return None

	def cached_verified_path(self, role):
		paths = [os.path.join(self._directory, name) for name, entry in self._cache.items() if isinstance(entry, dict) and entry.get("role") == role]
		trusted = [path for path in paths if self._cached_sha256(path)]
		return max(trusted, key=os.path.getmtime) if trusted else None

	def _is_verified(self, role, label, path, sha256):
		if self._cached_sha256(path) == sha256:
			return True
		self._report("{}: checking the SHA256 of the existing {}".format(label, os.path.basename(path)))
		if sha256_of_file(path) != sha256:
			return False
		self._record_verified(role, path, sha256)
		return True

	def ensure(self, role, label, source):
		path = os.path.join(self._directory, source.file_name)
		if os.path.exists(path):
			if self._is_verified(role, label, path, source.sha256):
				self._report("{}: already downloaded and verified".format(label))
				return path
			self._report("{}: the existing {} does not match the published SHA256, downloading it again".format(label, source.file_name))
		self._download(label, source, path)
		self._record_verified(role, path, source.sha256)
		self._report("{}: downloaded and verified {}".format(label, source.file_name))
		return path

	def _download(self, label, source, path):
		part_path = path + PART_SUFFIX
		digest = hashlib.sha256()
		try:
			with self._http.open(source.url, source.headers) as response, _disk_write(label, part_path, open, part_path, "wb") as part_file:
				length = response.headers.get("Content-Length")
				total_bytes = int(length) if length and length.isdigit() else None
				done_bytes = 0
				with Progress(label, self._output, self._report) as progress:
					for chunk in iter(lambda: response.read(CHUNK_SIZE), b""):
						_disk_write(label, part_path, part_file.write, chunk)
						digest.update(chunk)
						done_bytes += len(chunk)
						_show_progress(progress, done_bytes, total_bytes)
				_disk_write(label, part_path, part_file.flush)
		except (OSError, http.client.HTTPException) as error:
			_remove_if_present(part_path)
			raise DownloadError("{}: download of {} failed: {}".format(label, source.file_name, error)) from None
		except BaseException:
			_remove_if_present(part_path)
			raise
		if source.size is not None and done_bytes != source.size:
			_remove_if_present(part_path)
			raise DownloadError("{}: the downloaded {} is {} bytes but the pinned size is {} bytes. The file was deleted.".format(label, source.file_name, done_bytes, source.size))
		actual = digest.hexdigest()
		if actual != source.sha256:
			_remove_if_present(part_path)
			raise DownloadError("{}: SHA256 of the downloaded {} is {} but the published SHA256 is {}. The file was deleted.".format(label, source.file_name, actual, source.sha256))
		os.replace(part_path, path)

	def windows_iso(self):
		try:
			edition_id, sha256 = _windows_page(self._http)
			cached_path = self.cached_verified_path(WINDOWS_ROLE)
			if cached_path is not None and self._cached_sha256(cached_path) == sha256:
				self._report("{}: already downloaded and verified".format(WINDOWS_LABEL))
				return cached_path
			source = _windows_source(self._http, edition_id, sha256)
		except DownloadError as error:
			cached_path = self.cached_verified_path(WINDOWS_ROLE)
			if cached_path is None:
				raise
			self._report("{}: could not check Microsoft ({}); using the previously verified {}".format(WINDOWS_LABEL, error, os.path.basename(cached_path)))
			return cached_path
		return self.ensure(WINDOWS_ROLE, WINDOWS_LABEL, source)

	def pinned_windows_iso(self, pinned_iso):
		urls = list(pinned_iso.urls)
		while True:
			source = _Source(urls.pop(0), pinned_iso.file_name, pinned_iso.sha256, pinned_iso.size)
			try:
				return self.ensure(pinned_iso.role, WINDOWS_LABEL, source)
			except DiskWriteError:
				raise
			except DownloadError as error:
				if not urls:
					raise
				self._report("{}: trying the next mirror after this error: {}".format(WINDOWS_LABEL, error))


def _app_path(app, fetcher, http):
	if isinstance(app.source, GuestScript):
		return app.source.path
	return fetcher.ensure(APP_ROLE.format(app.name), app.label, app.source.resolve(http))


def fetch_all(downloads_dir, apps=(), report=print, opener=None, pinned_iso=None, local_iso=None, output=None):
	"""Download and verify everything a Windows 11 ARM64 UTM install needs, and the files of ``apps``, into ``downloads_dir``.

	The Windows ISO is ``local_iso`` when given, else ``pinned_iso`` from its mirrors, else the multi-edition ISO from Microsoft's download page.
	``Downloads.apps`` maps each app's name to its file.
	``report`` prints one message. When ``output`` is a terminal, progress updates in place there.
	"""
	directory = os.path.abspath(os.path.expanduser(downloads_dir))
	os.makedirs(directory, exist_ok=True)
	http = _Http(opener or _default_opener())
	fetcher = _Fetcher(directory, http, report, output)
	if local_iso is not None:
		windows_iso = local_iso
	elif pinned_iso is not None:
		windows_iso = fetcher.pinned_windows_iso(pinned_iso)
	else:
		windows_iso = fetcher.windows_iso()
	virtio_iso = fetcher.ensure(VIRTIO_ROLE, VIRTIO_LABEL, _virtio_source(http))
	guest_tools_iso = fetcher.ensure(GUEST_TOOLS_ROLE, GUEST_TOOLS_LABEL, _guest_tools_source(http))
	app_paths = {app.name: _app_path(app, fetcher, http) for app in apps}
	return Downloads(windows_iso, virtio_iso, guest_tools_iso, app_paths)


def latest_utm(opener=None):
	"""Return the version, the size in bytes, and the source of the newest stable UTM disk image."""
	release = _Http(opener or _default_opener()).read_json(GITHUB_LATEST_RELEASE_URL.format(owner="utmapp", repo="UTM"), GITHUB_API_HEADERS)
	asset = _release_asset(release, "UTM.dmg")
	return release["tag_name"].lstrip("v"), asset["size"], _github_asset_source(asset)


def fetch_utm(directory, source, output, opener=None):
	"""Download the UTM disk image into ``directory``, verify it, and return its path."""
	return _Fetcher(directory, _Http(opener or _default_opener()), lambda message: output.write(message + "\n"), output).ensure("utm", "UTM", source)


def fetch_share_tools(downloads_dir=DEFAULT_DOWNLOADS_DIR, report=print, opener=None, output=None):
	"""Download and verify the pinned rclone zips and the WinFsp installer into ``downloads_dir``. When ``output`` is a terminal, progress updates in place there."""
	directory = os.path.abspath(os.path.expanduser(downloads_dir))
	os.makedirs(directory, exist_ok=True)
	http = _Http(opener or _default_opener())
	fetcher = _Fetcher(directory, http, report, output)
	return ShareTools(
		fetcher.ensure(RCLONE_MAC_ROLE, RCLONE_MAC_LABEL, RCLONE_MAC_SOURCE),
		fetcher.ensure(RCLONE_WINDOWS_ROLE, RCLONE_WINDOWS_LABEL, RCLONE_WINDOWS_SOURCE),
		fetcher.ensure(WINFSP_ROLE, WINFSP_LABEL, WINFSP_SOURCE),
	)


def extract_verified_member(zip_path, member, destination, mode):
	"""Extract only ``member.name`` from ``zip_path`` to ``destination`` and check its pinned SHA256."""
	if os.path.exists(destination) and sha256_of_file(destination) == member.sha256:
		os.chmod(destination, mode)
		return destination
	os.makedirs(os.path.dirname(destination), exist_ok=True)
	part_path = destination + PART_SUFFIX
	digest = hashlib.sha256()
	try:
		with zipfile.ZipFile(zip_path) as archive:
			try:
				source = archive.open(member.name)
			except KeyError:
				raise DownloadError("{} has no {}".format(zip_path, member.name)) from None
			with source, open(part_path, "wb") as part_file:
				for chunk in iter(lambda: source.read(CHUNK_SIZE), b""):
					part_file.write(chunk)
					digest.update(chunk)
	except BaseException:
		_remove_if_present(part_path)
		raise
	actual = digest.hexdigest()
	if actual != member.sha256:
		_remove_if_present(part_path)
		_remove_if_present(destination)
		raise DownloadError("SHA256 of {} in {} is {} but the pinned SHA256 is {}. The file was deleted.".format(member.name, zip_path, actual, member.sha256))
	os.chmod(part_path, mode)
	os.replace(part_path, destination)
	return destination
