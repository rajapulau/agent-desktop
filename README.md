# agent-desktop

Lightweight per-user browser desktop for AI agents: Xvfb + x11vnc + noVNC + Chromium.

- One HTTP port (3000): noVNC web client + WebSocket. TLS is terminated by the reverse proxy.
- No UDP, no video encoding (VNC sends only changed regions), so low CPU.
- Chromium profile in /home/agent/profile (mount a volume to persist logins).
- CDP (Playwright) on 127.0.0.1:9222 inside the container, not exposed yet.
- Protect the URL with SSO/auth at the proxy: VNC itself has no password.

## Hybrid agent control (MCP, Streamable HTTP) - single port, token-gated

Only `$PORT` (3000) is exposed; it is served by `gateway.js`:

| Path | Target | Auth |
|------|--------|------|
| `/` | noVNC web UI (websockify on 127.0.0.1:6080) | proxy SSO (platform access control) |
| `/pw/mcp` | Playwright MCP (127.0.0.1:8931) | `Authorization: Bearer $PW_MCP_TOKEN` |
| `/cua/mcp` | cua-driver MCP (127.0.0.1:8932, via supergateway) | `Authorization: Bearer $CUA_MCP_TOKEN` |
| `/vault/mcp` | built-in vault MCP (alias `/pw/mcp?server=vault`) | Bearer `PW_MCP_TOKEN` |
| `/control/*` | Watching / Take control lock | proxy SSO |
| `/healthz` | `ok` | none |

- Tokens are compared in constant time; wrong/missing token -> 401. A token that is unset or shorter than 24 chars keeps that MCP stopped (route answers 503).
- Node 24 is copied from `node:24.22.2-trixie-slim` pinned by digest (no Debian Node 20).
- cua-driver is a pinned release tarball verified with SHA256 (`CUA_DRIVER_VERSION`, `CUA_DRIVER_SHA256` build args).
- `ENABLE_MCP=0` runs only the desktop. Use `delivery_mode: "foreground"` for cua on Chromium.
- Mount a volume on `/home/agent/profile` and run ONE replica to keep browser logins.

## Proxy behaviour and tests

- `gateway.js` strips hop-by-hop headers in both directions (`Connection` and every header it lists, `Keep-Alive`, `TE`, `Trailer`, `Transfer-Encoding`, `Upgrade`, `Proxy-Connection`, `Proxy-Authorization`) and opens a fresh upstream socket per request. Forwarding an ingress `Connection: close` used to break the next request (alternating empty 400s).
- MCP access log on stdout: time, route, method, client IP, status. No headers, tokens or bodies.
- Gateway tests cover 401 without/with a wrong token, 503 when unset, hop-by-hop stripping, 100 sequential + 20 parallel requests.

## Deploy one desktop per Hermes profile (Handlify template)

One app per bot/profile: its own tokens, vault key, browser profile and access list. Never share a
desktop or its tokens between profiles.

### 1. Provision (on the bot host)

```sh
export HANDLIFY_API_KEY=...          # app owner's Handlify key
python3 scripts/handlify_provision.py \
  --name agent-desktop-<profile> \
  --env-file ~/.hermes/profiles/<profile>/.env \
  --access team --allow "alice@example.com, bob@example.com"   # or --access private (owner only)
```

The script creates the app from this repo (Dockerfile, port 3000) and applies the settings below.
It generates `PW_MCP_TOKEN`, `CUA_MCP_TOKEN` and an RSA-3072 vault keypair **on the bot host**,
writes the client side to the profile `.env` (mode 600), uploads the server side with a one-time
`create_secrets_token`, and shreds the temp files. No value is printed or passed in argv.
`--rotate` replaces tokens and keys on both sides. `--uuid` reconfigures an existing app.

| Setting | Value | Why |
|---------|-------|-----|
| `set_autoscaling` | 1..1 | MCP sessions and the Take-control lock live in pod memory |
| `set_storage` | 10 GiB on `/home/agent/profile`, uid 1000 | browser logins survive restarts (10 GiB is the platform minimum; `--disk-gi 0` = none) |
| `set_resources` | 2 CPU / 2 GiB | Chromium |
| `set_public_paths` | `/pw/mcp`, `/cua/mcp`, `/vault/mcp`, `/healthz` | MCP clients cannot do SSO; the gateway checks the Bearer token itself |
| `set_access` | `private` / `team` / `company` | who may open the noVNC page. **Never `public`**: noVNC has no auth of its own |

