"""The CPU cores, memory, and disk size that wn setup offers and accepts for a new VM."""

import dataclasses
import subprocess
from typing import Callable, Optional

from wn.errors import WnError

MIB_PER_GB = 1024
BYTES_PER_MIB = 1024 ** 2
SYSCTL_PATH = "/usr/sbin/sysctl"
SYSCTL_NAMES = ("hw.physicalcpu", "hw.perflevel0.physicalcpu", "hw.memsize")
WINDOWS_MINIMUM_CORES = 2
WINDOWS_MINIMUM_MEMORY_MIB = 4 * MIB_PER_GB
WINDOWS_MINIMUM_DISK_GIB = 64
MAXIMUM_DEFAULT_CORES = 8
MAXIMUM_DEFAULT_MEMORY_MIB = 8 * MIB_PER_GB


class SizeError(WnError):
	"""Raised when a VM cannot have the size the user chose."""


@dataclasses.dataclass(frozen=True)
class MacHardware:
	cores: int
	performance_cores: int
	memory_mib: int

	def default_cores(self):
		return min(self.performance_cores, MAXIMUM_DEFAULT_CORES)

	def default_memory_mib(self):
		return min(max(self.memory_mib // 2, WINDOWS_MINIMUM_MEMORY_MIB), MAXIMUM_DEFAULT_MEMORY_MIB)


def read_mac_hardware(run=subprocess.run):
	try:
		result = run([SYSCTL_PATH, "-n"] + list(SYSCTL_NAMES), capture_output=True, text=True, check=True)
		cores, performance_cores, memory_bytes = (int(line) for line in result.stdout.split())
	except (OSError, subprocess.CalledProcessError, ValueError) as error:
		raise WnError("cannot read the number of CPU cores and the memory of this Mac: {}".format(error)) from None
	return MacHardware(cores, performance_cores, memory_bytes // BYTES_PER_MIB)


@dataclasses.dataclass(frozen=True)
class SizeRule:
	"""The limits of one size. ``describe`` turns a value into text, such as "4 GB of memory"."""
	describe: Callable[[int], str]
	windows_minimum: int
	mac_maximum: Optional[int] = None

	def check(self, value):
		if value < 1:
			raise SizeError("the VM cannot have {}".format(self.describe(value)))
		if self.mac_maximum is not None and value > self.mac_maximum:
			raise SizeError("the VM cannot have {}. This Mac has {}".format(self.describe(value), self.describe(self.mac_maximum)))

	def warning(self, value):
		"""Return a warning when ``value`` is less than Windows 11 needs, else None."""
		if value >= self.windows_minimum:
			return None
		return "Windows 11 needs at least {}. With {}, it may not install or run.".format(self.describe(self.windows_minimum), self.describe(value))


def _describe_cores(cores):
	return "{} CPU core{}".format(cores, "" if cores == 1 else "s")


def memory_gb_text(memory_mib):
	return "{:.10g}".format(memory_mib / MIB_PER_GB)


def _describe_memory(memory_mib):
	return "{} GB of memory".format(memory_gb_text(memory_mib))


def _describe_disk(disk_gib):
	return "a {} GB disk".format(disk_gib)


def size_rules(mac):
	"""Return the rule for each size, by the name that SetupOptions gives it."""
	return {
		"cpus": SizeRule(_describe_cores, WINDOWS_MINIMUM_CORES, mac.cores),
		"memory_mib": SizeRule(_describe_memory, WINDOWS_MINIMUM_MEMORY_MIB, mac.memory_mib),
		"disk_gib": SizeRule(_describe_disk, WINDOWS_MINIMUM_DISK_GIB),
	}


def parse_memory_gb(text):
	"""Return the MiB in ``text``, a number of GB such as 8 or 4.5."""
	try:
		return round(float(text) * MIB_PER_GB)
	except (ValueError, OverflowError):
		raise ValueError("Enter a number of GB, such as 8") from None
