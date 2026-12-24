"""Playwright-based browser tool for agent UI verification (optional dependency).

Actions are exposed as a single `browser` tool with an `action` parameter, or as
separate convenience helpers. If Playwright (or a browser binary) is not installed,
every call raises BrowserUnavailable with a clear message so agents can fall back
to HTTP checks honestly.

Features:
- egress allowlist enforced before any navigation/request
- desktop + mobile viewport presets (or custom width/height)
- DOM/accessibility snapshot (roles + names + text), console errors, page errors
- screenshots saved under <workspace>/artifacts/ (uploaded as attempt artifacts)
- basic interactions: click, fill, press, wait_for, select, eval (safe read-only JS)
"""

from __future__ import annotations

import os
import re
import time
from typing import Any
from urllib.parse import urljoin


class BrowserError(Exception):
    def __init__(self, message: str, code: str = "browser_error"):
        super().__init__(message)
        self.code = code
        self.message = message


class BrowserUnavailable(BrowserError):
    def __init__(self, message: str):
        super().__init__(message, code="browser_unavailable")


VIEWPORTS: dict[str, dict[str, Any]] = {
    "desktop": {"width": 1280, "height": 800, "device_scale_factor": 1, "is_mobile": False},
    "mobile": {"width": 390, "height": 844, "device_scale_factor": 2, "is_mobile": True, "has_touch": True},
    "tablet": {"width": 768, "height": 1024, "device_scale_factor": 2, "is_mobile": True, "has_touch": True},
}

_SLUG_RE = re.compile(r"[^a-zA-Z0-9._-]+")


def _slug(value: str) -> str:
    s = _SLUG_RE.sub("-", value or "page").strip("-")
    return (s or "page")[:60]


def check_egress(url: str, allowlist: list[str]) -> None:
    """Raise BrowserError if url is not permitted by the allowlist."""
    if not isinstance(url, str) or not url.strip():
        raise BrowserError("url is required", "invalid_url")
    url = url.strip()
    if not (url.startswith("http://") or url.startswith("https://")):
        raise BrowserError("only http(s) URLs are allowed", "invalid_url")
    allowed = [str(x).rstrip("/") for x in (allowlist or []) if str(x).strip()]
    if not allowed:
        raise BrowserError("browser egress allowlist is empty; refusing navigation", "egress_blocked")
    if not any(url == prefix or url.startswith(prefix + "/") or url.startswith(prefix + "?") for prefix in allowed):
        raise BrowserError(f"url not in browser egress allowlist: {url}", "egress_blocked")


