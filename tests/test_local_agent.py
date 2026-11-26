"""Local agent identity and transport policy checks."""

import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from cryptography.hazmat.primitives import serialization
from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PrivateKey

import local_agent


class LocalAgentTests(unittest.TestCase):
    def test_remote_agent_requires_https_and_server_origin_only(self):
        self.assertEqual(local_agent._server_url("https://jarvis.example")[1], "wss://jarvis.example")
        self.assertEqual(local_agent._server_url("http://localhost:8000")[1], "ws://localhost:8000")
        for unsafe in ("http://jarvis.example", "https://jarvis.example/admin", "https://user@jarvis.example"):
            with self.subTest(url=unsafe), self.assertRaises(ValueError):
                local_agent._server_url(unsafe)

    def test_private_identity_is_encrypted_and_loaded_from_owner_only_file(self):
        key = Ed25519PrivateKey.generate()
        password = b"test passphrase that is private"
        encrypted_pem = key.private_bytes(
            serialization.Encoding.PEM, serialization.PrivateFormat.PKCS8,
            serialization.BestAvailableEncryption(password),
        )
        with tempfile.TemporaryDirectory(prefix="jarvis-agent-key-") as directory:
            path = Path(directory) / "identity.json"
            local_agent._write_identity(path, {
                "format": 1, "server": "http://localhost:8000", "device_id": "a" * 32,
                "private_key_pem_encrypted": local_agent._b64url(encrypted_pem),
            })
            self.assertEqual(path.stat().st_mode & 0o777, 0o600)
            with patch("local_agent.getpass.getpass", return_value=password.decode()):
                loaded, restored = local_agent.load_identity(str(path))
            self.assertEqual(loaded["device_id"], "a" * 32)
            self.assertEqual(
                key.public_key().public_bytes(serialization.Encoding.Raw, serialization.PublicFormat.Raw),
                restored.public_key().public_bytes(serialization.Encoding.Raw, serialization.PublicFormat.Raw),
            )


if __name__ == "__main__":
    unittest.main()
