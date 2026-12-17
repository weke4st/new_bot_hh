"""Authenticated encryption for application secrets and HH session exports."""
import base64
import json
import os
import ssl
import tempfile
from functools import lru_cache
from pathlib import Path

from cryptography.hazmat.primitives.ciphers.aead import AESGCM

PREFIX = "hh:v1:"


@lru_cache
def cipher():
    path = Path(os.environ.get("HH_KEY_FILE", ".secrets/master.key"))
    key = path.read_bytes()
    if len(key) != 32:
        raise RuntimeError("Invalid master key")
    if os.name == "posix" and path.stat().st_mode & 0o077:
        raise RuntimeError("Master key must have mode 0600 or 0400")
    return AESGCM(key)


def seal(value: str, purpose: str) -> str:
    nonce = os.urandom(12)
    protected = cipher().encrypt(nonce, value.encode(), purpose.encode())
    return PREFIX + base64.urlsafe_b64encode(nonce + protected).decode()


def unseal(value: str, purpose: str) -> str:
    if not value.startswith(PREFIX):
        raise ValueError("Unprotected value. Run migration first.")
    raw = base64.b64decode(value[len(PREFIX):], altchars=b"-_", validate=True)
    return cipher().decrypt(raw[:12], raw[12:], purpose.encode()).decode()


def write_private(path: Path, content: str):
    path.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
    with tempfile.NamedTemporaryFile(dir=path.parent, delete=False) as out:
        out.write(content.encode())
        out.flush()
        os.fsync(out.fileno())
    os.replace(out.name, path)


def save_session(folder: Path, uid, cookies: list):
    write_private(folder / "cookies.enc", seal(json.dumps(cookies), f"cookies:{uid}"))


def read_session(folder: Path, uid):
    path = folder / "cookies.enc"
    if path.exists():
        return json.loads(unseal(path.read_text(), f"cookies:{uid}"))
    if (folder / "cookies.json").exists():
        raise RuntimeError("Run migration before using legacy cookies")
    return []


def tls_context():
    ctx = ssl.create_default_context()
    if extra := os.environ.get("GIGACHAT_CA_FILE"):
        ctx.load_verify_locations(cafile=extra)
    return ctx


def bootstrap_code():
    return Path(os.environ.get("HH_KEY_FILE", ".secrets/master.key")).with_name("bootstrap").read_text().strip()


if __name__ == "__main__":
    import sys
    path = Path(os.environ.get("HH_KEY_FILE", ".secrets/master.key"))
    if sys.argv[1:] == ["init"]:
        path.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
        with os.fdopen(os.open(path, os.O_CREAT | os.O_EXCL | os.O_WRONLY, 0o600), "wb") as file:
            file.write(AESGCM.generate_key(bit_length=256))
        import secrets
        write_private(path.with_name("bootstrap"), secrets.token_urlsafe(24))
    elif len(sys.argv) == 3 and sys.argv[1] == "set" and sys.argv[2] in {
        "gigachat_auth_key", "deepseek_api_key", "default_proxy"
    }:
        from getpass import getpass
        name = sys.argv[2]
        write_private(Path("data") / (name + ".enc"), seal(getpass(name + ": "), name))
    else:
        sys.exit("python -m app.vault init | set <name>")