class BrowserSession:
    """One Playwright browser session bound to a workspace for artifact screenshots."""

    def __init__(self, workspace: str, allowlist: list[str] | None = None, *, timeout_ms: int = 30000):
        self.workspace = os.path.realpath(workspace)
        self.allowlist = list(allowlist or [])
        self.timeout_ms = int(timeout_ms)
        self._pw = None
        self._browser = None
        self._context = None
        self._page = None
        self.console: list[dict[str, str]] = []
        self.page_errors: list[str] = []
        self.screenshots: list[str] = []
        self.blocked_requests: list[dict[str, str]] = []

    # -- lifecycle --------------------------------------------------------
    def _ensure(self) -> None:
        if self._page is not None:
            return
        try:
            from playwright.sync_api import sync_playwright  # type: ignore
        except Exception as exc:  # noqa: BLE001
            raise BrowserUnavailable(f"Playwright not installed: {exc}")
        try:
            self._pw = sync_playwright().start()
            self._browser = self._pw.chromium.launch(headless=True)
        except Exception as exc:  # noqa: BLE001
            self.close()
            raise BrowserUnavailable(f"Playwright browser launch failed: {exc}")
        self._new_context("desktop")

    def _new_context(self, viewport: str = "desktop", width: int | None = None, height: int | None = None) -> None:
        preset = dict(VIEWPORTS.get(viewport, VIEWPORTS["desktop"]))
        if width:
            preset["width"] = int(width)
        if height:
            preset["height"] = int(height)
        if self._context is not None:
            try:
                self._context.close()
            except Exception:
                pass
        ctx_kwargs: dict[str, Any] = {
            "viewport": {"width": int(preset["width"]), "height": int(preset["height"])},
            "device_scale_factor": preset.get("device_scale_factor", 1),
            "is_mobile": bool(preset.get("is_mobile", False)),
            "has_touch": bool(preset.get("has_touch", False)),
        }
        self._context = self._browser.new_context(**ctx_kwargs)
        self._context.set_default_timeout(self.timeout_ms)
        # Enforce the egress allowlist on every request (navigations, redirects, subresources, fetch/XHR).
        self._context.route("**/*", self._route_request)
        self._page = self._context.new_page()
        self._page.on("console", lambda msg: self.console.append({"type": msg.type, "text": msg.text}))
        self._page.on("pageerror", lambda exc: self.page_errors.append(str(exc)))

    def _route_request(self, route: Any) -> None:
        req = route.request
        url = req.url
        try:
            check_egress(url, self.allowlist)
        except BrowserError:
            self.blocked_requests.append({"url": url, "reason": "egress_blocked"})
            try:
                route.abort("blockedbyclient")
            except Exception:
                pass
            return
        try:
            route.continue_()
        except Exception:
            pass

    def _precheck_redirects(self, url: str, max_hops: int = 6) -> None:
        """Follow HTTP redirects with a plain HTTP client, checking every hop against the allowlist
        BEFORE the browser navigates, so disallowed redirect targets never receive a request."""
        import http.client
        from urllib.parse import urlsplit

        current = url
        for _ in range(max_hops):
            check_egress(current, self.allowlist)
            parts = urlsplit(current)
            host = parts.hostname or ""
            port = parts.port
            path = parts.path or "/"
            if parts.query:
                path += "?" + parts.query
            conn_cls = http.client.HTTPSConnection if parts.scheme == "https" else http.client.HTTPConnection
            conn = conn_cls(host, port, timeout=15)
            try:
                conn.request("HEAD", path, headers={"User-Agent": "swarmboard-browser-egress-check"})
                resp = conn.getresponse()
                status = int(resp.status)
                loc = resp.getheader("Location") or resp.getheader("location")
                try:
                    resp.read(1024)
                except Exception:
                    pass
                if status in (405, 501):
                    # server does not support HEAD: fall back to GET for redirect inspection
                    conn.close()
                    conn = conn_cls(host, port, timeout=15)
                    conn.request("GET", path, headers={"User-Agent": "swarmboard-browser-egress-check"})
                    resp = conn.getresponse()
                    status = int(resp.status)
                    loc = resp.getheader("Location") or resp.getheader("location")
                    try:
                        resp.read(1024)
                    except Exception:
                        pass
            except Exception:
                # Network errors are left to the browser to surface honestly.
                return
            finally:
                try:
                    conn.close()
                except Exception:
                    pass
            if status in (301, 302, 303, 307, 308) and loc:
                target = urljoin(current, loc)
                try:
                    check_egress(target, self.allowlist)
                except BrowserError:
                    self.blocked_requests.append({"url": target, "reason": "redirect_blocked"})
                    raise BrowserError(f"redirect target blocked by egress allowlist: {target}", "egress_blocked")
                current = target
                continue
            return

    def _verify_page_url(self) -> None:
        if self._page is None:
            return
        url = self._page.url
        if not url or url.startswith("about:"):
            return
        if url.startswith("chrome-error://"):
            raise BrowserError("navigation was blocked by the browser egress allowlist", "egress_blocked")
        try:
            check_egress(url, self.allowlist)
        except BrowserError:
            raise BrowserError(f"navigation left egress allowlist: {url}", "egress_blocked")

    def close(self) -> None:
        for obj, meth in ((self._context, "close"), (self._browser, "close"), (self._pw, "stop")):
            if obj is not None:
                try:
                    getattr(obj, meth)()
                except Exception:
                    pass
        self._context = self._browser = self._pw = self._page = None

    # -- actions ----------------------------------------------------------
    def _check_url(self, url: str) -> None:
        check_egress(url, self.allowlist)

    def _safe_artifact(self, name: str) -> str:
        rel = f"artifacts/{_slug(name)}"
        full = os.path.realpath(os.path.join(self.workspace, rel))
        if os.path.commonpath([self.workspace, full]) != self.workspace:
            raise BrowserError("invalid artifact path", "invalid_path")
        os.makedirs(os.path.dirname(full), exist_ok=True)
        return rel

    def open(self, url: str, *, viewport: str = "desktop", width: int | None = None, height: int | None = None, wait_until: str = "load") -> dict[str, Any]:
        self._check_url(url)
        self._ensure()
        if viewport != "desktop" or width or height or self._page is None:
            self._new_context(viewport, width, height)
        self._precheck_redirects(url)
        self._page.goto(url, wait_until=wait_until, timeout=self.timeout_ms)
        self._page.wait_for_timeout(150)
        self._verify_page_url()
        return {"url": self._page.url, "title": self._page.title(), "viewport": viewport, "size": self._page.viewport_size, "blocked_requests": list(self.blocked_requests[-20:])}

    def snapshot(self, *, max_chars: int = 12000, include_a11y: bool = True) -> dict[str, Any]:
        self._ensure()
        page = self._page
        text = page.inner_text("body")
        title = page.title()
        links: list[dict[str, str]] = []
        try:
            for el in page.query_selector_all("a[href]")[:100]:
                links.append({"text": (el.inner_text() or "").strip()[:120], "href": el.get_attribute("href") or ""})
        except Exception:
            pass
        buttons: list[str] = []
        try:
            for el in page.query_selector_all("button, [role=button]")[:100]:
                label = (el.inner_text() or el.get_attribute("aria-label") or "").strip()[:80]
                if label:
                    buttons.append(label)
        except Exception:
            pass
        a11y = ""
        if include_a11y:
            try:
                a11y = page.locator("body").aria_snapshot()[:max_chars]
            except Exception:
                try:
                    a11y = str(page.accessibility.snapshot())[:max_chars]
                except Exception:
                    a11y = ""
        return {
            "url": page.url,
            "title": title,
            "text": text[:max_chars],
            "links": links,
            "buttons": buttons[:60],
            "accessibility": a11y,
            "console_errors": [c["text"] for c in self.console if c.get("type") == "error"][:40],
            "page_errors": list(self.page_errors)[:20],
            "blocked_requests": list(self.blocked_requests[-20:]),
            "scroll_width": page.evaluate("document.documentElement.scrollWidth"),
            "client_width": page.evaluate("document.documentElement.clientWidth"),
        }

    def click(self, selector: str | None = None, *, text: str | None = None, timeout_ms: int | None = None) -> dict[str, Any]:
        self._ensure()
        t = int(timeout_ms or self.timeout_ms)
        if selector:
            self._page.click(selector, timeout=t)
        elif text:
            self._page.get_by_text(text, exact=False).first.click(timeout=t)
        else:
            raise BrowserError("selector or text is required", "invalid_arguments")
        self._page.wait_for_timeout(120)
        self._verify_page_url()
        return {"ok": True, "url": self._page.url}

    def fill(self, selector: str, value: str, *, press_enter: bool = False) -> dict[str, Any]:
        self._ensure()
        self._page.fill(selector, value)
        if press_enter:
            self._page.press(selector, "Enter")
            self._page.wait_for_timeout(120)
        return {"ok": True}

    def press(self, key: str, selector: str | None = None) -> dict[str, Any]:
        self._ensure()
        if selector:
            self._page.press(selector, key)
        else:
            self._page.keyboard.press(key)
        self._page.wait_for_timeout(120)
        return {"ok": True}

    def select(self, selector: str, value: str) -> dict[str, Any]:
        self._ensure()
        self._page.select_option(selector, value)
        self._page.wait_for_timeout(120)
        return {"ok": True}

    def wait_for(self, selector: str | None = None, *, text: str | None = None, timeout_ms: int | None = None) -> dict[str, Any]:
        self._ensure()
        t = int(timeout_ms or self.timeout_ms)
        if selector:
            self._page.wait_for_selector(selector, timeout=t)
        elif text:
            self._page.get_by_text(text, exact=False).first.wait_for(timeout=t)
        else:
            self._page.wait_for_timeout(200)
        self._verify_page_url()
        return {"ok": True}

    def screenshot(self, name: str = "page", *, full_page: bool = True) -> dict[str, Any]:
        self._ensure()
        rel = self._safe_artifact(f"{name}.png")
        full = os.path.join(self.workspace, rel)
        self._page.screenshot(path=full, full_page=full_page)
        self.screenshots.append(rel)
        return {"screenshot": rel, "bytes": os.path.getsize(full)}

    def close_action(self) -> dict[str, Any]:
        self.close()
        return {"ok": True}

    def run(self, action: str, args: dict[str, Any] | None = None) -> dict[str, Any]:
        a = dict(args or {})
        if action == "open":
            return self.open(str(a.get("url") or ""), viewport=str(a.get("viewport") or "desktop"), width=a.get("width"), height=a.get("height"), wait_until=str(a.get("wait_until") or "load"))
        if action == "snapshot":
            return self.snapshot(max_chars=int(a.get("max_chars") or 12000), include_a11y=bool(a.get("include_a11y", True)))
        if action == "click":
            return self.click(a.get("selector"), text=a.get("text"), timeout_ms=a.get("timeout_ms"))
        if action == "fill":
            return self.fill(str(a.get("selector") or ""), str(a.get("value") or ""), press_enter=bool(a.get("press_enter")))
        if action == "press":
            return self.press(str(a.get("key") or "Enter"), a.get("selector"))
        if action == "select":
            return self.select(str(a.get("selector") or ""), str(a.get("value") or ""))
        if action == "wait_for":
            return self.wait_for(a.get("selector"), text=a.get("text"), timeout_ms=a.get("timeout_ms"))
        if action == "screenshot":
            return self.screenshot(str(a.get("name") or "page"), full_page=bool(a.get("full_page", True)))
        if action == "close":
            return self.close_action()
        raise BrowserError(f"unknown browser action: {action}", "invalid_action")


def browser_available() -> bool:
    try:
        from playwright.sync_api import sync_playwright  # type: ignore  # noqa: F401
        return True
    except Exception:
        return False


def tool_schema() -> dict[str, Any]:
    return {
        "type": "function",
        "function": {
            "name": "browser",
            "description": "Drive a headless Chromium browser (Playwright) to verify UI: open URL (egress allowlist enforced), take DOM/accessibility snapshot, console errors, screenshots (desktop/mobile viewports), click/fill/press/wait_for/select.",
            "parameters": {
                "type": "object",
                "properties": {
                    "action": {"type": "string", "enum": ["open", "snapshot", "click", "fill", "press", "select", "wait_for", "screenshot", "close"]},
                    "url": {"type": "string"},
                    "viewport": {"type": "string", "enum": ["desktop", "mobile", "tablet"]},
                    "width": {"type": "integer"},
                    "height": {"type": "integer"},
                    "selector": {"type": "string"},
                    "text": {"type": "string"},
                    "value": {"type": "string"},
                    "key": {"type": "string"},
                    "name": {"type": "string", "description": "screenshot filename prefix"},
                    "press_enter": {"type": "boolean"},
                    "wait_until": {"type": "string"},
                },
                "required": ["action"],
            },
        },
    }
