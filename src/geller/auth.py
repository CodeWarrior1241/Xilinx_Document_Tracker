"""AMD account sign-in for adaptivesupport.amd.com (SAML single sign-on via AMD's identity provider).

The session is saved as a Playwright storage state (cookies + local storage) with mode 0600 and
reused by the Answer Record renderer and the HTTP client. Passwords are never written to disk.

Interactive mode (default) opens a real browser window and waits while the user signs in,
including any MFA prompt. Headless mode fills the identity provider's form from
GELLER_AMD_USER / GELLER_AMD_PASSWORD on a best-effort basis: identity-provider pages change,
so it reports failure clearly rather than guessing.
"""

from __future__ import annotations

import asyncio
import json
import os
import pathlib
import time

from .browser import _import_playwright
from .config import Config


class AuthError(RuntimeError):
    pass


def _login_url(cfg: Config) -> str:
    return f"{cfg['answers']['base_url'].rstrip('/')}/login?startURL=%2Fs%2F"


async def _logged_in(page, base: str) -> bool:
    if not page.url.startswith(base + "/s/") or "/login" in page.url:
        return False
    cookies = await page.context.cookies(base)
    if any(c["name"] == "sid" for c in cookies):
        return True
    # Guests see a LOGIN link in the site header.
    try:
        return await page.get_by_text("LOGIN", exact=True).count() == 0
    except Exception:  # noqa: BLE001
        return False


async def _autofill(page, user: str, password: str) -> None:
    user_sel = ("input[type=email], input[name=identifier], input[name=username], "
                "input[name=loginfmt], input[id*=user i], input[name*=user i]")
    submit_sel = "button[type=submit], input[type=submit], button:has-text('Next'), button:has-text('Sign in')"
    await page.wait_for_selector(user_sel, timeout=30_000)
    await page.fill(user_sel, user)
    if await page.locator("input[type=password]").count() == 0:
        await page.click(submit_sel)
    await page.wait_for_selector("input[type=password]", timeout=30_000)
    await page.fill("input[type=password]", password)
    await page.click(submit_sel)


async def _login(cfg: Config, headless: bool, user: str | None, password: str | None,
                 timeout_s: int) -> dict:
    async_playwright = _import_playwright()
    base = cfg["answers"]["base_url"].rstrip("/")
    async with async_playwright() as p:
        browser = await p.chromium.launch(headless=headless)
        ctx = await browser.new_context()
        page = await ctx.new_page()
        await page.goto(_login_url(cfg), wait_until="domcontentloaded", timeout=60_000)
        if headless:
            if not (user and password):
                raise AuthError("headless login needs GELLER_AMD_USER and GELLER_AMD_PASSWORD")
            try:
                await _autofill(page, user, password)
            except Exception as e:  # noqa: BLE001
                await browser.close()
                raise AuthError(
                    f"could not fill the sign-in form automatically ({e}). Run `geller login` "
                    "without --headless on a machine with a display, then copy the state file "
                    "with `geller login --import-state`."
                ) from e
        deadline = time.monotonic() + timeout_s
        while time.monotonic() < deadline:
            if await _logged_in(page, base):
                state = await ctx.storage_state()
                await browser.close()
                return state
            await asyncio.sleep(2)
        await browser.close()
        raise AuthError(f"sign-in did not complete within {timeout_s}s")


def save_state(cfg: Config, state: dict) -> pathlib.Path:
    path = cfg.auth_path
    path.parent.mkdir(parents=True, exist_ok=True)
    os.chmod(path.parent, 0o700)
    tmp = path.with_suffix(".tmp")
    fd = os.open(tmp, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
    with os.fdopen(fd, "w") as f:
        json.dump(state, f)
    os.replace(tmp, path)
    return path


def login(cfg: Config, headless: bool = False, timeout_s: int = 300) -> pathlib.Path:
    if not headless and os.name == "posix" and not (os.environ.get("DISPLAY") or os.environ.get("WAYLAND_DISPLAY")) \
            and os.uname().sysname == "Linux":
        raise AuthError("no display available for an interactive browser; use --headless with "
                        "GELLER_AMD_USER/GELLER_AMD_PASSWORD, or --import-state")
    user = os.environ.get("GELLER_AMD_USER")
    password = os.environ.get("GELLER_AMD_PASSWORD")
    if headless and user and not password:
        import getpass

        password = getpass.getpass("AMD account password: ")
    state = asyncio.run(_login(cfg, headless, user, password, timeout_s))
    return save_state(cfg, state)


def import_state(cfg: Config, src: pathlib.Path) -> pathlib.Path:
    state = json.loads(src.read_text())
    if "cookies" not in state:
        raise AuthError(f"{src} is not a Playwright storage-state file")
    return save_state(cfg, state)


def logout(cfg: Config) -> bool:
    if cfg.auth_path.exists():
        cfg.auth_path.unlink()
        return True
    return False


async def _check(cfg: Config) -> bool:
    async_playwright = _import_playwright()
    base = cfg["answers"]["base_url"].rstrip("/")
    async with async_playwright() as p:
        browser = await p.chromium.launch()
        ctx = await browser.new_context(storage_state=str(cfg.auth_path))
        page = await ctx.new_page()
        await page.goto(base + "/s/", wait_until="networkidle", timeout=60_000)
        ok = await _logged_in(page, base)
        await browser.close()
        return ok


def check(cfg: Config) -> bool:
    if not cfg.auth_path.exists():
        return False
    return asyncio.run(_check(cfg))
