#!/usr/bin/env python3
"""
DOM attribute scanner.

Opens a page in a real browser, scans the DOM tree for elements that carry
a configurable attribute (e.g. ``data-testid``, ``data-qa``, ``data-test``)
and reports their visibility, hierarchy and other metadata. Results can be
reviewed live via an on-page status panel and saved to a JSON file.

Usage:
    python testid_scanner.py <url> [output.json] [--attribute NAME]
"""

from __future__ import annotations

import argparse
import asyncio
import json
import re
import sys
from abc import ABC, abstractmethod
from dataclasses import dataclass
from datetime import datetime
from pathlib import Path
from typing import Any

from playwright.async_api import (
    Browser,
    BrowserContext,
    Page,
    TimeoutError as PlaywrightTimeoutError,
    async_playwright,
)

ATTRIBUTE_NAME_PATTERN = re.compile(r"^[a-zA-Z_:][-a-zA-Z0-9_:.]*$")
DEFAULT_ATTRIBUTE = "data-testid"
DEFAULT_VIEWPORT = {"width": 1920, "height": 1080}
PAGE_LOAD_TIMEOUT_MS = 30_000
AUTO_SAVE_TIMEOUT_S = 3_600


# --------------------------------------------------------------------------- #
# Configuration                                                                #
# --------------------------------------------------------------------------- #


@dataclass(frozen=True)
class ScanConfig:
    """Immutable description of what to scan, for which attribute, and where
    to write results. Keeping this separate from the scanner lets every
    other component depend on a plain value object instead of CLI args."""

    url: str
    attribute: str = DEFAULT_ATTRIBUTE
    output_file: str = ""

    def __post_init__(self) -> None:
        if not ATTRIBUTE_NAME_PATTERN.match(self.attribute):
            raise ValueError(f"Invalid attribute name: {self.attribute!r}")
        if not self.output_file:
            default_name = f"{self.attribute.replace('-', '_')}_{datetime.now():%Y%m%d_%H%M%S}.json"
            object.__setattr__(self, "output_file", default_name)


# --------------------------------------------------------------------------- #
# JS: in-page scanner + status panel                                          #
# --------------------------------------------------------------------------- #


