#!/usr/bin/env python3
"""Hermes launcher: stdio MCP <-> remote agent-desktop MCP (Streamable HTTP).

Usage: bridge.py pw|cua|vault [ENV_FILE]

Reads AGENT_DESKTOP_PW_MCP_URL / _TOKEN and AGENT_DESKTOP_CUA_MCP_URL / _TOKEN from the profile's
.env (ENV_FILE argument, else $AGENT_DESKTOP_ENV_FILE, else $HERMES_HOME/.env, else ~/.hermes/.env) and sends the token only
as an Authorization header. Values are never printed or put in argv.

Why a bridge instead of a plain `url:` entry: the desktop keeps MCP sessions in pod memory, so a
pod restart / redeploy / wake-from-sleep kills the session. The bridge rebuilds it and retries the
call once. `vault` serves this bot's own sealed logins (VAULT_<ITEM>_USER/PASSWORD/ORIGIN in .env).
Needs: python3 with `mcp` and `httpx` (pip install mcp httpx), and the openssl CLI for vault.
"""
import asyncio
import json
import os
import re
import logging
import sys
from pathlib import Path
from urllib.parse import urlparse

sys.path.insert(0, str(Path(__file__).resolve().parent))
import vault_seal  # noqa: E402

import httpx
from mcp import ClientSession, types
from mcp.client.streamable_http import streamablehttp_client
from mcp.server.lowlevel import Server
from mcp.server.stdio import stdio_server

def _default_env_file() -> Path:
    if len(sys.argv) > 2 and sys.argv[2]:
        return Path(sys.argv[2]).expanduser()
    if os.environ.get("AGENT_DESKTOP_ENV_FILE"):
        return Path(os.environ["AGENT_DESKTOP_ENV_FILE"])
    if os.environ.get("HERMES_HOME"):
        return Path(os.environ["HERMES_HOME"]) / ".env"
    return Path.home() / ".hermes/.env"


ENV_FILE = _default_env_file()
logging.getLogger("httpx").setLevel(logging.WARNING)
logging.getLogger("mcp").setLevel(logging.WARNING)


def read_env() -> dict:
    """AGENT_DESKTOP_* / VAULT_* from the process env, overridden by the .env file (re-read per call)."""
    out = {k: v for k, v in os.environ.items() if k.startswith(("AGENT_DESKTOP_", "VAULT_"))}
    try:
        for line in ENV_FILE.read_text().splitlines():
            if "=" in line and not line.lstrip().startswith("#"):
                k, v = line.split("=", 1)
                out[k.strip()] = v.strip().strip('"').strip("'")
    except OSError:
        pass
    return out


def _leaf(e: BaseException) -> BaseException:
    """The SDK wraps transport errors in (nested) ExceptionGroups; return the first real one."""
    group = getattr(__builtins__, "BaseExceptionGroup", None) if not isinstance(__builtins__, dict) else __builtins__.get("BaseExceptionGroup")
    while group and isinstance(e, group) and e.exceptions:
        e = e.exceptions[0]
    return e


class Remote:
    """Owns the remote MCP session in one supervisor task and rebuilds it when it dies.

    The agent-desktop app keeps MCP sessions in pod memory only, so a pod
    restart/redeploy/wake-up kills the session and every later call gets "Session terminated".
    On any protocol-level error a call invalidates the session, the supervisor reconnects,
    and the call is retried once on the fresh session.
    """

    def __init__(self, kind: str, url: str, headers: dict):
        self.kind, self.url, self.headers = kind, url, headers
        self.session = None
        self.init = None
        self.gen = 0
        self.ready = asyncio.Event()
        self.reset = asyncio.Event()
        self.failed = asyncio.Event()
        self.fatal = ""

    def log(self, msg: str) -> None:
        print(f"agent-desktop-{self.kind} {msg}", file=sys.stderr, flush=True)

    async def run(self) -> None:
        backoff = 1
        while True:
            try:
                async with streamablehttp_client(self.url, headers=self.headers, timeout=60, sse_read_timeout=300) as (r, w, _):
                    async with ClientSession(r, w) as s:
                        self.init = await s.initialize()
                        self.session = s
                        self.gen += 1
                        self.reset.clear()
                        self.ready.set()
                        if self.gen > 1:
                            self.log(f"reconnected (session #{self.gen})")
                        backoff = 1
                        await self.reset.wait()
            except asyncio.CancelledError:
                raise
            except Exception as e:  # only type + short text, never headers
                e = _leaf(e)
                status = e.response.status_code if isinstance(e, httpx.HTTPStatusError) else 0
                msg = f"HTTP {status}" if status else str(e)[:200]
                self.log(f"remote session error: {type(e).__name__}: {msg}")
                if status in (401, 403):
                    # wrong/missing token or SSO gate: retrying will not help
                    self.fatal = f"remote MCP refused the token (HTTP {status}); check the URL/token in {ENV_FILE}"
                    self.failed.set()
                    return
                if self.gen == 0:
                    self.failed.set()
            self.ready.clear()
            self.session = None
            await asyncio.sleep(backoff)
            backoff = min(backoff * 2, 30)

    async def wait_ready(self, timeout: float = 60) -> bool:
        if self.fatal:
            return False
        ready = asyncio.create_task(self.ready.wait())
        dead = asyncio.create_task(self._wait_fatal())
        try:
            await asyncio.wait({ready, dead}, timeout=timeout, return_when=asyncio.FIRST_COMPLETED)
        finally:
            ready.cancel(); dead.cancel()
        return self.ready.is_set() and not self.fatal

    async def _wait_fatal(self) -> None:
        while not self.fatal:
            await self.failed.wait()
            if not self.fatal:
                self.failed.clear()

    async def call(self, fn):
        """fn(session) -> awaitable. Retries once on a fresh session after a protocol error."""
        for attempt in (0, 1):
            if not await self.wait_ready(90):
                raise RuntimeError(self.fatal or "agent-desktop remote MCP unreachable (reconnect timed out)")
            s, gen = self.session, self.gen
            try:
                return await fn(s)
            except Exception as e:
                self.log(f"call failed on session #{gen}: {type(e).__name__}: {str(e)[:120]}; reconnecting")
                if gen == self.gen:
                    self.ready.clear()
                    self.reset.set()
                if attempt:
                    raise


