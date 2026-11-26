"""Device pairing is persistent, single-use, and explicit-owner-confirmed."""

import base64
import tempfile
import time
import unittest
from pathlib import Path

from cryptography.hazmat.primitives import serialization
from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PrivateKey

from device_store import DeviceError, DeviceStore


def b64url(value: bytes) -> str:
    return base64.urlsafe_b64encode(value).decode().rstrip("=")


class DeviceStoreTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory(prefix="jarvis-devices-")
        self.addCleanup(self.temp.cleanup)
        self.path = Path(self.temp.name) / "jarvis.sqlite3"
        self.store = DeviceStore(self.path)
        self.private = Ed25519PrivateKey.generate()
        self.public = self.private.public_key().public_bytes(
            serialization.Encoding.Raw, serialization.PublicFormat.Raw
        )

    def test_pairing_code_is_single_use_and_device_waits_for_owner_confirmation(self):
        pairing = self.store.create_pairing()
        self.assertEqual(len(pairing["code"]), 12)
        device = self.store.claim_pairing(pairing["code"].lower(), "Desk", "linux", self.public)
        self.assertEqual(device["status"], "pending")
        with self.assertRaises(DeviceError):
            self.store.claim_pairing(pairing["code"], "Second device", "linux", self.public)

        reopened = DeviceStore(self.path)
        pending = reopened.get_device(device["id"])
        self.assertEqual(pending["status"], "pending")
        self.assertEqual(reopened.confirm_device(device["id"])["status"], "paired")
        self.assertTrue(reopened.set_last_seen(device["id"]))
        self.assertIsNotNone(reopened.get_device(device["id"])["last_seen_at"])

    def test_device_signature_is_bound_to_its_public_key_and_revocation(self):
        device = self.store.claim_pairing(self.store.create_pairing()["code"], "Laptop", "windows", self.public)
        message = f"jarvis-agent-auth-v1:{device['id']}:nonce".encode()
        signature = b64url(self.private.sign(message))
        self.assertTrue(self.store.verify_signature(device["id"], message, signature))
        self.assertFalse(self.store.verify_signature(device["id"], b"different message", signature))
        self.assertEqual(self.store.revoke_device(device["id"])["status"], "revoked")
        self.assertFalse(self.store.verify_signature(device["id"], message, signature))
        self.assertFalse(self.store.set_last_seen(device["id"]))

    def test_pairing_codes_expire_and_invalid_public_keys_are_refused(self):
        pairing = self.store.create_pairing()
        with self.store._connection() as conn:
            conn.execute("UPDATE device_pairings SET expires_at=?", (time.time() - 1,))
        with self.assertRaises(DeviceError):
            self.store.claim_pairing(pairing["code"], "Desk", "linux", self.public)
        with self.assertRaises(DeviceError):
            self.store.claim_pairing(self.store.create_pairing()["code"], "Desk", "linux", b"short")


if __name__ == "__main__":
    unittest.main()
