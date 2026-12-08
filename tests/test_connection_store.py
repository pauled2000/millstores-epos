import sys
import unittest
from unittest.mock import Mock, patch
from uuid import uuid4

from millstores_epos.api import LookupError
from millstores_epos.connection_store import ConnectionStore, ConnectionStoreError


class CredentialError(Exception):
    def __init__(self, winerror):
        self.winerror = winerror


class ConnectionStoreTests(unittest.TestCase):
    def setUp(self):
        self.store = ConnectionStore()
        self.backend = Mock(CRED_TYPE_GENERIC=1, CRED_PERSIST_LOCAL_MACHINE=2)
        self.errors = Mock(error=CredentialError)
        self.backend_patch = patch.object(
            self.store, "backend", return_value=(self.errors, self.backend),
        )
        self.backend_patch.start()
        self.addCleanup(self.backend_patch.stop)

    def test_save_validates_before_writing_and_load_rejects_bad_data(self):
        for url, token in (
            ("http://store.example", "token"), ("https://store.example", "bad token"),
        ):
            with self.subTest(url=url), self.assertRaises(LookupError):
                self.store.save(url, token)
        self.backend.CredWrite.assert_not_called()
        self.backend.CredRead.return_value = {"CredentialBlob": b"not-json"}
        with self.assertRaises(ConnectionStoreError):
            self.store.load()

    def test_missing_and_failed_credential_operations(self):
        self.backend.CredRead.side_effect = CredentialError(1168)
        self.assertIsNone(self.store.load())
        self.backend.CredDelete.side_effect = CredentialError(1168)
        self.store.forget()
        self.backend.CredRead.side_effect = CredentialError(5)
        self.backend.CredWrite.side_effect = CredentialError(5)
        self.backend.CredDelete.side_effect = CredentialError(5)
        with self.assertRaises(ConnectionStoreError):
            self.store.load()
        with self.assertRaises(ConnectionStoreError):
            self.store.save("https://store.example", "till.token")
        with self.assertRaises(ConnectionStoreError):
            self.store.forget()


@unittest.skipUnless(sys.platform == "win32", "Requires Windows Credential Manager")
class WindowsCredentialIntegrationTests(unittest.TestCase):
    def test_real_credential_save_update_reload_and_forget(self):
        store = ConnectionStore(target=f"Millstores EPOS test {uuid4()}")
        try:
            self.assertIsNone(store.load())
            store.save("https://store.example/", "initial.token")
            self.assertEqual(
                ConnectionStore(store.target).load(), ("https://store.example", "initial.token"),
            )
            store.save("https://new-store.example", "replacement.token")
            self.assertEqual(store.load(), ("https://new-store.example", "replacement.token"))
            store.forget()
            self.assertIsNone(store.load())
        finally:
            store.forget()


if __name__ == "__main__":
    unittest.main()
