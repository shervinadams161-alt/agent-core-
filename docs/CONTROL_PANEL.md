# Control Panel UI

The Control Panel is a single static HTML prototype (bilingual Persian RTL /
English LTR, warm dark theme):
[`ui/agent-core-control-panel-fa.html`](../ui/agent-core-control-panel-fa.html).

## Open it

Run the API server (see the quick start in the README) and open the
same-origin page:

```sh
# AGENT_CORE_API_TOKEN and AGENT_CORE_OPERATOR_KEY come from your shell/.env,
# never from this repository.
.venv/bin/python -m agent_core serve --port 8430
# then open:
#   http://127.0.0.1:8430/ui/agent-core-control-panel-fa.html
```

The API port defaults to `8430` (`AGENT_CORE_API_PORT`,
`AGENT_CORE_API_HOST`). With the full-workspace Docker stack
(`docker-compose.workspace.yml`) the same port is published on loopback, and
the isolated Chromium desktop is reachable separately over noVNC at
`http://127.0.0.1:6080/vnc.html` (port `6080`, overridable with `NOVNC_PORT`).

Opening the HTML file directly from disk also works, but only as an offline
preview: browsers block cross-origin reads of the API from a `file:` page, so
the status pill stays “offline” in that mode. Use the same-origin URL above
for live data.

## Authentication and secrets

- The page itself is public, like the landing page at `GET /`: it contains no
  data and no credentials. Same-origin serving means no CORS headers are
  added and the existing bearer/operator rules are unchanged.
- To load live data, paste the API token (`AGENT_CORE_API_TOKEN`) into
  Settings → API keys → “اتصال”. The token is kept **only in page memory for
  that tab**: it is never written to browser storage, never logged, and the
  input is cleared after connecting. Use “پاک‌کردن” (clear/disconnect) to
  forget it. The token is never copied to the clipboard by the UI.
- Approval decisions and the budget report additionally need the operator key
  (`AGENT_CORE_OPERATOR_KEY`, sent as `X-Operator-Key`), entered in the same
  in-memory-only way.
- Provider credentials are server-side environment variables only
  (`GEMINI_API_KEY`, `GEMINI_API_KEYS`, `AGENT_CORE_ANTHROPIC_API_KEY`).
  They are never entered in, displayed by, or stored in the UI; the live view
  shows only the server’s `*_configured` booleans and provider health.

## Live-wired versus preview controls

On load the page checks `GET /v1/health` (public) and updates the API status
pill. After connecting with a token it reads, same-origin:

| Control | Live source |
|---|---|
| API status pill | `GET /v1/health` |
| Connection check + default model | `GET /v1/config` |
| Provider/key status (no raw keys) | `GET /v1/providers` |
| Model routing dropdown options | `GET /v1/models` |
| Agents screen live line | `GET /v1/agents` |
| Operations log tab | `GET /v1/events` |
| Approval card (binds a real pending approval) | `GET /v1/approvals`, decision via `POST /v1/approvals/{id}/decision` (operator key required) |
| Budget KPIs and per-model cost | `GET /v1/budget/report` (operator key required) |
| Chat composer (composer screen) | `POST /v1/chat` (single synchronous turn; see below) |
| noVNC button | Link to `http://<page-host>:6080/vnc.html` |

### Live chat

After connecting with the API token above, the chat composer sends each
message to `POST /v1/chat` with the in-memory bearer token and shows the
server's real reply (with the responding model, provider and latency). The
model is the current value of the first model-routing dropdown (the daily
chat row), sent per request — changing that dropdown does not persist any
server routing change. With no token entered, sending shows an inline
message directing you to Settings → API keys and does **not** send anything;
while a reply is in flight the composer is disabled so a message cannot be
submitted twice. Errors are shown as returned (401 wrong/expired token, 400
server provider credentials not configured — e.g. `GEMINI_API_KEY` unset on
the server, 429 rate limited, 503 provider unavailable, network failure);
a failed send never renders a fake reply. The endpoint is stateless and
single-turn: the page keeps the visible transcript in the tab and echoes one
`conversation_id` per tab session, but the server does not persist or
resend chat history. The seeded sample conversation at the top of the chat
pane remains labelled preview content.

To test live Gemini chat locally, configure the key on the **server** only,
start the API, connect in the page, and send `سلام`:

```sh
GEMINI_API_KEY=... .venv/bin/python -m agent_core serve --port 8430
# open http://127.0.0.1:8430/ui/agent-core-control-panel-fa.html ,
# Settings → API keys → enter AGENT_CORE_API_TOKEN → «اتصال», then send «سلام»

# equivalent direct check:
curl -s http://127.0.0.1:8430/v1/chat \
  -H "Authorization: Bearer $AGENT_CORE_API_TOKEN" \
  -H 'Content-Type: application/json' \
  -d '{"message": "سلام", "model": "gemini-3.5-flash-lite"}'
```

Everything else is a clearly labelled preview, because the API has no such
endpoint yet: the isolated terminal/shell and file saving, browser
actions/screenshots inside the page, the mission table (there is no
mission-list endpoint), Telegram channels, persona-memory edits, key-pool
add/toggle/delete (the pool is managed on the server from the environment),
host CPU/RAM/disk gauges, Colab switching, pricing figures, and the
pause-all button. Preview controls say so in place and never claim that a
change was saved or executed on the server.

Model names shown by the UI are the server’s Gemini catalogue
(`gemini-4-hydrogen`, `gemini-4-carbon`, `gemini-4-neon`,
`gemini-3.5-flash-lite`, overridable with `AGENT_CORE_GEMINI_MODELS`), and the
routing-matrix defaults mirror the persona task-model policy in the server
code.