Bot `.env` after provisioning: `AGENT_DESKTOP_URL`, `AGENT_DESKTOP_{PW,CUA,VAULT}_MCP_URL`,
`AGENT_DESKTOP_{PW,CUA}_MCP_TOKEN`, plus `agent_desktop_vault_pub.der` next to the `.env`.
App secrets: `PW_MCP_TOKEN`, `CUA_MCP_TOKEN`, `VAULT_PRIVATE_KEY`, optional `START_URL`.

### 2. Connect the Hermes profile

- Copy `hermes/bridge.py` and `hermes/vault_seal.py` to the bot host, make a venv with
  `pip install -r hermes/requirements.txt` (MCP Python SDK 1.x).
- Add the `mcp_servers` block from `hermes/config.example.yaml` to the profile's `config.yaml`, then
  `HERMES_HOME=~/.hermes/profiles/<profile> hermes mcp test agent_desktop_pw`.
- Paste `hermes/SOUL.snippet.md` into the profile's SOUL.md and fill in the allowed sites/people.
- Saved logins: the owner fills `VAULT_<ITEM>_ORIGIN`, `_USER`, `_PASSWORD` into the profile `.env`
  through the credential form. The bridge seals them with the public key before first use
  (or run `python3 vault_seal.py <env-file>`), so the bot host only keeps ciphertext.

Why the bridge: a pod restart, redeploy or wake-from-sleep drops the MCP session. `bridge.py` rebuilds
it and retries the call once; a plain `url:` entry (option B in the example) needs `/reload mcp`.
It stops right away on 401/403 (wrong token or SSO gate) instead of retrying.

### 3. Security notes

- Whoever holds an MCP token acts as whatever account is logged in to the browser. Use service or
  read-only accounts, keep tokens only in the bot `.env`, rotate with `--rotate`.
- The browser session is shared by everyone who talks to the bot: scope the sites in the SOUL.
- Anti-bot sites may detect CDP; let a human do login/2FA through Take control, prefer official APIs.

### Tests

`node --test test/gateway.test.js` (gateway) and `python3 test/bridge_e2e.py` (bridge -> gateway ->
fake MCP: tools, reconnect after restart, sealed vault fill, 401 on a wrong token). CI runs both.

## Watching / Take control (token mode)

- The noVNC page opens in **Watching** mode (view only). **Take control** gives the human mouse/keyboard; while a human holds control the gateway answers every agent `tools/call` (Playwright, cua and vault) with an error telling the agent to wait, so human and agent never fight over the browser. **Release** hands it back; it also auto-releases after `CONTROL_IDLE_SEC` (default 300) without human input.
- Endpoints (behind the platform SSO like noVNC): `GET /control/state`, `POST /control/take|release|ping` (need header `X-Agent-Desktop: 1`). The SSO email header, when present, is recorded as the holder and logged.
- Legacy mode has no `/control`; the page then stays fully interactive as before.

## Vault (token mode)

- Two sources of logins: the bot's own sealed items (recommended, via `hermes/bridge.py vault`), or app secrets `VAULT_<ITEM>_USER`, `VAULT_<ITEM>_PASSWORD`, `VAULT_<ITEM>_ORIGIN` (https origin, required; items without it are ignored).
- `/vault/mcp`, also reachable as `/pw/mcp?server=vault` for ingresses that only bypass SSO on exact MCP paths (Bearer `PW_MCP_TOKEN`), is a small MCP server with `vault_list` (names, origin, which fields exist; never values) and `vault_fill(item, field, selector?)`. Fill types via CDP into a tab whose **current origin equals the item origin**, refuses passwords into non-password inputs and refuses while a human holds control.
- Every MCP response leaving the gateway is scrubbed: vault values (raw and JSON-escaped) are replaced with `[vault:item.field]`, so snapshots/evaluate output never show them to the agent. Logs record item/field/origin only.
- 2FA/captcha stay manual through Take control.

### Encrypted vault values (recommended)

Set `VAULT_PRIVATE_KEY` (base64 DER PKCS#8 RSA-3072) as an app secret. The matching public key goes to the bot.
The bot stores each login as `enc:v1:<base64 RSA-OAEP-SHA256({o: origin, f: field, v: value})>`, so its server holds
only ciphertext. With the key set, `vault_fill_value` accepts only `value_enc`; origin and field come from inside the
seal (a copied ciphertext cannot be typed into another site/field). Plaintext `value` is refused.