class ScannerScriptBuilder:
    """Builds the JS payload injected into the page. The target attribute
    name is the only variable part, so a new builder per attribute is all
    that's needed to scan for something other than the default."""

    _TEMPLATE = r"""
(() => {
    if (window.__scannerInited) return;
    window.__scannerInited = true;

    const ATTR = __ATTR_JSON__;

    window.__scanResults = {};   // { url: [ {...}, ... ] }
    window.__currentUrl  = location.href;

    // ------------------------------------------------------------------ //
    // Utility: element visibility                                          //
    // ------------------------------------------------------------------ //

    function isVisible(el) {
        if (!el || !el.isConnected) return false;
        const style = getComputedStyle(el);
        if (style.display === 'none' || style.visibility === 'hidden' || parseFloat(style.opacity) === 0)
            return false;
        const rect = el.getBoundingClientRect();
        // Treat as visible if it has a non-zero size
        return rect.width > 0 || rect.height > 0;
    }

    // ------------------------------------------------------------------ //
    // Main scanner                                                          //
    // ------------------------------------------------------------------ //

    function scanAttribute() {
        const url    = location.href;
        const nodes  = Array.from(document.querySelectorAll(`[${ATTR}]`));
        const result = [];

        for (const el of nodes) {
            const value   = el.getAttribute(ATTR);
            const visible = isVisible(el);
            const rect    = el.getBoundingClientRect();

            // Nearest ancestor carrying the same attribute
            let parentValue = null;
            let ancestor = el.parentElement;
            while (ancestor && ancestor !== document.documentElement) {
                const pv = ancestor.getAttribute?.(ATTR);
                if (pv) { parentValue = pv; break; }
                ancestor = ancestor.parentElement;
            }

            // Direct descendants carrying the attribute (no intermediate match)
            const directChildren = [];
            for (const child of el.querySelectorAll(`[${ATTR}]`)) {
                let p = child.parentElement;
                let isDirectChild = true;
                while (p && p !== el) {
                    if (p.getAttribute?.(ATTR)) { isDirectChild = false; break; }
                    p = p.parentElement;
                }
                if (isDirectChild) directChildren.push(child.getAttribute(ATTR));
            }

            // Nesting depth among ancestors carrying the attribute
            let depth = 0;
            let cur = el.parentElement;
            while (cur && cur !== document.documentElement) {
                if (cur.getAttribute?.(ATTR)) depth++;
                cur = cur.parentElement;
            }

            result.push({
                value,
                tag:           el.tagName.toLowerCase(),
                visible,
                in_viewport:   rect.top < window.innerHeight && rect.bottom > 0 &&
                               rect.left < window.innerWidth && rect.right > 0,
                depth,
                parent_value:  parentValue,
                children:      directChildren,
                text:          (el.textContent || '').trim().replace(/\s+/g, ' ').slice(0, 100) || null,
                aria_label:    el.getAttribute('aria-label') || null,
                role:          el.getAttribute('role')       || null,
            });
        }

        window.__scanResults[url] = result;
        window.__currentUrl       = url;

        console.log(`[SCAN] ${url} -> ${result.length} [${ATTR}]`);
        updatePanel(result.length, url);
        return result;
    }

    // ------------------------------------------------------------------ //
    // Status panel                                                          //
    // ------------------------------------------------------------------ //

    const PANEL_ID = '__scanner_panel';

    function buildPanel() {
        if (document.getElementById(PANEL_ID)) return;

        const panel = document.createElement('div');
        panel.id    = PANEL_ID;
        panel.style.cssText = [
            'position:fixed','bottom:16px','right:16px',
            'z-index:2147483647','display:flex','flex-direction:column',
            'gap:6px','align-items:stretch','min-width:240px',
            'font-family:monospace','font-size:13px',
        ].join(';');

        // Status line
        const status = document.createElement('div');
        status.id    = '__scan_status';
        status.style.cssText = [
            'background:rgba(15,23,42,0.92)','color:#94a3b8',
            'padding:8px 14px','border-radius:8px 8px 0 0',
            'border:1px solid rgba(255,255,255,0.08)',
        ].join(';');
        status.textContent = 'Initializing...';

        // Element counter
        const counter = document.createElement('div');
        counter.id    = '__scan_counter';
        counter.style.cssText = [
            'background:rgba(15,23,42,0.92)','color:#38bdf8',
            'padding:6px 14px','border-left:1px solid rgba(255,255,255,0.08)',
            'border-right:1px solid rgba(255,255,255,0.08)',
        ].join(';');
        counter.textContent = 'Found: -';

        // Buttons
        const btnRow = document.createElement('div');
        btnRow.style.cssText = 'display:flex;gap:6px;';

        function makeBtn(text, bg, onClick) {
            const b = document.createElement('button');
            b.textContent = text;
            b.style.cssText = [
                `background:${bg}`,'color:white','border:none',
                'padding:9px 0','border-radius:0','cursor:pointer',
                'flex:1','font-size:13px','font-family:monospace','font-weight:600',
            ].join(';');
            b.onclick = onClick;
            b.onmouseenter = () => b.style.filter = 'brightness(1.15)';
            b.onmouseleave = () => b.style.filter = '';
            return b;
        }

        const rescanBtn = makeBtn('Rescan', '#0369a1', () => {
            setStatus('Scanning...', '#f59e0b');
            setTimeout(() => scanAttribute(), 50);
        });

        const saveBtn = makeBtn('Save', '#065f46', () => {
            window.__pySave(JSON.stringify(window.__scanResults));
        });

        const closeBtn = makeBtn('x', '#1e293b', () => panel.remove());
        closeBtn.style.flex = '0 0 36px';

        btnRow.appendChild(rescanBtn);
        btnRow.appendChild(saveBtn);
        btnRow.appendChild(closeBtn);

        // Hint row
        const bottom = document.createElement('div');
        bottom.style.cssText = [
            'background:rgba(15,23,42,0.92)','padding:4px 14px',
            'border-radius:0 0 8px 8px',
            'border:1px solid rgba(255,255,255,0.08)','border-top:none',
            'color:#475569','font-size:11px',
        ].join(';');
        bottom.textContent = 'Ctrl+Shift+S - save  |  Ctrl+Shift+R - rescan';

        panel.appendChild(status);
        panel.appendChild(counter);
        panel.appendChild(btnRow);
        panel.appendChild(bottom);

        document.body.appendChild(panel);

        // Drag (grab the status line)
        let ox = 0, oy = 0, dragging = false;
        status.style.cursor = 'grab';
        status.addEventListener('mousedown', (e) => {
            dragging = true;
            ox = e.clientX - panel.getBoundingClientRect().left;
            oy = e.clientY - panel.getBoundingClientRect().top;
            status.style.cursor = 'grabbing';
        });
        document.addEventListener('mousemove', (e) => {
            if (!dragging) return;
            panel.style.left   = (e.clientX - ox) + 'px';
            panel.style.top    = (e.clientY - oy) + 'px';
            panel.style.right  = 'auto';
            panel.style.bottom = 'auto';
        });
        document.addEventListener('mouseup', () => {
            dragging = false;
            status.style.cursor = 'grab';
        });
    }

    function setStatus(text, color = '#94a3b8') {
        const s = document.getElementById('__scan_status');
        if (s) { s.textContent = text; s.style.color = color; }
    }

    function updatePanel(count, url) {
        const short = url.replace(/^https?:\/\/[^/]+/, '') || '/';
        setStatus(short, '#4ade80');
        const c = document.getElementById('__scan_counter');
        if (c) c.textContent = `Found: ${count} [${ATTR}]  |  awaiting action...`;
    }

    // ------------------------------------------------------------------ //
    // Hotkeys                                                               //
    // ------------------------------------------------------------------ //

    document.addEventListener('keydown', (e) => {
        if (e.ctrlKey && e.shiftKey && e.key === 'S') {
            e.preventDefault();
            window.__pySave(JSON.stringify(window.__scanResults));
        }
        if (e.ctrlKey && e.shiftKey && e.key === 'R') {
            e.preventDefault();
            setStatus('Scanning...', '#f59e0b');
            setTimeout(() => scanAttribute(), 50);
        }
    }, true);

    // ------------------------------------------------------------------ //
    // Auto-rescan on SPA navigation (URL change)                           //
    // ------------------------------------------------------------------ //

    let lastUrl = location.href;
    const urlObserver = new MutationObserver(() => {
        if (location.href !== lastUrl) {
            lastUrl = location.href;
            setStatus('Navigating...', '#f59e0b');
            // Small delay - let React/Vue render the new DOM
            setTimeout(() => scanAttribute(), 600);
        }
    });
    urlObserver.observe(document.body, { childList: true, subtree: true });

    // ------------------------------------------------------------------ //
    // Run on load                                                           //
    // ------------------------------------------------------------------ //

    function init() {
        buildPanel();
        setStatus('Scanning...', '#f59e0b');
        setTimeout(() => scanAttribute(), 300);
    }

    if (document.body) init();
    else document.addEventListener('DOMContentLoaded', init);
})();
"""

    def __init__(self, attribute: str) -> None:
        self._attribute = attribute

    def build(self) -> str:
        return self._TEMPLATE.replace("__ATTR_JSON__", json.dumps(self._attribute))


