import unittest

from fakes import FakeBackend
from wn.backend import Backend, BackendError, VMStatus, create_backend
from wn.config import Config


class BackendTests(unittest.TestCase):
	def test_backend_is_abstract(self):
		with self.assertRaises(TypeError):
			Backend()

	def test_vm_status_fields(self):
		status = VMStatus(name="Windows", state="stopped")
		self.assertEqual((status.name, status.state), ("Windows", "stopped"))

	def test_unknown_backend_name(self):
		with self.assertRaises(BackendError) as context:
			create_backend(Config(backend="nope"), "Windows")
		self.assertIn("nope", str(context.exception))

	def test_utm_backend_is_registered(self):
		from wn.backends.utm import UTMBackend
		backend = create_backend(Config(backend="utm"), "Win11")
		self.assertIsInstance(backend, UTMBackend)
		self.assertEqual(backend.vm_name, "Win11")

	def test_utm_is_the_default_backend(self):
		self.assertEqual(type(create_backend(Config(), "Windows")).__name__, "UTMBackend")

	def test_registered_backend_is_created_with_config_and_vm_name(self):
		created = []
		registry = {"fake": lambda config, vm_name: created.append((config, vm_name)) or FakeBackend()}
		config = Config(backend="fake")
		self.assertIsInstance(create_backend(config, "Work", registry), FakeBackend)
		self.assertEqual(created, [(config, "Work")])

if __name__ == "__main__":
	unittest.main()
