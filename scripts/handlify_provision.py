#!/usr/bin/env python3
"""Provision one agent-desktop on Handlify for one Hermes profile (or any MCP client).

Run it ON THE BOT HOST, so the MCP tokens are generated where they are used and never travel
through chat, argv or logs:

    export HANDLIFY_API_KEY=...            # Handlify API key of the app owner
    python3 scripts/handlify_provision.py \
        --name agent-desktop-mybot \
        --env-file ~/.hermes/profiles/mybot/.env \
        --access team --allow "alice@example.com, bob@example.com"

What it does (Handlify MCP at $HANDLIFY_MCP_URL, default https://handlify.qiscus.io/mcp):
  1. create_app_from_repo  (Dockerfile build, port 3000, no instant deploy) - or reuse --uuid
  2. set_resources         (default 2 CPU / 2 GiB; Chromium needs the room)
  3. set_autoscaling 1..1  (MCP sessions live in pod memory: one pod only)
  4. set_storage           (persistent Chromium profile on /home/agent/profile, uid 1000; --disk-gi 0 = none)
  5. set_public_paths      (/pw/mcp, /cua/mcp, /vault/mcp, /healthz skip the SSO gate; the gateway checks the token)
  6. set_access            (who may open the noVNC page; never 'public' - noVNC has no auth of its own)
  7. generates PW_MCP_TOKEN, CUA_MCP_TOKEN and (unless --no-vault) an RSA-3072 vault keypair locally,
     writes AGENT_DESKTOP_* to --env-file (mode 600) and the public key next to it,
     uploads PW/CUA tokens + VAULT_PRIVATE_KEY (+ START_URL if given) via create_secrets_token,
     then shreds the temp files. The private key never touches the bot's .env.
  8. deploy_app            and waits for /healthz.

Values are never printed. Re-running with --uuid and --rotate rotates the tokens (both sides).
"""
import argparse
import base64
import json
import os
import re
import secrets
import subprocess
import sys
import tempfile
import time
import urllib.error
import urllib.request
from pathlib import Path

MCP_URL = os.environ.get("HANDLIFY_MCP_URL", "https://handlify.qiscus.io/mcp")
SECRETS_URL_RE = re.compile(r"https://[A-Za-z0-9.:-]+/api/secrets\b")
TOKEN_RE = re.compile(r"(hl[a-z]_[A-Za-z0-9._\-]{100,})")
DEFAULT_REPO = "https://github.com/rajapulau/agent-desktop"
PUBLIC_PATHS = ["/pw/mcp", "/cua/mcp", "/vault/mcp", "/healthz"]


class Handlify:
    def __init__(self, key: str):
        self.key, self.sid, self.n = key, None, 1

    def _post(self, body):
        h = {"Authorization": f"Bearer {self.key}", "Content-Type": "application/json",
             "Accept": "application/json, text/event-stream"}
        if self.sid:
            h["Mcp-Session-Id"] = self.sid
        req = urllib.request.Request(MCP_URL, data=json.dumps(body).encode(), headers=h, method="POST")
        with urllib.request.urlopen(req, timeout=300) as r:
            self.sid = r.headers.get("Mcp-Session-Id") or self.sid
            raw = r.read().decode()
        out = None
        for line in raw.splitlines():
            if line.startswith("data:"):
                try:
                    out = json.loads(line[5:].strip())
                except ValueError:
                    pass
        if out is None and raw.strip():
            out = json.loads(raw)
        return out

    def connect(self):
        self._post({"jsonrpc": "2.0", "id": 0, "method": "initialize", "params": {
            "protocolVersion": "2025-03-26", "capabilities": {},
            "clientInfo": {"name": "agent-desktop-provision", "version": "1"}}})
        self._post({"jsonrpc": "2.0", "method": "notifications/initialized"})

    def call(self, name, args=None, raw=False):
        self.n += 1
        r = self._post({"jsonrpc": "2.0", "id": self.n, "method": "tools/call",
                        "params": {"name": name, "arguments": args or {}}})
        if "error" in (r or {}):
            raise SystemExit(f"{name}: {r['error'].get('message')}")
        res = r["result"]
        if raw:
            return res
        text = "\n".join(c.get("text", "") for c in res.get("content", []))
        if res.get("isError") or text.startswith("Error"):
            raise SystemExit(f"{name} failed: {text[:400]}")
        return text


def step(msg):
    print(f"- {msg}", flush=True)