# --------------------------------------------------------------------------- #
# Output formatting and persistence                                           #
# --------------------------------------------------------------------------- #


class ResultFormatter:
    """Turns the raw ``{url: [...]}`` payload coming from the page into the
    structured document that gets written to disk."""

    def __init__(self, config: ScanConfig) -> None:
        self._config = config

    def format(self, raw: dict[str, list[dict[str, Any]]]) -> dict[str, Any]:
        pages = [self._format_page(url, items) for url, items in raw.items()]
        return {
            "metadata": {
                "scanned_at": datetime.now().isoformat(),
                "attribute":  self._config.attribute,
                "pages":      len(pages),
                "output":     self._config.output_file,
            },
            "pages": pages,
        }

    @staticmethod
    def _format_page(url: str, items: list[dict[str, Any]]) -> dict[str, Any]:
        return {
            "url":         url,
            "total":       len(items),
            "visible":     sum(1 for it in items if it.get("visible")),
            "in_viewport": sum(1 for it in items if it.get("in_viewport")),
            "values":      [it["value"] for it in items],
            "items":       items,
        }


class ResultWriter(ABC):
    """Abstraction over "where the scan document ends up", so the scanner
    doesn't need to know it's a local JSON file."""

    @abstractmethod
    def write(self, document: dict[str, Any]) -> None: ...


