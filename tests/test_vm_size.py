import subprocess
import unittest

from wn.errors import WnError
from wn.vm_size import MacHardware, SizeError, parse_memory_gb, read_mac_hardware, size_rules

MAC_8_GB = MacHardware(cores=8, performance_cores=4, memory_mib=8192)
MAC_16_GB = MacHardware(cores=10, performance_cores=4, memory_mib=16384)
MAC_24_GB = MacHardware(cores=14, performance_cores=10, memory_mib=24576)


class HardwareTests(unittest.TestCase):
	def test_reads_sysctl(self):
		mac = read_mac_hardware(lambda command, **_: subprocess.CompletedProcess(command, 0, "8\n4\n8589934592\n"))
		self.assertEqual(mac, MAC_8_GB)

	def test_failures_are_wn_errors(self):
		def fail(command, **_):
			raise subprocess.CalledProcessError(1, command)
		for run in (fail, lambda command, **_: subprocess.CompletedProcess(command, 0, "8\n")):
			with self.assertRaises(WnError):
				read_mac_hardware(run)

	def test_defaults_follow_the_mac(self):
		sizes = [(mac.default_cores(), mac.default_memory_mib()) for mac in (MAC_8_GB, MAC_16_GB, MAC_24_GB)]
		self.assertEqual(sizes, [(4, 4096), (4, 8192), (8, 8192)])

	def test_defaults_pass_without_a_warning(self):
		for mac in (MAC_8_GB, MAC_16_GB, MAC_24_GB):
			rules = size_rules(mac)
			for name, value in (("cpus", mac.default_cores()), ("memory_mib", mac.default_memory_mib())):
				rules[name].check(value)
				self.assertIsNone(rules[name].warning(value))


class RuleTests(unittest.TestCase):
	def test_refuses_less_than_one(self):
		for rule in size_rules(MAC_8_GB).values():
			for value in (0, -3):
				with self.assertRaises(SizeError):
					rule.check(value)

	def test_refuses_more_than_the_mac_has(self):
		rules = size_rules(MAC_8_GB)
		for name, value, message in (
			("cpus", 9, "the VM cannot have 9 CPU cores. This Mac has 8 CPU cores"),
			("memory_mib", 16384, "the VM cannot have 16 GB of memory. This Mac has 8 GB of memory"),
		):
			with self.assertRaises(SizeError) as context:
				rules[name].check(value)
			self.assertEqual(str(context.exception), message)

	def test_all_of_the_mac_is_allowed(self):
		rules = size_rules(MAC_8_GB)
		rules["cpus"].check(8)
		rules["memory_mib"].check(8192)

	def test_warns_below_the_windows_minimum(self):
		rules = size_rules(MAC_8_GB)
		self.assertEqual(rules["cpus"].warning(1), "Windows 11 needs at least 2 CPU cores. With 1 CPU core, it may not install or run.")
		self.assertEqual(rules["memory_mib"].warning(2048), "Windows 11 needs at least 4 GB of memory. With 2 GB of memory, it may not install or run.")
		self.assertEqual(rules["disk_gib"].warning(40), "Windows 11 needs at least a 64 GB disk. With a 40 GB disk, it may not install or run.")

	def test_the_windows_minimum_does_not_warn(self):
		rules = size_rules(MAC_8_GB)
		for name, value in (("cpus", 2), ("memory_mib", 4096), ("disk_gib", 64)):
			self.assertIsNone(rules[name].warning(value))


class MemoryAnswerTests(unittest.TestCase):
	def test_gb(self):
		self.assertEqual([parse_memory_gb(text) for text in ("8", "4.5", "-1")], [8192, 4608, -1024])

	def test_bad_text(self):
		for text in ("lots", "nan", "inf"):
			with self.assertRaises(ValueError) as context:
				parse_memory_gb(text)
			self.assertEqual(str(context.exception), "Enter a number of GB, such as 8")
