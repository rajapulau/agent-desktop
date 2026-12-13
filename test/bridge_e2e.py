#!/usr/bin/env python3
"""End-to-end test: Hermes bridge.py -> gateway.js -> fake upstream MCP.

Checks: tools list + call through the token-gated gateway, reconnect after the upstream restarts
(simulated pod restart), vault_list from the bot .env without values, sealed vault_fill reaching the
gateway (which accepts the seal and only then fails on the missing browser), wrong token refused.

Run: python3 test/bridge_e2e.py   (needs node, openssl, and python with `mcp>=1.10,<2` + httpx)
"""
import asyncio
import base64
import os
import secrets
import socket
import subprocess
import sys
import tempfile
import time
from pathlib import Path

from mcp import ClientSession, StdioServerParameters
from mcp.client.stdio import stdio_client

ROOT = Path(__file__).resolve().parents[1]
PY = sys.executable


def free_port():
    s = socket.socket()
    s.bind(("127.0.0.1", 0))
    p = s.getsockname()[1]
    s.close()
    return p


def wait_port(port, t=20):
    end = time.time() + t
    while time.time() < end:
        try:
            socket.create_connection(("127.0.0.1", port), 0.5).close()
            return
        except OSError:
            time.sleep(0.2)
    raise RuntimeError(f"port {port} not up")


def keypair(d: Path):
    pem = subprocess.run(["openssl", "genpkey", "-algorithm", "RSA", "-pkeyopt", "rsa_keygen_bits:3072"], capture_output=True, check=True).stdout
    der = subprocess.run(["openssl", "pkcs8", "-topk8", "-nocrypt", "-outform", "DER"], input=pem, capture_output=True, check=True).stdout
    pub = subprocess.run(["openssl", "pkey", "-inform", "DER", "-pubout", "-outform", "DER"], input=der, capture_output=True, check=True).stdout
    (d / "agent_desktop_vault_pub.der").write_bytes(pub)
    return base64.b64encode(der).decode()


async def session(kind, env, env_file=None):
    args = [str(ROOT / "hermes" / "bridge.py"), kind] + ([str(env_file)] if env_file else [])
    params = StdioServerParameters(command=PY, args=args, env=env)
    return stdio_client(params)


async def run():
    d = Path(tempfile.mkdtemp())
    up, gw = free_port(), free_port()
    token = secrets.token_urlsafe(32)
    priv = keypair(d)
    envf = d / ".env"
    envf.write_text(
        f"AGENT_DESKTOP_PW_MCP_URL=http://127.0.0.1:{gw}/pw/mcp\nAGENT_DESKTOP_PW_MCP_TOKEN={token}\n"
        f"AGENT_DESKTOP_VAULT_MCP_URL=http://127.0.0.1:{gw}/vault/mcp\n"
        "VAULT_DEMO_ORIGIN=https://login.example.com\nVAULT_DEMO_USER=alice\nVAULT_DEMO_PASSWORD=PlainS3cret!\n")
    os.chmod(envf, 0o600)

    upstream = subprocess.Popen([PY, str(ROOT / "test" / "fake_upstream.py"), str(up)], stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
    gateway = subprocess.Popen(["node", str(ROOT / "gateway.js")], env={**os.environ, "PORT": str(gw), "PLAYWRIGHT_MCP_PORT": str(up),
                               "CUA_MCP_PORT": str(up), "PW_MCP_TOKEN": token, "VNC_WEB_PORT": "1", "CDP_PORT": "1",
                               "VAULT_PRIVATE_KEY": priv}, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
    ok = []
    try:
        wait_port(up); wait_port(gw)
        env = {"PATH": os.environ["PATH"], "AGENT_DESKTOP_ENV_FILE": str(envf)}

        async with await session("pw", env) as (r, w):
            async with ClientSession(r, w) as s:
                await s.initialize()
                names = [t.name for t in (await s.list_tools()).tools]
                assert names == ["echo"], names
                res = await s.call_tool("echo", {"text": "one"})
                assert res.content[0].text == "echo:one", res
                ok.append("pw: list + call through gateway")

                upstream.terminate(); upstream.wait()
                upstream = subprocess.Popen([PY, str(ROOT / "test" / "fake_upstream.py"), str(up)], stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
                wait_port(up)
                res = await s.call_tool("echo", {"text": "two"})
                assert res.content[0].text == "echo:two", res
                ok.append("pw: reconnect after upstream restart")

        # vault: .env path passed as argv (the way config.example.yaml does it), not via env var
        async with await session("vault", {"PATH": os.environ["PATH"]}, envf) as (r, w):
            async with ClientSession(r, w) as s:
                await s.initialize()
                res = await s.call_tool("vault_list", {})
                txt = res.content[0].text
                assert '"item": "demo"' in txt and "alice" not in txt and "PlainS3cret" not in txt, txt
                ok.append("vault: list without values")
                res = await s.call_tool("vault_fill", {"item": "demo", "field": "password"})
                txt = res.content[0].text
                assert "PlainS3cret" not in txt, txt
                assert "decrypt" not in txt and "only accepts encrypted" not in txt and "does not match" not in txt, txt
                ok.append(f"vault: sealed fill accepted by gateway (then: {txt[:70]!r})")
        body = envf.read_text()
        assert "PlainS3cret" not in body and "VAULT_DEMO_PASSWORD=enc:v1:" in body
        ok.append("vault: plaintext sealed in .env before use")

        bad = d / "bad.env"
        bad.write_text(envf.read_text().replace(token, "x" * 40))
        p = subprocess.run([PY, str(ROOT / "hermes" / "bridge.py"), "pw"], env={**env, "AGENT_DESKTOP_ENV_FILE": str(bad)},
                           input=b"", capture_output=True, timeout=120)
        assert p.returncode != 0 and b"401" in p.stderr, p.stderr[-300:]
        ok.append("wrong token: refused (401)")
    finally:
        upstream.terminate(); gateway.terminate()
    for o in ok:
        print("PASS", o)


if __name__ == "__main__":
    asyncio.run(run())
