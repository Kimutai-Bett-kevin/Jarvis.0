"""Paired JARVIS desktop agent: outbound, signed status and heartbeat channel only."""

from __future__ import annotations

import argparse
import asyncio
import base64
import getpass
import json
import os
import pathlib
import platform
import secrets
import ssl
import sys
import time
import urllib.error
import urllib.request

from cryptography.hazmat.primitives import serialization
from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PrivateKey
from websockets.asyncio.client import connect
from websockets.exceptions import ConnectionClosed


DEFAULT_STATE = pathlib.Path.home() / ".jarvis-agent" / "identity.json"
HEARTBEAT_SECONDS = 20


def _b64url(value: bytes) -> str:
    return base64.urlsafe_b64encode(value).decode("ascii").rstrip("=")


def _decode_b64url(value: str) -> bytes:
    return base64.urlsafe_b64decode(value + "=" * (-len(value) % 4))


def _server_url(value: str) -> tuple[str, str]:
    from urllib.parse import urlsplit, urlunsplit

    parsed = urlsplit(value)
    if parsed.scheme not in {"https", "http"} or not parsed.hostname or parsed.username or parsed.password:
        raise ValueError("Use a valid HTTPS JARVIS server URL.")
    if parsed.scheme == "http" and parsed.hostname not in {"localhost", "127.0.0.1", "::1"}:
        raise ValueError("HTTP is allowed only for localhost development; remote agents require HTTPS/WSS.")
    if parsed.path not in {"", "/"} or parsed.query or parsed.fragment:
        raise ValueError("Use the server origin only, without a path, query, or fragment.")
    origin = urlunsplit((parsed.scheme, parsed.netloc, "", "", ""))
    ws_scheme = "wss" if parsed.scheme == "https" else "ws"
    return origin, f"{ws_scheme}://{parsed.netloc}"


def _request_json(url: str, payload: dict, timeout: float = 10) -> dict:
    body = json.dumps(payload, separators=(",", ":")).encode()
    request = urllib.request.Request(
        url, data=body, headers={"Content-Type": "application/json", "Accept": "application/json"}, method="POST"
    )
    try:
        with urllib.request.urlopen(request, timeout=timeout, context=ssl.create_default_context()) as response:
            decoded = json.loads(response.read(64_000))
    except urllib.error.HTTPError as exc:
        try:
            detail = json.loads(exc.read(16_000)).get("detail", "request rejected")
        except Exception:
            detail = "request rejected"
        raise RuntimeError(f"JARVIS rejected the request: {detail}") from exc
    except (urllib.error.URLError, TimeoutError, json.JSONDecodeError) as exc:
        raise RuntimeError(f"Could not reach the JARVIS server: {exc}") from exc
    if not isinstance(decoded, dict):
        raise RuntimeError("JARVIS returned an invalid response.")
    return decoded


def _write_identity(path: pathlib.Path, identity: dict) -> None:
    path = path.expanduser()
    parent = path.parent
    parent.mkdir(parents=True, exist_ok=True, mode=0o700)
    try:
        os.chmod(parent, 0o700)
    except OSError:
        pass
    if parent.is_symlink() or path.is_symlink():
        raise RuntimeError("The agent identity path cannot be a symbolic link.")
    flags = os.O_WRONLY | os.O_CREAT | os.O_EXCL
    if hasattr(os, "O_NOFOLLOW"):
        flags |= os.O_NOFOLLOW
    descriptor = os.open(path, flags, 0o600)
    try:
        with os.fdopen(descriptor, "w", encoding="utf-8") as output:
            json.dump(identity, output, separators=(",", ":"))
            output.write("\n")
            output.flush()
            os.fsync(output.fileno())
    except Exception:
        try:
            path.unlink()
        except OSError:
            pass
        raise


