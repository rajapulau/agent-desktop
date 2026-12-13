"""Seal vault values for the agent-desktop gateway (RSA-OAEP-SHA256, public key only).

The private key lives only in the desktop app's secrets (VAULT_PRIVATE_KEY), so a sealed value
stored in the bot's .env cannot be read on the bot server, and the origin + field are sealed with
it, so it can only be typed into that field on that site.
Public key: $AGENT_DESKTOP_VAULT_PUB, else <dir of the .env>/agent_desktop_vault_pub.der.
Uses the openssl CLI so it runs under any Python interpreter.

CLI: python3 vault_seal.py [ENV_FILE]   seals plaintext VAULT_*_USER/PASSWORD in place (prints key names only).
"""
import base64
import json
import os
import re
import subprocess
import sys
from pathlib import Path
from urllib.parse import urlparse


def pub_path(env_file: Path = None) -> Path:
    if os.environ.get("AGENT_DESKTOP_VAULT_PUB"):
        return Path(os.environ["AGENT_DESKTOP_VAULT_PUB"])
    base = Path(env_file).parent if env_file else Path(os.environ.get("HERMES_HOME") or Path.home() / ".hermes")
    return base / "agent_desktop_vault_pub.der"


PREFIX = "enc:v1:"
SECRET_KEY = re.compile(r"^VAULT_([A-Z0-9_]+?)_(USER|PASSWORD)$")


def is_sealed(v: str) -> bool:
    return str(v).startswith(PREFIX)


def norm_origin(o: str) -> str:
    u = urlparse(str(o).strip())
    if u.scheme != "https" or not u.netloc:
        raise ValueError("origin must be an https URL")
    return f"https://{u.netloc}"


def seal(origin: str, field: str, value: str, pub: Path = None) -> str:
    pt = json.dumps({"o": norm_origin(origin), "f": field, "v": value}, separators=(",", ":")).encode()
    out = subprocess.run(
        ["openssl", "pkeyutl", "-encrypt", "-pubin", "-keyform", "DER", "-inkey", str(pub or pub_path()),
         "-pkeyopt", "rsa_padding_mode:oaep", "-pkeyopt", "rsa_oaep_md:sha256", "-pkeyopt", "rsa_mgf1_md:sha256"],
        input=pt, capture_output=True, check=True).stdout
    return PREFIX + base64.b64encode(out).decode()


def seal_env_file(env_file: Path) -> list:
    """Replace plaintext VAULT_<ITEM>_USER/PASSWORD in env_file with sealed values (needs the item's ORIGIN).
    Returns the keys sealed. Never prints values."""
    env_file = Path(env_file)
    pub = pub_path(env_file)
    if not pub.exists() or not env_file.exists():
        return []
    lines = env_file.read_text().splitlines()
    kv = {}
    for l in lines:
        if "=" in l and not l.lstrip().startswith("#"):
            k, v = l.split("=", 1)
            kv[k.strip()] = v.strip()
    changed, out = [], []
    for l in lines:
        k = l.split("=", 1)[0].strip() if "=" in l else ""
        m = SECRET_KEY.match(k)
        if m and kv.get(k) and not is_sealed(kv[k]):
            origin = kv.get(f"VAULT_{m.group(1)}_ORIGIN", "")
            try:
                l = f"{k}={seal(origin, m.group(2).lower(), kv[k], pub)}"
                changed.append(k)
            except Exception:
                pass  # origin missing/invalid: leave until ORIGIN is filled
        out.append(l)
    if changed:
        tmp = env_file.with_suffix(".seal.tmp")
        fd = os.open(tmp, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
        with os.fdopen(fd, "w") as f:
            f.write("\n".join(out) + "\n")
        os.replace(tmp, env_file)
        os.chmod(env_file, 0o600)
    return changed


if __name__ == "__main__":
    if len(sys.argv) > 1:
        target = Path(sys.argv[1])
    elif os.environ.get("AGENT_DESKTOP_ENV_FILE"):
        target = Path(os.environ["AGENT_DESKTOP_ENV_FILE"])
    else:
        target = Path(os.environ.get("HERMES_HOME") or Path.home() / ".hermes") / ".env"
    print("sealed:", ", ".join(seal_env_file(target)) or "nothing")
