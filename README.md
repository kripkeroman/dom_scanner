# DOM Attribute Scanner

An interactive, browser-driven tool for auditing test attributes (e.g.
`data-testid`, `data-qa`, `data-test`) across a web page. It opens the page
in a real Chromium browser via [Playwright](https://playwright.dev/python/),
scans the DOM, and shows a live status panel so you can navigate the app
and re-scan as you go before saving the results to JSON.

## Features

- **Configurable attribute** — scan for any attribute name (`data-testid`,
  `data-qa`, `data-cy`, ...), passed in via a CLI flag, not hardcoded.
- **Live in-page panel** — shows how many matching elements were found on
  the current page, with buttons to rescan / save / close.
- **Hotkeys** — `Ctrl+Shift+R` to rescan, `Ctrl+Shift+S` to save.
- **Auto re-scan on SPA navigation** — detects URL changes (React/Vue/etc.
  routers) and re-scans after the new view renders.
- **Auto-save on browser close** — if you close the browser without
  explicitly saving, the last scan is written out automatically.
- **Rich per-element metadata** — visibility, viewport intersection,
  nesting depth/parent relative to other matching elements, direct
  matching children, trimmed text content, `aria-label`, `role`.

## Requirements

- Python 3.9+
- [Playwright](https://playwright.dev/python/) for Python

## Installation

```bash
pip install playwright
playwright install chromium
```

## Usage

```bash
python testid_scanner.py <url> [output.json] [-a ATTRIBUTE]
```

| Argument            | Description                                                        |
|---------------------|----------------------------------------------------------------------|
| `url`                | Page URL to open and scan (required).                              |
| `output`             | Output JSON file path. Defaults to `<attribute>_<timestamp>.json`. |
| `-a`, `--attribute`  | Attribute name to scan for. Defaults to `data-testid`.             |

### Examples

```bash
# Scan with the default data-testid attribute
python testid_scanner.py https://example.com

# Scan for a custom attribute and a specific output file
python testid_scanner.py https://example.com report.json --attribute data-qa
```

A browser window opens and the page is scanned automatically once it loads.
Browse the app as needed — every SPA navigation triggers a re-scan, and you
can also use the on-page panel or hotkeys at any time. Results accumulate
per URL, so a single output file can capture multiple pages/views from one
session. Closing the browser saves automatically if you haven't already.

## Output format

```json
{
  "metadata": {
    "scanned_at": "2026-07-01T02:30:00.000000",
    "attribute": "data-testid",
    "pages": 1,
    "output": "data_testid_20260701_023000.json"
  },
  "pages": [
    {
      "url": "https://example.com/",
      "total": 12,
      "visible": 10,
      "in_viewport": 6,
      "values": ["header", "submit-button", "..."],
      "items": [
        {
          "value": "submit-button",
          "tag": "button",
          "visible": true,
          "in_viewport": true,
          "depth": 1,
          "parent_value": "form",
          "children": [],
          "text": "Submit",
          "aria_label": null,
          "role": null
        }
      ]
    }
  ]
}
```

## Design

The script is organized around single-responsibility, composable classes
rather than one monolithic script:

| Component               | Responsibility                                                    |
|--------------------------|---------------------------------------------------------------------|
| `ScanConfig`             | Immutable value object: URL, target attribute, output path.       |
| `ScannerScriptBuilder`   | Builds the injectable JS scanner for a given attribute.           |
| `ResultFormatter`        | Converts raw per-URL scan data into the output document shape.    |
| `ResultWriter` (ABC)     | Persistence abstraction; `JsonFileResultWriter` is the default.   |
| `Reporter` (ABC)         | User-facing output abstraction; `ConsoleReporter` is the default. |
| `BrowserSession`         | Owns the Playwright browser/context/page lifecycle.               |
| `AttributeScanner`       | Orchestrates a scan using the components above.                   |

`AttributeScanner` depends only on the `ResultWriter` and `Reporter`
abstractions (constructor-injected, defaulting to the JSON/console
implementations), so either can be swapped — e.g. for tests, or to report
results somewhere other than stdout — without modifying the scanner itself.
