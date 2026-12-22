"""Persistent Playwright/Chromium browser session manager with safety guards.

Supports interactive desktop viewing via noVNC for manual login, 2FA, and
CAPTCHA takeover while persisting cookies/sessions in ``profile_dir``.
Never logs raw cookies, passwords, or auth headers.
"""

from __future__ import annotations

from collections.abc import Callable, Mapping
from dataclasses import dataclass, field
from pathlib import Path
from types import MappingProxyType
from typing import Any
from urllib.parse import urlparse

DriverFactory = Callable[["BrowserConfig"], Any]


def _default_playwright_driver(config: BrowserConfig) -> Any:
    """Lazy Playwright launcher so importing this module never requires Playwright."""
    from playwright.sync_api import sync_playwright  # type: ignore[import-not-found]

    pw = sync_playwright().start()
    context = pw.chromium.launch_persistent_context(
        user_data_dir=str(config.profile_dir),
        headless=config.headless,
        viewport={"width": config.viewport_width, "height": config.viewport_height},
        args=["--no-sandbox", "--disable-dev-shm-usage"],
    )
    return _PlaywrightBundle(playwright=pw, context=context)


class _PlaywrightBundle:
    def __init__(self, *, playwright: Any, context: Any) -> None:
        self._pw = playwright
        self.context = context

    def get_page(self) -> Any:
        pages = getattr(self.context, "pages", None) or []
        return pages[0] if pages else self.context.new_page()

    def close(self) -> None:
        try:
            self.context.close()
        finally:
            self._pw.stop()


@dataclass(frozen=True, slots=True)
class BrowserConfig:
    """Immutable configuration for :class:`BrowserSessionManager`."""

    profile_dir: str | Path
    headless: bool = False
    viewport_width: int = 1280
    viewport_height: int = 800
    display: str = ":99"
    novnc_url: str = "http://127.0.0.1:6080/vnc.html"
    timeout_ms: int = 30_000
    allowed_domains: tuple[str, ...] = ()
    blocked_schemes: tuple[str, ...] = ("file", "javascript", "chrome", "data")

    def __post_init__(self) -> None:
        object.__setattr__(self, "profile_dir", Path(self.profile_dir))
        object.__setattr__(
            self,
            "allowed_domains",
            tuple(
                str(d).strip().lower().lstrip(".") for d in self.allowed_domains if str(d).strip()
            ),
        )
        object.__setattr__(
            self,
            "blocked_schemes",
            tuple(
                str(s).strip().lower().rstrip(":") for s in self.blocked_schemes if str(s).strip()
            ),
        )

    def validate(self) -> None:
        if self.viewport_width < 200 or self.viewport_height < 200:
            raise ValueError("viewport dimensions must be >= 200px")
        if self.timeout_ms <= 0:
            raise ValueError("timeout_ms must be > 0")
        if not self.novnc_url.startswith(("http://", "https://")):
            raise ValueError("novnc_url must start with http:// or https://")


@dataclass(frozen=True, slots=True)
class BrowserActionResult:
    """Structured result of one browser action."""

    action: str
    ok: bool
    status: str
    url: str | None = None
    title: str | None = None
    data: Mapping[str, Any] = field(default_factory=dict)
    message: str = ""
    novnc_url: str | None = None

    def __post_init__(self) -> None:
        object.__setattr__(self, "data", MappingProxyType(dict(self.data)))

    def to_dict(self) -> dict[str, Any]:
        return {
            "action": self.action,
            "ok": self.ok,
            "status": self.status,
            "url": self.url,
            "title": self.title,
            "data": dict(self.data),
            "message": self.message,
            "novnc_url": self.novnc_url,
        }