async def main(kind: str) -> int:
    env = read_env()
    if kind == "vault":
        # Vault MCP lives on the same app as Playwright and uses the Playwright token.
        # Prefer the dedicated /vault/mcp URL; /pw/mcp?server=vault is the alias for ingresses that
        # only let exact MCP paths skip SSO.
        prefix = "AGENT_DESKTOP_PW_MCP_"
        pw_url = env.get(prefix + "URL", "")
        url = env.get("AGENT_DESKTOP_VAULT_MCP_URL", "") or (pw_url + "?server=vault" if pw_url.endswith("/pw/mcp") else "")
        token = env.get(prefix + "TOKEN", "")
    else:
        prefix = f"AGENT_DESKTOP_{kind.upper()}_MCP_"
        url, token = env.get(prefix + "URL", ""), env.get(prefix + "TOKEN", "")
    if not url or not token:
        print(f"{prefix}URL/{prefix}TOKEN not set in {ENV_FILE} yet (fill via credential form)", file=sys.stderr)
        return 1
    u = urlparse(url)
    if u.scheme != "https" and not (u.scheme == "http" and u.hostname in ("127.0.0.1", "localhost")):
        print(f"{prefix}URL must be https (plain http only for localhost tests)", file=sys.stderr)
        return 1
    headers = {"Authorization": f"Bearer {token}"}

    remote = Remote(kind, url, headers)
    sup = asyncio.create_task(remote.run())
    try:
        ok = await remote.wait_ready(90)
        if not ok:
            print(f"agent-desktop-{kind} bridge failed: {remote.fatal or 'remote MCP not reachable'}", file=sys.stderr)
            return 1
        init = remote.init

        if kind == "vault":
            return await serve_vault(remote, init)

        server = Server(f"agent-desktop-{kind}", instructions=getattr(init, "instructions", None))

        @server.list_tools()
        async def _list_tools() -> list[types.Tool]:
            async def fetch(s):
                tools, cursor = [], None
                while True:
                    res = await s.list_tools(cursor=cursor) if cursor else await s.list_tools()
                    tools.extend(res.tools)
                    cursor = res.nextCursor
                    if not cursor:
                        return tools
            return await remote.call(fetch)

        @server.call_tool(validate_input=False)
        async def _call_tool(name: str, arguments: dict):
            # audit line to mcp-stderr.log: tool name + target URL only (no typed text, no secrets)
            tgt = (arguments or {}).get("url", "")
            print(f"agent-desktop-{kind} call {name}{' ' + str(tgt)[:200] if tgt else ''}", file=sys.stderr, flush=True)
            return await remote.call(lambda s: s.call_tool(name, arguments or {}))  # CallToolResult passes through

        async with stdio_server() as (sr, sw):
            await server.run(sr, sw, server.create_initialization_options())
        return 0
    finally:
        sup.cancel()


VAULT_KEY = re.compile(r"^VAULT_([A-Z0-9_]+?)_(USER|PASSWORD|ORIGIN)$")