class JsonFileResultWriter(ResultWriter):
    def __init__(self, path: str) -> None:
        self._path = path

    def write(self, document: dict[str, Any]) -> None:
        Path(self._path).write_text(
            json.dumps(document, indent=2, ensure_ascii=False),
            encoding="utf-8",
        )


# --------------------------------------------------------------------------- #
# User-facing output                                                          #
# --------------------------------------------------------------------------- #


class Reporter(ABC):
    """Abstraction over progress/result reporting, so AttributeScanner isn't
    hard-wired to print()."""

    @abstractmethod
    def header(self, config: ScanConfig) -> None: ...

    @abstractmethod
    def info(self, message: str) -> None: ...

    @abstractmethod
    def warning(self, message: str) -> None: ...

    @abstractmethod
    def error(self, message: str) -> None: ...

    @abstractmethod
    def saved(self, pages: list[dict[str, Any]], output_file: str) -> None: ...


class ConsoleReporter(Reporter):
    def header(self, config: ScanConfig) -> None:
        print()
        print("=" * 60)
        print("  DOM Attribute Scanner")
        print("=" * 60)
        print(f"  URL       : {config.url}")
        print(f"  Attribute : {config.attribute}")
        print()
        print("  Controls:")
        print("   - Ctrl+Shift+R  - rescan")
        print("   - Ctrl+Shift+S  - save results")
        print("   - Buttons on the in-page panel")
        print("   - Close the browser - auto-save")
        print()
        print("  Scanning starts automatically once the page loads.")
        print("  The panel shows how many matching elements were found")
        print("  and an 'awaiting action' status.")
        print("=" * 60)
        print()

    def info(self, message: str) -> None:
        print(message)

    def warning(self, message: str) -> None:
        print(f"\nWarning: {message}")

    def error(self, message: str) -> None:
        print(f"Error: {message}")

    def saved(self, pages: list[dict[str, Any]], output_file: str) -> None:
        total = sum(p["total"] for p in pages)
        print(f"\nSaved: {len(pages)} page(s), {total} matching element(s) -> {output_file}")
        for page in pages:
            print(f"   {page['url']}")
            print(f"     total: {page['total']}, visible: {page['visible']}")


# --------------------------------------------------------------------------- #
# Browser lifecycle                                                           #
# --------------------------------------------------------------------------- #


class BrowserSession:
    """Owns the Playwright browser/context/page lifecycle, keeping that
    concern out of the scanner itself."""

    def __init__(self, viewport: dict[str, int] | None = None) -> None:
        self._viewport = viewport or DEFAULT_VIEWPORT
        self._playwright = None
        self._browser: Browser | None = None
        self._context: BrowserContext | None = None

    async def __aenter__(self) -> Page:
        self._playwright = await async_playwright().start()
        self._browser = await self._playwright.chromium.launch(headless=False)
        self._context = await self._browser.new_context(viewport=self._viewport)
        return await self._context.new_page()

    async def __aexit__(self, _exc_type, _exc, _tb) -> None:
        try:
            if self._browser:
                await self._browser.close()
        except Exception:
            pass
        if self._playwright:
            await self._playwright.stop()