class BrowserSessionManager:
    """Manages one persistent Chromium browser session with safe action guards."""

    def __init__(
        self,
        config: BrowserConfig,
        *,
        driver_factory: DriverFactory | None = None,
    ) -> None:
        config.validate()
        self._config = config
        self._driver_factory = driver_factory or _default_playwright_driver
        self._bundle: Any | None = None
        self._page: Any | None = None

    @property
    def config(self) -> BrowserConfig:
        return self._config

    @property
    def is_open(self) -> bool:
        return self._bundle is not None

    def _ensure_page(self) -> Any:
        if self._bundle is None:
            Path(self._config.profile_dir).mkdir(parents=True, exist_ok=True)
            self._bundle = self._driver_factory(self._config)
            if hasattr(self._bundle, "get_page"):
                self._page = self._bundle.get_page()
            elif hasattr(self._bundle, "pages"):
                pages = self._bundle.pages
                self._page = pages[0] if pages else self._bundle.new_page()
            else:
                self._page = self._bundle
        return self._page

    def validate_url(self, url: str) -> tuple[bool, str]:
        raw = (url or "").strip()
        if not raw:
            return False, "URL cannot be empty"
        parsed = urlparse(raw)
        scheme = parsed.scheme.lower()
        if not scheme:
            return False, "URL must include an explicit scheme (http or https)"
        if scheme in self._config.blocked_schemes:
            return False, f"blocked URL scheme '{scheme}'"
        if scheme not in ("http", "https"):
            return False, f"unsupported URL scheme '{scheme}' (only http/https allowed)"
        host = (parsed.hostname or "").lower()
        if not host:
            return False, "URL must include a hostname"
        if self._config.allowed_domains and not any(
            host == d or host.endswith(f".{d}") for d in self._config.allowed_domains
        ):
            return False, f"domain '{host}' is not in allowed_domains"
        return True, ""

    def open_url(self, url: str) -> BrowserActionResult:
        allowed, reason = self.validate_url(url)
        if not allowed:
            return BrowserActionResult(
                action="open_url",
                ok=False,
                status="blocked",
                url=None,
                message=reason,
            )
        page = self._ensure_page()
        page.goto(url, timeout=self._config.timeout_ms)
        return BrowserActionResult(
            action="open_url",
            ok=True,
            status="completed",
            url=getattr(page, "url", url),
            title=page.title() if hasattr(page, "title") else None,
            message="navigated",
        )

    def get_page_state(self) -> BrowserActionResult:
        page = self._ensure_page()
        return BrowserActionResult(
            action="get_page_state",
            ok=True,
            status="completed",
            url=getattr(page, "url", None),
            title=page.title() if hasattr(page, "title") else None,
            data={"profile_dir": str(self._config.profile_dir)},
            message="ok",
        )

    def click(self, selector: str) -> BrowserActionResult:
        page = self._ensure_page()
        page.click(selector, timeout=self._config.timeout_ms)
        return BrowserActionResult(
            action="click",
            ok=True,
            status="completed",
            url=getattr(page, "url", None),
            data={"selector": selector},
            message="clicked",
        )

    def fill(
        self,
        selector: str,
        value: str,
        *,
        sensitive: bool = False,
    ) -> BrowserActionResult:
        page = self._ensure_page()
        page.fill(selector, value, timeout=self._config.timeout_ms)
        recorded = "[REDACTED]" if sensitive else value
        return BrowserActionResult(
            action="fill",
            ok=True,
            status="completed",
            url=getattr(page, "url", None),
            data={"selector": selector, "value": recorded, "sensitive": sensitive},
            message="filled",
        )

    def wait_for_selector(
        self, selector: str, *, timeout_ms: int | None = None
    ) -> BrowserActionResult:
        page = self._ensure_page()
        page.wait_for_selector(selector, timeout=timeout_ms or self._config.timeout_ms)
        return BrowserActionResult(
            action="wait_for_selector",
            ok=True,
            status="completed",
            url=getattr(page, "url", None),
            data={"selector": selector},
            message="visible",
        )

    def screenshot(self, path: str | Path) -> BrowserActionResult:
        page = self._ensure_page()
        dest = Path(path)
        dest.parent.mkdir(parents=True, exist_ok=True)
        page.screenshot(path=str(dest))
        return BrowserActionResult(
            action="screenshot",
            ok=True,
            status="completed",
            url=getattr(page, "url", None),
            data={"path": str(dest)},
            message="saved screenshot",
        )

    def request_human_takeover(self, reason: str) -> BrowserActionResult:
        """Pause automation and expose the noVNC URL for manual login/2FA/CAPTCHA."""
        url = getattr(self._page, "url", None) if self._page is not None else None
        title = (
            self._page.title()
            if (self._page is not None and hasattr(self._page, "title"))
            else None
        )
        return BrowserActionResult(
            action="request_human_takeover",
            ok=True,
            status="awaiting_human",
            url=url,
            title=title,
            novnc_url=self._config.novnc_url,
            data={"reason": reason, "display": self._config.display},
            message=f"Paused for human takeover via noVNC: {reason}",
        )

    def close(self) -> None:
        if self._bundle is not None:
            bundle = self._bundle
            self._bundle = None
            self._page = None
            if hasattr(bundle, "close"):
                bundle.close()


__all__ = [
    "BrowserActionResult",
    "BrowserConfig",
    "BrowserSessionManager",
    "DriverFactory",
]