def local_vault() -> dict:
    """Items from this bot's .env (filled through the credential form). Re-read on every call."""
    items: dict = {}
    for k, v in read_env().items():
        m = VAULT_KEY.match(k)
        if m and v:
            items.setdefault(m.group(1).lower(), {})[m.group(2).lower()] = v
    out = {}
    for name, it in items.items():
        try:
            u = urlparse(it.get("origin", ""))
            if u.scheme != "https" or not u.netloc:
                continue
            it["origin"] = f"https://{u.netloc}"
            out[name] = it
        except ValueError:
            continue
    return out


def _text(msg: str, err: bool = False) -> types.CallToolResult:
    return types.CallToolResult(content=[types.TextContent(type="text", text=msg)], isError=err)


async def serve_vault(remote: "Remote", init) -> int:
    server = Server("agent-desktop-vault", instructions="Saved logins for the agent-desktop browser. Values are never shown.")
    tools = [
        types.Tool(name="vault_list", description="List saved logins (item name, site origin, which fields exist). Never returns values. "
                   "Items come from this bot's credential form (VAULT_<ITEM>_USER / _PASSWORD / _ORIGIN) and from the desktop itself.",
                   inputSchema={"type": "object", "properties": {}, "additionalProperties": False}),
        types.Tool(name="vault_fill", description="Type a saved login value into the open login form of the agent-desktop browser. "
                   "Navigate to the item's site first; refused on any other site. The value is never shown to you "
                   "(snapshots show [vault:item.field]). Fill user, then password, then click the login button yourself.",
                   inputSchema={"type": "object", "properties": {
                       "item": {"type": "string", "description": "Item name from vault_list"},
                       "field": {"type": "string", "enum": ["user", "password"]},
                       "selector": {"type": "string", "description": "Optional CSS selector of the input"}},
                       "required": ["item", "field"], "additionalProperties": False}),
    ]

    @server.list_tools()
    async def _list_tools() -> list[types.Tool]:
        return tools

    @server.call_tool(validate_input=False)
    async def _call_tool(name: str, arguments: dict):
        args = arguments or {}
        local = local_vault()
        if name == "vault_list":
            items = [{"item": n, "origin": it["origin"], "user": bool(it.get("user")), "password": bool(it.get("password")),
                      "source": "bot"} for n, it in sorted(local.items())]
            try:
                r = await remote.call(lambda s: s.call_tool("vault_list", {}))
                for x in json.loads(r.content[0].text).get("items", []):
                    if x.get("item") not in local:
                        items.append({**x, "source": "desktop"})
            except Exception:
                pass
            print(f"agent-desktop-vault call vault_list ({len(items)} items)", file=sys.stderr, flush=True)
            return _text(json.dumps({"items": items}))
        if name == "vault_fill":
            item = str(args.get("item", "")).lower()
            field = str(args.get("field", ""))
            print(f"agent-desktop-vault call vault_fill item={item} field={field}", file=sys.stderr, flush=True)
            it = local.get(item)
            if not it:
                return await remote.call(lambda s: s.call_tool("vault_fill", args))  # desktop-side item, if any
            if field not in ("user", "password") or not it.get(field):
                return _text(f"vault item '{item}' has no {field}; ask an editor to fill VAULT_{item.upper()}_{field.upper()} "
                             "through the credential form", True)
            val = it[field]
            if not vault_seal.is_sealed(val):
                # plaintext still in .env: seal it now (needs the public key), never send plaintext
                vault_seal.seal_env_file(ENV_FILE)
                it = local_vault().get(item, {})
                val = it.get(field, "")
                if not vault_seal.is_sealed(val):
                    return _text(f"vault item '{item}' is not sealed yet (is VAULT_{item.upper()}_ORIGIN filled and AGENT_DESKTOP_VAULT_PUB present?)", True)
            payload = {"item": item, "field": field, "value_enc": val}
            if args.get("selector"):
                payload["selector"] = str(args["selector"])
            return await remote.call(lambda s: s.call_tool("vault_fill_value", payload))
        return _text(f"unknown tool {name}", True)

    async with stdio_server() as (sr, sw):
        await server.run(sr, sw, server.create_initialization_options())
    return 0


if __name__ == "__main__":
    if len(sys.argv) not in (2, 3) or sys.argv[1] not in ("pw", "cua", "vault"):
        print("usage: bridge.py pw|cua|vault [ENV_FILE]", file=sys.stderr)
        sys.exit(2)
    try:
        sys.exit(asyncio.run(main(sys.argv[1])))
    except Exception as e:  # keep secrets out: only the exception type + status text
        msg = str(e)
        if isinstance(e, httpx.HTTPStatusError):
            msg = f"HTTP {e.response.status_code}"
        print(f"agent-desktop-{sys.argv[1]} bridge failed: {type(e).__name__}: {msg[:200]}", file=sys.stderr)
        sys.exit(1)