def write_600(path: Path, data: str):
    fd = os.open(path, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
    with os.fdopen(fd, "w") as f:
        f.write(data)
    os.chmod(path, 0o600)


def shred(path: Path):
    try:
        size = path.stat().st_size
        with open(path, "r+b") as f:
            f.write(os.urandom(size))
        path.unlink()
    except FileNotFoundError:
        pass


def update_env(env_file: Path, values: dict):
    """Set KEY=value lines in env_file (adds or replaces), keeps everything else, mode 600."""
    lines = env_file.read_text().splitlines() if env_file.exists() else []
    done, out = set(), []
    for line in lines:
        k = line.split("=", 1)[0].strip() if "=" in line and not line.lstrip().startswith("#") else ""
        if k in values:
            out.append(f"{k}={values[k]}")
            done.add(k)
        else:
            out.append(line)
    out += [f"{k}={v}" for k, v in values.items() if k not in done]
    env_file.parent.mkdir(parents=True, exist_ok=True)
    tmp = env_file.with_name(env_file.name + ".tmp")
    write_600(tmp, "\n".join(out) + "\n")
    os.replace(tmp, env_file)


def env_has(env_file: Path, key: str) -> bool:
    if not env_file.exists():
        return False
    return any(l.split("=", 1)[0].strip() == key and l.split("=", 1)[1].strip()
               for l in env_file.read_text().splitlines() if "=" in l)


def make_keypair(workdir: Path):
    """RSA-3072: returns (private PKCS#8 DER base64, public SPKI DER bytes)."""
    pem = subprocess.run(["openssl", "genpkey", "-algorithm", "RSA", "-pkeyopt", "rsa_keygen_bits:3072"],
                         capture_output=True, check=True).stdout
    der = subprocess.run(["openssl", "pkcs8", "-topk8", "-nocrypt", "-outform", "DER"],
                         input=pem, capture_output=True, check=True).stdout
    pub = subprocess.run(["openssl", "pkey", "-inform", "DER", "-pubout", "-outform", "DER"],
                         input=der, capture_output=True, check=True).stdout
    return base64.b64encode(der).decode(), pub


def upload_secrets(h: Handlify, uuid: str, values: dict):
    res = h.call("create_secrets_token", {"uuid": uuid}, raw=True)
    blob = "\n".join(c.get("text", "") for c in res.get("content", [])) + "\n" + json.dumps(res.get("structuredContent", {}))
    m = TOKEN_RE.search(blob)
    u = SECRETS_URL_RE.search(blob)
    if not m:
        raise SystemExit("create_secrets_token: no upload token in the response")
    url = u.group(0) if u else MCP_URL.rsplit("/mcp", 1)[0] + "/api/secrets"
    with tempfile.TemporaryDirectory() as d:
        envf, hdr = Path(d) / "upload.env", Path(d) / "hdr"
        write_600(envf, "".join(f"{k}={v}\n" for k, v in values.items()))
        write_600(hdr, f"Authorization: Bearer {m.group(1)}\n")
        try:
            r = subprocess.run(["curl", "-fsS", "-m", "120", "-H", f"@{hdr}", "--data-binary", f"@{envf}", url],
                               capture_output=True, text=True)
        finally:
            shred(envf)
            shred(hdr)
    if r.returncode != 0:
        raise SystemExit(f"secret upload failed (curl exit {r.returncode}): {r.stderr.strip()[:200]}")
    step(f"secrets uploaded: {', '.join(values)}")


def app_url(h: Handlify, uuid: str) -> str:
    info = h.call("get_app", {"uuid": uuid})
    m = re.search(r"https://[A-Za-z0-9.-]+", info)
    return m.group(0) if m else ""


def main():
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("--name", required=True, help="Handlify app name, e.g. agent-desktop-mybot")
    ap.add_argument("--env-file", required=True, type=Path, help="the bot's .env (gets AGENT_DESKTOP_* keys)")
    ap.add_argument("--uuid", help="configure an existing app instead of creating one")
    ap.add_argument("--subdomain", default="", help="<subdomain>.handlify.qiscus.io (default: derived from --name)")
    ap.add_argument("--repo", default=DEFAULT_REPO)
    ap.add_argument("--branch", default="main")
    ap.add_argument("--access", default="private", choices=["private", "team", "company"],
                    help="who may open the noVNC page (default private = app owner only)")
    ap.add_argument("--allow", default="", help="emails/domains for --access team")
    ap.add_argument("--cpu", type=float, default=2.0)
    ap.add_argument("--memory-mi", type=int, default=2048)
    ap.add_argument("--disk-gi", type=int, default=10, help="persistent browser profile; 0 = none, minimum 10")
    ap.add_argument("--start-url", default="", help="page Chromium opens on start (app secret START_URL)")
    ap.add_argument("--no-vault", action="store_true", help="skip the sealed-vault keypair")
    ap.add_argument("--rotate", action="store_true", help="replace existing tokens/keys (breaks old clients)")
    a = ap.parse_args()

    key = os.environ.get("HANDLIFY_API_KEY")
    if not key:
        raise SystemExit("HANDLIFY_API_KEY is not set")
    if a.disk_gi and a.disk_gi < 10:
        raise SystemExit("--disk-gi must be 0 or >= 10 (smaller volumes stay Pending on Handlify)")
    if a.access == "team" and not a.allow:
        raise SystemExit("--access team needs --allow")
    env_file = a.env_file.expanduser()

    h = Handlify(key)
    h.connect()
    step(h.call("whoami").splitlines()[0])

    uuid = a.uuid
    if not uuid:
        txt = h.call("create_app_from_repo", {
            "name": a.name, "git_repository": a.repo, "git_branch": a.branch, "build_pack": "dockerfile",
            "ports_exposes": "3000", "instant_deploy": False, "subdomain": a.subdomain,
            "project_uuid": "", "server_uuid": ""})  # required fields, empty on the Kubernetes engine
        m = re.search(r"\b([a-z0-9]{24})\b", txt)
        if not m:
            raise SystemExit(f"could not read the new app uuid from: {txt[:300]}")
        uuid = m.group(1)
        step(f"app created: {a.name} ({uuid})")
    else:
        step(f"using existing app {uuid}")

    step(h.call("set_resources", {"uuid": uuid, "cpu_limit": a.cpu, "memory_mi": a.memory_mi,
                                  "cpu_request": 0.25}).splitlines()[0])
    step(h.call("set_autoscaling", {"uuid": uuid, "min_replicas": 1, "max_replicas": 1,
                                    "cpu_target": 90}).splitlines()[0])
    if a.disk_gi:
        try:
            step(h.call("set_storage", {"uuid": uuid, "mount_path": "/home/agent/profile",
                                        "size_gi": a.disk_gi, "writable_by_uid": 1000}).splitlines()[0])
        except SystemExit as e:  # already has a disk -> keep going
            if "already" not in str(e).lower():
                raise
            step("storage already attached")
    step(h.call("set_public_paths", {"uuid": uuid, "paths": PUBLIC_PATHS}).splitlines()[0])
    step(h.call("set_access", {"uuid": uuid, "level": a.access, "allow": a.allow}).splitlines()[0])

    url = app_url(h, uuid)
    if not url:
        raise SystemExit("could not read the app URL from get_app")

    # Tokens: generated here, written to the bot .env, uploaded to the app. Never printed.
    have = env_has(env_file, "AGENT_DESKTOP_PW_MCP_TOKEN") and env_has(env_file, "AGENT_DESKTOP_CUA_MCP_TOKEN")
    pub_file = env_file.parent / "agent_desktop_vault_pub.der"
    upload, bot = {}, {"AGENT_DESKTOP_URL": url,
                       "AGENT_DESKTOP_PW_MCP_URL": f"{url}/pw/mcp",
                       "AGENT_DESKTOP_CUA_MCP_URL": f"{url}/cua/mcp",
                       "AGENT_DESKTOP_VAULT_MCP_URL": f"{url}/vault/mcp"}
    if a.rotate or not have:
        pw, cua = secrets.token_urlsafe(36), secrets.token_urlsafe(36)
        bot.update(AGENT_DESKTOP_PW_MCP_TOKEN=pw, AGENT_DESKTOP_CUA_MCP_TOKEN=cua)
        upload.update(PW_MCP_TOKEN=pw, CUA_MCP_TOKEN=cua)
    if not a.no_vault and (a.rotate or not pub_file.exists()):
        priv_b64, pub = make_keypair(env_file.parent)
        upload["VAULT_PRIVATE_KEY"] = priv_b64
        pub_file.parent.mkdir(parents=True, exist_ok=True)
        pub_file.write_bytes(pub)
        os.chmod(pub_file, 0o644)
        step(f"vault public key -> {pub_file}")
    if a.start_url:
        upload["START_URL"] = a.start_url
    update_env(env_file, bot)
    step(f"bot env updated: {env_file} ({', '.join(bot)})")
    if upload:
        upload_secrets(h, uuid, upload)
    else:
        step("tokens already present (use --rotate to replace)")

    step(h.call("deploy_app", {"uuid": uuid, "force": not a.uuid}).splitlines()[0])
    step("waiting for /healthz (first build takes a few minutes)")
    for _ in range(90):
        try:
            with urllib.request.urlopen(f"{url}/healthz", timeout=10) as r:
                if r.status == 200 and r.read().strip() == b"ok":
                    step(f"ready: {url}")
                    break
        except (urllib.error.URLError, OSError):
            pass
        time.sleep(10)
    else:
        step("not healthy yet; check get_build_logs / get_logs on Handlify")

    print(json.dumps({"uuid": uuid, "url": url, "env_file": str(env_file)}, indent=1))


if __name__ == "__main__":
    main()
