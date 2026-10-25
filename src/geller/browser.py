"""Headless Chromium (Playwright) for pages that only exist after JavaScript runs.

Answer Records on adaptivesupport.amd.com are Salesforce Experience Cloud pages: a plain HTTP
GET returns an empty application shell. Rendering takes about 2 s per article.
"""

from __future__ import annotations

import asyncio
import pathlib
from typing import Callable

# Runs in the page. Salesforce record layouts render each field as a .slds-form-element with a
# .test-id__field-label; rich-text values sit in lightning-formatted-rich-text.
EXTRACT_RECORD_JS = r"""
() => {
  const pick = (root, sels) => { for (const s of sels) { const e = root.querySelector(s); if (e) return e; } return null; };
  const fields = [];
  const seen = new Set();
  document.querySelectorAll('.slds-form-element').forEach(el => {
    const lab = el.querySelector('.test-id__field-label');
    if (!lab) return;
    const label = lab.innerText.trim();
    if (!label || seen.has(label)) return;
    const val = pick(el, ['lightning-formatted-rich-text', '.slds-rich-text-editor__output',
                          '.test-id__field-value', '.slds-form-element__static']);
    if (!val) return;
    seen.add(label);
    fields.push([label, val.innerHTML]);
  });
  let heading = '';
  for (const h of document.querySelectorAll('h1, h2')) {
    const t = h.innerText.trim();
    if (t && t.length > heading.length && !/^(Adaptive SoC|AMD Customer Community)/.test(t)) { heading = t; if (/\s-\s/.test(t)) break; }
  }
  const crumbs = [...document.querySelectorAll('.slds-breadcrumb li, nav[aria-label*="readcrumb"] li')]
                   .map(e => e.innerText.trim()).filter(Boolean);
  const main = document.querySelector('main, [role="main"]') || document.body;
  return {heading, fields, crumbs, text: main.innerText, title: document.title};
}
"""

Result = Callable[[str, "dict | None", "Exception | None"], None]


class BrowserUnavailable(RuntimeError):
    pass


def _import_playwright():
    try:
        from playwright.async_api import async_playwright  # noqa: F401
    except ImportError as e:
        raise BrowserUnavailable(
            "Playwright is not installed. Install the browser extra and Chromium:\n"
            "  pip install 'geller[browser]'  &&  python -m playwright install chromium"
        ) from e
    from playwright.async_api import async_playwright

    return async_playwright


async def _render(urls: list[str], workers: int, timeout_s: float, storage_state: pathlib.Path | None,
                  user_agent: str | None, wait_selector: str, on_result: Result) -> None:
    async_playwright = _import_playwright()
    async with async_playwright() as p:
        try:
            browser = await p.chromium.launch()
        except Exception as e:  # noqa: BLE001
            raise BrowserUnavailable(
                f"Chromium failed to start ({e}). Run: python -m playwright install chromium"
            ) from e
        kw: dict = {}
        if storage_state and storage_state.exists():
            kw["storage_state"] = str(storage_state)
        if user_agent:
            kw["user_agent"] = user_agent
        context = await browser.new_context(**kw)

        async def route(r):
            if r.request.resource_type in ("image", "media", "font"):
                await r.abort()
            else:
                await r.continue_()

        await context.route("**/*", route)
        sem = asyncio.Semaphore(max(1, workers))

        async def one(url: str) -> None:
            async with sem:
                page = await context.new_page()
                try:
                    await page.goto(url, wait_until="networkidle", timeout=timeout_s * 1000)
                    try:
                        await page.wait_for_selector(wait_selector, timeout=10_000)
                    except Exception:  # noqa: BLE001 - fall back to whatever rendered
                        pass
                    data = await page.evaluate(EXTRACT_RECORD_JS)
                    on_result(url, data, None)
                except Exception as e:  # noqa: BLE001
                    on_result(url, None, e)
                finally:
                    await page.close()

        await asyncio.gather(*(one(u) for u in urls))
        await context.close()
        await browser.close()


def render_records(urls: list[str], on_result: Result, *, workers: int = 2, timeout_s: float = 60,
                   storage_state: pathlib.Path | None = None, user_agent: str | None = None,
                   wait_selector: str = ".test-id__field-label") -> None:
    """Render each URL and call on_result(url, data, error) from the calling thread."""
    asyncio.run(_render(urls, workers, timeout_s, storage_state, user_agent, wait_selector, on_result))
