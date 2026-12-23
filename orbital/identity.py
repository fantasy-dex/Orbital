"""Client identity: the headers of the browser the token came from.

Discord (since Dec 2026) invalidates a user token within seconds when a
request presents a different client identity than the one that created the
token: wrong User-Agent / Sec-CH-UA, wrong X-Super-Properties, or missing
login cookies. Probing a fresh token with curl/urllib also kills it.

Orbital gets its token from the browser console on discord.com/app, so it
must look like that browser: a Windows Chromium-family browser (Chromium,
Chrome, Edge) or Firefox. Pick it with env vars:

    CLIENT_BROWSER          chromium (default) | chrome | edge | firefox
    CLIENT_BROWSER_VERSION  major version, e.g. 158

When CLIENT_BROWSER_VERSION is not set, Orbital detects the version of the
locally installed Chromium/Chrome on Windows and falls back to a default.
The client build number and the login-page cookies (__dcfduid, __sdcfduid)
are fetched from https://discord.com/login at startup.
"""

from __future__ import annotations

import base64
import glob
import json
import os
import re
import sys
import urllib.request
import uuid

DEFAULT_BROWSER = "chromium"
DEFAULT_BROWSER_VERSION = 158

FALLBACK_BUILD_NUMBER = 9999

_BUILD_NUMBER_RE = re.compile(r'"BUILD_NUMBER"\s*:\s*"(\d+)"')
_COOKIE_NAMES = ("__dcfduid", "__sdcfduid")


def _greased_brand(seed: int) -> tuple[str, str]:
    chars = [" ", "(", ":", "-", ".", "/", ")", ";", "=", "?", "_"]
    versions = ["8", "99", "24"]
    brand = f"Not{chars[seed % len(chars)]}A{chars[(seed + 1) % len(chars)]}Brand"
    return brand, versions[seed % len(versions)]


def _brand_order(seed: int, size: int) -> list[int]:
    if size == 2:
        return [seed % 2, (seed + 1) % 2]
    orders = [
        [0, 1, 2], [0, 2, 1], [1, 0, 2],
        [1, 2, 0], [2, 0, 1], [2, 1, 0],
    ]
    return orders[seed % len(orders)]


def _sec_ch_ua(browser: str, major: int) -> str:
    brand = {"chromium": None, "chrome": "Google Chrome", "edge": "Microsoft Edge"}[browser]
    items: list[tuple[str, str]] = [_greased_brand(major), ("Chromium", str(major))]
    if brand:
        items.append((brand, str(major)))
    order = _brand_order(major, len(items))
    shuffled: list[tuple[str, str] | None] = [None] * len(items)
    for i, idx in enumerate(order):
        shuffled[idx] = items[i]
    return ", ".join(f'"{b}";v="{v}"' for b, v in shuffled if b is not None)


def _user_agent(browser: str, major: int) -> str:
    if browser == "firefox":
        return (
            f"Mozilla/5.0 (Windows NT 10.0; Win64; x64; rv:{major}.0) "
            f"Gecko/20100101 Firefox/{major}.0"
        )
    ua = (
        "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
        f"(KHTML, like Gecko) Chrome/{major}.0.0.0 Safari/537.36"
    )
    if browser == "edge":
        ua += f" Edg/{major}.0.0.0"
    return ua


def _launch_signature() -> str:
    bits = int(
        "000000001000000000010000000100000000100000010000000010000000000000"
        "10000010000001000000000100000000000001000000000000100000000000",
        2,
    )
    value = uuid.uuid4().int & (~bits & ((1 << 128) - 1))
    return str(uuid.UUID(int=value))


def _detect_browser_version(browser: str) -> int | None:
    """Major version of the locally installed browser (Windows only)."""
    if sys.platform != "win32" or browser == "firefox":
        return None
    local = os.environ.get("LOCALAPPDATA") or ""
    roots = {
        "chromium": [os.path.join(local, "Chromium", "Application")],
        "chrome": [
            os.path.join(local, "Google", "Chrome", "Application"),
            r"C:\Program Files\Google\Chrome\Application",
            r"C:\Program Files (x86)\Google\Chrome\Application",
        ],
        "edge": [
            r"C:\Program Files (x86)\Microsoft\Edge\Application",
            r"C:\Program Files\Microsoft\Edge\Application",
        ],
    }.get(browser, [])
    versions: list[int] = []
    for root in roots:
        if not root:
            continue
        for path in glob.glob(os.path.join(root, "*.*.*.*")):
            if not os.path.isdir(path):
                continue
            head = os.path.basename(path).split(".")[0]
            if head.isdigit():
                versions.append(int(head))
    return max(versions) if versions else None


