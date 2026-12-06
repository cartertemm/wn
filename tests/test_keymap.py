import unittest

from wn.errors import WnError
from wn.keymap import HID_USAGES, apply_to_keycode_table, canonical_key, check_keymap, helper_arguments
from wn.keys import ALL_QCODES


class HidUsageTests(unittest.TestCase):
	def test_every_name_is_a_qcode(self):
		self.assertLessEqual(set(HID_USAGES), set(ALL_QCODES))

	def test_known_usages(self):
		self.assertEqual((HID_USAGES["caps_lock"], HID_USAGES["kp_0"], HID_USAGES["insert"]), (0x39, 0x62, 0x49))


class CanonicalKeyTests(unittest.TestCase):
	def test_alias_becomes_the_canonical_name(self):
		self.assertEqual(canonical_key("capslock"), "caps_lock")

	def test_unknown_name_names_a_close_match(self):
		with self.assertRaisesRegex(WnError, "caps_lock"):
			canonical_key("caps_lok")


class CheckKeymapTests(unittest.TestCase):
	def test_accepts_canonical_names(self):
		check_keymap({"caps_lock": "kp_0"})

	def test_refuses_bad_maps(self):
		for mapping in (["caps_lock"], {"caps_lock": 0}, {"capslock": "kp_0"}, {"CAPS_LOCK": "kp_0"}, {"caps_lock": "kp_00"}):
			with self.subTest(mapping=mapping):
				with self.assertRaises(WnError):
					check_keymap(mapping)

	def test_message_names_the_file(self):
		with self.assertRaisesRegex(WnError, "config.json: keymap"):
			check_keymap({"capslock": "kp_0"}, "config.json")


class KeymapUseTests(unittest.TestCase):
	def test_apply_to_keycode_table(self):
		self.assertEqual(apply_to_keycode_table({57: "caps_lock", 82: "kp_0"}, {"caps_lock": "kp_0"}), {57: "kp_0", 82: "kp_0"})

	def test_helper_arguments(self):
		self.assertEqual(helper_arguments({"caps_lock": "kp_0"}), ["--map", "0x700000039:0x700000062"])

	def test_helper_arguments_are_sorted_by_source(self):
		self.assertEqual(helper_arguments({"insert": "a", "caps_lock": "b"}), ["--map", "0x700000039:0x700000005", "--map", "0x700000049:0x700000004"])