def pair(args: argparse.Namespace) -> int:
    origin, _ = _server_url(args.server)
    state_path = pathlib.Path(args.state_file).expanduser()
    if state_path.exists() or state_path.is_symlink():
        raise RuntimeError(f"An agent identity already exists at {state_path}; revoke it before pairing another device.")
    password = getpass.getpass("Encrypt this device's private key with a passphrase: ")
    repeated = getpass.getpass("Repeat passphrase: ")
    if password != repeated or len(password) < 12:
        raise RuntimeError("Passphrases must match and contain at least 12 characters.")
    private_key = Ed25519PrivateKey.generate()
    private_pem = private_key.private_bytes(
        serialization.Encoding.PEM,
        serialization.PrivateFormat.PKCS8,
        serialization.BestAvailableEncryption(password.encode()),
    )
    public_key = private_key.public_key().public_bytes(
        serialization.Encoding.Raw, serialization.PublicFormat.Raw
    )
    response = _request_json(f"{origin}/api/agent/pair", {
        "code": args.code.strip().upper(),
        "name": args.name or platform.node() or "JARVIS desktop agent",
        "platform": args.platform or platform.system().lower(),
        "public_key": _b64url(public_key),
    })
    device = response.get("device")
    if not isinstance(device, dict) or not isinstance(device.get("id"), str):
        raise RuntimeError("JARVIS returned an invalid paired device record.")
    identity = {
        "format": 1,
        "server": origin,
        "device_id": device["id"],
        "private_key_pem_encrypted": _b64url(private_pem),
    }
    _write_identity(state_path, identity)
    print(f"Device {device['name']} is waiting for owner confirmation.")
    print(f"Encrypted identity saved to {state_path} (mode 0600 where supported).")
    print("Leave this agent running while the owner confirms it in JARVIS.")
    return asyncio.run(_wait_for_pairing(identity, private_key, args.wait_seconds))


async def _wait_for_pairing(identity: dict, private_key: Ed25519PrivateKey, wait_seconds: int) -> int:
    deadline = time.monotonic() + wait_seconds
    device_id = identity["device_id"]
    origin = identity["server"]
    while time.monotonic() < deadline:
        nonce = secrets.token_urlsafe(32)
        message = f"jarvis-agent-pair-status-v1:{device_id}:{nonce}".encode()
        try:
            result = await asyncio.to_thread(
                _request_json,
                f"{origin}/api/agent/pairing/{device_id}/status",
                {"nonce": nonce, "signature": _b64url(private_key.sign(message))},
            )
        except RuntimeError as exc:
            print(str(exc), file=sys.stderr)
            await asyncio.sleep(3)
            continue
        if result.get("status") == "paired":
            print("Device confirmed. Starting the signed JARVIS connection.")
            return await run_agent(identity, private_key)
        if result.get("status") == "revoked":
            print("This device was revoked by the owner.", file=sys.stderr)
            return 2
        await asyncio.sleep(3)
    print("Pairing confirmation timed out. You can run `python local_agent.py run` later.")
    return 1


def load_identity(path: str) -> tuple[dict, Ed25519PrivateKey]:
    identity_path = pathlib.Path(path).expanduser()
    if identity_path.is_symlink() or not identity_path.is_file():
        raise RuntimeError("The encrypted agent identity file is missing or is a symbolic link.")
    try:
        identity = json.loads(identity_path.read_text(encoding="utf-8"))
        if identity.get("format") != 1:
            raise ValueError("unsupported identity format")
        _server_url(identity["server"])
        encrypted = _decode_b64url(identity["private_key_pem_encrypted"])
    except (OSError, ValueError, KeyError, TypeError, json.JSONDecodeError) as exc:
        raise RuntimeError("The agent identity file is invalid.") from exc
    password = getpass.getpass("Agent identity passphrase: ")
    try:
        private_key = serialization.load_pem_private_key(encrypted, password=password.encode())
    except (ValueError, TypeError) as exc:
        raise RuntimeError("Could not unlock the agent identity with that passphrase.") from exc
    if not isinstance(private_key, Ed25519PrivateKey):
        raise RuntimeError("The agent identity key type is unsupported.")
    return identity, private_key