# --------------------------------------------------------------------------- #
# Orchestration                                                               #
# --------------------------------------------------------------------------- #


class AttributeScanner:
    """Coordinates a browser-based scan for a configurable DOM attribute.
    Depends only on the ResultWriter/Reporter abstractions, so either can be
    swapped (e.g. for tests, or to report to something other than stdout)
    without touching this class."""

    def __init__(
        self,
        config: ScanConfig,
        result_writer: ResultWriter | None = None,
        reporter: Reporter | None = None,
    ) -> None:
        self._config = config
        self._writer = result_writer or JsonFileResultWriter(config.output_file)
        self._reporter = reporter or ConsoleReporter()
        self._formatter = ResultFormatter(config)
        self._script_builder = ScannerScriptBuilder(config.attribute)
        self.saved = False
        self._done = asyncio.Event()

    def _on_save(self, scan_results_json: str) -> bool:
        try:
            raw = json.loads(scan_results_json)
            document = self._formatter.format(raw)
            self._writer.write(document)
            self._reporter.saved(document["pages"], self._config.output_file)
            self.saved = True
            self._done.set()
            return True
        except Exception as exc:
            self._reporter.error(f"failed to save results: {exc}")
            return False

    async def _auto_save(self, page: Page) -> None:
        if self.saved:
            self._done.set()
            return
        try:
            data = await page.evaluate("JSON.stringify(window.__scanResults || {})")
            if data and data not in ("{}", "null"):
                self._reporter.warning("auto-saving on browser close...")
                self._on_save(data)
            else:
                self._reporter.warning("browser closed with no scan data.")
        except Exception:
            pass
        self._done.set()

    async def scan(self) -> None:
        self._reporter.header(self._config)

        async with BrowserSession() as page:
            await page.expose_function("__pySave", self._on_save)
            await page.add_init_script(self._script_builder.build())
            page.on("close", lambda _: asyncio.ensure_future(self._auto_save(page)))

            try:
                await page.goto(
                    self._config.url, wait_until="domcontentloaded", timeout=PAGE_LOAD_TIMEOUT_MS
                )
            except PlaywrightTimeoutError:
                self._reporter.warning("page is slow to load, scanning anyway...")

            try:
                await asyncio.wait_for(self._done.wait(), timeout=AUTO_SAVE_TIMEOUT_S)
            except asyncio.TimeoutError:
                self._reporter.warning("1 hour timeout reached - finishing up")
                await self._auto_save(page)


# --------------------------------------------------------------------------- #
# CLI / entry point                                                           #
# --------------------------------------------------------------------------- #


def parse_args(argv: list[str]) -> ScanConfig:
    parser = argparse.ArgumentParser(
        prog="testid_scanner.py",
        description="Scan a page's DOM for elements carrying a given attribute.",
    )
    parser.add_argument("url", help="page URL to open and scan")
    parser.add_argument("output", nargs="?", default=None, help="output JSON file path")
    parser.add_argument(
        "-a", "--attribute",
        default=DEFAULT_ATTRIBUTE,
        help=f"attribute name to scan for (default: {DEFAULT_ATTRIBUTE})",
    )
    args = parser.parse_args(argv)
    return ScanConfig(url=args.url, attribute=args.attribute, output_file=args.output or "")


async def main() -> None:
    config = parse_args(sys.argv[1:])
    scanner = AttributeScanner(config)
    await scanner.scan()

    if scanner.saved:
        print(f"\nFile saved: {config.output_file}")
    else:
        print("\nFile not saved.")
        sys.exit(1)


if __name__ == "__main__":
    asyncio.run(main())
