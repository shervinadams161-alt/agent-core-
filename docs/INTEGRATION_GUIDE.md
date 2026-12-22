# Full Workspace v2 — Integration Guide

Self-contained, purely additive upgrade on top of `agent-core-portable-workspace.zip` (v1). Leaves the lightweight API container (`Dockerfile`, `docker-compose.yml`) and all existing `agent_core` files untouched.

## Capabilities
- **Real Chromium + Playwright** (`agent_core/execution/browser.py`) with persistent profile dir (`/data/workspace_data/browser_profile`) so cookies and sessions survive restarts.
- **Virtual Desktop + noVNC** (`Xvfb`, `fluxbox`, `x11vnc`, `websockify`) launched by `scripts/start_workspace_desktop.sh` and exposed safely on `127.0.0.1:6080` for manual login, 2FA, and CAPTCHA takeover.
- **Coding Tools** (`agent_core/execution/coding_tools.py`) — `git`, `node`/`npm`, Python venv/shell helpers pinned strictly inside the workspace root (blocks path traversal).
- **v1 Execution Layer Included** (`interface.py`, `probe.py`, `backends.py`, `router.py`) so this zip is completely self-contained.

## Quickstart (on a Docker host)
```bash
# Optional: set VNC_PASSWORD and API keys in .env (never baked into image)
docker compose -f docker-compose.workspace.yml up --build -d
```
1. Open **`http://127.0.0.1:6080/vnc.html`** in your browser to view the Chromium desktop.
2. When `BrowserSessionManager.request_human_takeover("Complete login/2FA")` is returned, log in manually in noVNC.
3. Cookies and session data persist in `./workspace_data/browser_profile` on your host.

## Wiring Example
```python
from agent_core.execution import (
    BrowserConfig,
    BrowserSessionManager,
    ColabBackend,
    ExecutionRouter,
    LocalSandboxBackend,
    ResourceProbe,
    detect_installed_tools,
)

browser = BrowserSessionManager(
    BrowserConfig(
        profile_dir="/data/workspace_data/browser_profile",
        headless=False,
        allowed_domains=("github.com", "example.com"),
        novnc_url="http://127.0.0.1:6080/vnc.html",
    )
)
res = browser.open_url("https://github.com")
takeover = browser.request_human_takeover("Sign in / complete 2FA")
print(takeover.novnc_url)
```

## Security Notes
- noVNC and API ports bind to `127.0.0.1` by default (never `0.0.0.0` on host).
- No hardcoded passwords or API keys; `VNC_PASSWORD` is read from env if set, and `fill(..., sensitive=True)` redacts values from returned results.
- `BrowserSessionManager.validate_url()` blocks `file://`, `javascript://`, `chrome://`, and `data://` schemes plus disallowed domains.
- Note: Building the full Docker image with real Chromium + Playwright requires a Docker host (not executed in the sandbox VM).

## Verification Commands
```bash
python3 -m py_compile agent_core/execution/*.py tests/unit/test_full_workspace_v2.py tests/unit/test_execution_backends.py
bash -n scripts/start_workspace_desktop.sh
python3 -m unittest tests/unit/test_full_workspace_v2.py tests/unit/test_execution_backends.py -v
docker compose -f docker-compose.workspace.yml config
```