async def run_agent(identity: dict, private_key: Ed25519PrivateKey) -> int:
    origin, ws_origin = _server_url(identity["server"])
    device_id = identity["device_id"]
    delay = 1
    while True:
        nonce = secrets.token_urlsafe(32)
        status_message = f"jarvis-agent-pair-status-v1:{device_id}:{nonce}".encode()
        try:
            result = await asyncio.to_thread(
                _request_json, f"{origin}/api/agent/pairing/{device_id}/status",
                {"nonce": nonce, "signature": _b64url(private_key.sign(status_message))},
            )
            if result.get("status") == "revoked":
                print("This device was revoked by the owner.", file=sys.stderr)
                return 2
            if result.get("status") != "paired":
                print("This device is awaiting owner confirmation.")
                await asyncio.sleep(3)
                continue
            async with connect(f"{ws_origin}/ws/agent/{device_id}", open_timeout=10, close_timeout=3) as socket:
                challenge = json.loads(await asyncio.wait_for(socket.recv(), timeout=10))
                if challenge.get("type") != "challenge" or not isinstance(challenge.get("nonce"), str):
                    raise RuntimeError("The JARVIS server sent an invalid connection challenge.")
                signed = f"jarvis-agent-auth-v1:{device_id}:{challenge['nonce']}".encode()
                await socket.send(json.dumps({"type": "auth", "signature": _b64url(private_key.sign(signed))}))
                greeting = json.loads(await asyncio.wait_for(socket.recv(), timeout=10))
                if greeting.get("type") != "connected":
                    raise RuntimeError("The JARVIS server did not authenticate this device.")
                print("Connected to JARVIS. This agent currently reports status only; no commands are accepted.")
                delay = 1
                while True:
                    await asyncio.sleep(HEARTBEAT_SECONDS)
                    await socket.send('{"type":"heartbeat"}')
                    ack = json.loads(await asyncio.wait_for(socket.recv(), timeout=15))
                    if ack.get("type") != "heartbeat_ack":
                        raise RuntimeError("The JARVIS server returned an invalid heartbeat response.")
        except asyncio.CancelledError:
            raise
        except KeyboardInterrupt:
            return 0
        except (ConnectionClosed, OSError, asyncio.TimeoutError, RuntimeError, ValueError) as exc:
            print(f"Agent connection unavailable: {exc}. Retrying in {delay}s.", file=sys.stderr)
            await asyncio.sleep(delay)
            delay = min(delay * 2, 30)


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    commands = parser.add_subparsers(dest="command", required=True)
    pairing = commands.add_parser("pair", help="register this device using an owner-issued one-time code")
    pairing.add_argument("--server", required=True, help="JARVIS HTTPS origin (localhost HTTP is allowed for development)")
    pairing.add_argument("--code", required=True, help="one-time pairing code shown by the owner")
    pairing.add_argument("--name", default="", help="name displayed in the owner's device list")
    pairing.add_argument("--platform", default="", help="platform label, such as linux or windows")
    pairing.add_argument("--state-file", default=str(DEFAULT_STATE), help="encrypted identity file path")
    pairing.add_argument("--wait-seconds", type=int, default=300)
    running = commands.add_parser("run", help="connect using the encrypted identity file")
    running.add_argument("--state-file", default=str(DEFAULT_STATE), help="encrypted identity file path")
    args = parser.parse_args()
    try:
        if args.command == "pair":
            if not 10 <= args.wait_seconds <= 900:
                raise RuntimeError("--wait-seconds must be between 10 and 900.")
            return pair(args)
        identity, private_key = load_identity(args.state_file)
        return asyncio.run(run_agent(identity, private_key))
    except (RuntimeError, ValueError, OSError) as exc:
        print(str(exc), file=sys.stderr)
        return 2


if __name__ == "__main__":
    raise SystemExit(main())