def _super_properties(properties: dict) -> str:
    return base64.b64encode(
        json.dumps(properties, separators=(",", ":")).encode()
    ).decode()


class Identity:
    def __init__(self, browser: str | None = None, browser_major: int | None = None):
        self.browser = (browser or os.environ.get("CLIENT_BROWSER") or DEFAULT_BROWSER).strip().lower()
        if self.browser not in ("chromium", "chrome", "edge", "firefox"):
            self.browser = DEFAULT_BROWSER
        env_version = (os.environ.get("CLIENT_BROWSER_VERSION") or "").strip()
        version: int | None = browser_major
        if version is None and env_version.isdigit():
            version = int(env_version)
        if version is None:
            version = _detect_browser_version(self.browser)
        self.browser_major = version or DEFAULT_BROWSER_VERSION
        self.user_agent = _user_agent(self.browser, self.browser_major)
        self.launch_id = str(uuid.uuid4())
        self.launch_signature = _launch_signature()
        self.heartbeat_session_id = str(uuid.uuid4())
        self.cookies: dict[str, str] = {}
        self._build_number: int | None = None

    @property
    def build_number(self) -> int:
        return self._build_number or FALLBACK_BUILD_NUMBER

    # -- startup: build number + login cookies ------------------------------

    def refresh(self) -> None:
        try:
            self._fetch_login_page()
        except Exception:
            pass

    def refresh_build_number(self) -> None:
        self.refresh()

    def _fetch_login_page(self) -> None:
        req = urllib.request.Request(
            "https://discord.com/login",
            headers={"User-Agent": self.user_agent, "Accept": "text/html"},
        )
        with urllib.request.urlopen(req, timeout=20) as resp:
            html = resp.read().decode("utf-8", "replace")
            set_cookies = resp.headers.get_all("Set-Cookie") or []
        for header in set_cookies:
            pair = header.split(";", 1)[0]
            name, _, value = pair.partition("=")
            if name.strip() in _COOKIE_NAMES:
                self.cookies[name.strip()] = value.strip()
        match = _BUILD_NUMBER_RE.search(html)
        if match:
            self._build_number = int(match.group(1))

    # -- headers ------------------------------------------------------------

    def properties(self) -> dict:
        return {
            "os": "Windows",
            "browser": "Firefox" if self.browser == "firefox" else "Chrome",
            "device": "",
            "system_locale": "en-US",
            "browser_user_agent": self.user_agent,
            "browser_version": f"{self.browser_major}.0.0.0",
            "os_version": "10",
            "referrer": "",
            "referring_domain": "",
            "referrer_current": "",
            "referring_domain_current": "",
            "release_channel": "stable",
            "client_build_number": self.build_number,
            "client_event_source": None,
            "has_client_mods": False,
            "client_launch_id": self.launch_id,
            "client_app_state": "unfocused",
            "client_heartbeat_session_id": self.heartbeat_session_id,
            "launch_signature": self.launch_signature,
        }

    def headers_for(self, identity: str = "web") -> dict:
        # All requests use the browser identity the token came from. A
        # different identity would get the token invalidated.
        headers = {
            "User-Agent": self.user_agent,
            "Accept": "*/*",
            "Accept-Language": "en-US,en;q=0.9",
            "Origin": "https://discord.com",
            "Referer": "https://discord.com/channels/@me",
            "Sec-Fetch-Dest": "empty",
            "Sec-Fetch-Mode": "cors",
            "Sec-Fetch-Site": "same-origin",
            "X-Discord-Locale": "en-US",
            "X-Super-Properties": _super_properties(self.properties()),
        }
        if self.browser == "firefox":
            headers["Alt-Used"] = "discord.com"
            headers["TE"] = "trailers"
        else:
            headers["Priority"] = "u=0, i"
            headers["Sec-CH-UA"] = _sec_ch_ua(self.browser, self.browser_major)
            headers["Sec-CH-UA-Mobile"] = "?0"
            headers["Sec-CH-UA-Platform"] = '"Windows"'
        if self.cookies:
            headers["Cookie"] = "; ".join(f"{k}={v}" for k, v in self.cookies.items())
        return headers
