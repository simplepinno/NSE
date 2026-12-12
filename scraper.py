"""NSE snapshot scraper.

Opens nse.co.ke, clicks through every tab and dropdown option, and saves every
visible table as CSV under data/YYYY-MM-DD/HHMM/. Also logs the background
(JSON/AJAX) requests the page makes, so a direct data feed can be found later.
"""
import base64
import csv
import hashlib
import json
import re
import subprocess
import sys
import urllib.request
from datetime import datetime
from pathlib import Path
from zoneinfo import ZoneInfo

from playwright.sync_api import sync_playwright

HOME = "https://www.nse.co.ke/"
STATS = "https://www.nse.co.ke/dataservices/market-statistics/"
STATS_TABS = [
    "Market Statistics Summary",
    "Equity Statistics",
    "Bonds Statistics",
    "Derivatives Statistics",
    "USP Statistics",
]
HOME_TABS = ["Gainers", "Losers", "Movers"]

NOW = datetime.now(ZoneInfo("Africa/Nairobi"))
OUT = Path("data") / NOW.strftime("%Y-%m-%d") / NOW.strftime("%H%M")
OUT.mkdir(parents=True, exist_ok=True)

manifest = {"scraped_at": NOW.isoformat(), "market_status": None, "entries": [], "errors": []}
manifest["collection_id"] = f"{NOW:%Y-%m-%d}/{NOW:%H%M}"
manifest["status"] = "in_progress"
(OUT / "manifest.json").write_text(json.dumps(manifest, indent=1), encoding="utf-8")
net_log = []

JS_TABLES = r"""
() => [...document.querySelectorAll('table')]
  .filter(t => t.offsetParent !== null)
  .map(t => [...t.querySelectorAll('tr')]
      // only this table's own rows (not rows of tables nested inside it)
      .filter(tr => tr.closest('table') === t)
      .map(tr => [...tr.children]
          .filter(c => c.tagName === 'TH' || c.tagName === 'TD')
          // a cell that wraps a nested table is blank here; the nested table is saved on its own
          .map(c => c.querySelector('table') ? '' : c.innerText.trim().replace(/\s+/g, ' ')))
      .filter(r => r.some(c => c !== '')))
"""


def slug(text):
    return re.sub(r"[^a-z0-9]+", "_", text.lower()).strip("_")[:80] or "x"


def as_of(page):
    m = re.search(r"Statistics\s+as\s+of\s+([0-9A-Za-z\-]+)", page.inner_text("body"), re.I)
    return m.group(1) if m else ""


def visible_tables(page):
    return [t for t in page.evaluate(JS_TABLES) if t]


def save(section, option, tables, stamp):
    """Write each table with data rows to CSV; record empties in the manifest."""
    saved = 0
    for i, rows in enumerate(tables):
        # skip placeholder tables whose cells are all blank (hidden tabs)
        if not any(c.strip() for r in rows for c in r):
            continue
        entry ={"section": section, "option": option, "table": i, "rows": len(rows) - 1, "as_of": stamp}
        if len(rows) <= 1:
            entry["note"] = "no data"
            manifest["entries"].append(entry)
            continue
        name = f"{slug(section)}__{slug(option)}__{i}.csv"
        with open(OUT / name, "w", newline="", encoding="utf-8") as f:
            w = csv.writer(f)
            w.writerow(["scraped_at", "as_of", "option"] + rows[0])
            for r in rows[1:]:
                w.writerow([NOW.isoformat(), stamp, option] + r)
        entry["file"] = name
        manifest["entries"].append(entry)
        saved += 1
    return saved


def accept_cookies(page):
    try:
        page.get_by_text("Accept All", exact=True).first.click(timeout=3000)
    except Exception:
        pass


def settle(page, ms=1200):
    try:
        page.wait_for_load_state("networkidle", timeout=5000)
    except Exception:
        pass
    page.wait_for_timeout(ms)


def scrape_home(page):
    page.goto(HOME, wait_until="domcontentloaded", timeout=60000)
    accept_cookies(page)
    settle(page, 2000)
    body = page.inner_text("body")
    m = re.search(r"Market Status:\s*(\w+).*?Current Trading Date\s*-\s*([\d/]+)", body, re.S)
    if m:
        manifest["market_status"] = {"status": m.group(1), "trading_date": m.group(2)}
    page.wait_for_timeout(3000)
    save_api_json()


def find_rows(obj):
    """Return the largest list of dicts found anywhere in a JSON object."""
    best = []

    def walk(o):
        nonlocal best
        if isinstance(o, list):
            if o and all(isinstance(x, dict) for x in o) and len(o) > len(best):
                best = o
            for x in o:
                walk(x)
        elif isinstance(o, dict):
            for v in o.values():
                walk(v)

    walk(obj)
    if not best and isinstance(obj, dict):
        best = [obj]
    return best


def save_api_json():
    """Save every nseticker API response (gainers, losers, movers, ticker) as JSON + CSV."""
    latest = {}
    for n in net_log:
        if "/nseticker/api/" in n["url"] and n["status"] == 200:
            latest[n["url"]] = n
    for url, n in latest.items():
        name = slug(url.split("/api/")[-1])
        try:
            data = json.loads(n["body"])
        except Exception as e:
            manifest["errors"].append(f"api/{name}: bad json ({e})")
            continue
        (OUT / f"api_{name}.json").write_text(n["body"], encoding="utf-8")
        rows = find_rows(data)
        if name == "v1_ticker" and not any(r.get("issuer") for r in rows):
            manifest["errors"].append("api/v1_ticker: response has no ticker records with issuer symbols")
            manifest["entries"].append(
                {"section": "api", "option": name, "rows": len(rows),
                 "note": "invalid ticker response"}
            )
            continue
        if not rows:
            manifest["entries"].append({"section": "api", "option": name, "rows": 0, "note": "no data"})
            continue
        keys = list(dict.fromkeys(k for r in rows for k in r))
        manifest.setdefault("api_schemas", {})[name] = sorted(keys)
        fname = f"api_{name}.csv"
        with open(OUT / fname, "w", newline="", encoding="utf-8") as f:
            w = csv.writer(f)
            w.writerow(["scraped_at"] + keys)
            for r in rows:
                w.writerow([NOW.isoformat()] + [json.dumps(r.get(k)) if isinstance(r.get(k), (dict, list)) else r.get(k, "") for k in keys])
        manifest["entries"].append({"section": "api", "option": name, "rows": len(rows), "file": fname})


JS_FETCH = r"""
async (url) => {
  const r = await fetch(url, {credentials: 'include'});
  if (!r.ok) return {status: r.status};
  const blob = await r.blob();
  const b64 = await new Promise((res, rej) => {
    const fr = new FileReader();
    fr.onload = () => res(String(fr.result).split(',')[1] || '');
    fr.onerror = rej;
    fr.readAsDataURL(blob);
  });
  return {status: r.status, b64};
}
"""


def fetch_pdf(page, href):
    """Download via the browser's own network stack (Playwright's request.get chokes on
    NSE's response headers: 'Missing expected CR after header value'). Falls back to urllib."""
    err = ""
    try:
        res = page.evaluate(JS_FETCH, href)
        if res.get("b64"):
            data = base64.b64decode(res["b64"])
            if data[:4] == b"%PDF":
                return data, ""
            err = "browser fetch: not a PDF"
        else:
            err = f"browser fetch: HTTP {res.get('status')}"
    except Exception as e:
        err = f"browser fetch: {str(e).splitlines()[0][:150]}"
    try:
        req = urllib.request.Request(href, headers={"User-Agent": "Mozilla/5.0", "Accept": "*/*"})
        with urllib.request.urlopen(req, timeout=60) as r:
            data = r.read()
        if data[:4] == b"%PDF":
            return data, ""
        err += "; urllib: not a PDF"
    except Exception as e:
        err += f"; urllib: {str(e)[:150]}"
    return None, err


def download_pdfs(page):
    """Check the daily price-list PDFs (equity, bond, derivatives, USP weekly) on every run.

    A PDF is saved only when it is new or its content changed, under
    data/pdfs/YYYY-MM-DD/HHMM/<file>.pdf (the run that saved it). Every run also writes
    pdf_status.csv in its own run folder (new / updated / unchanged, and where the file lives),
    and data/pdfs/index.csv lists every PDF with the run that first saved it.
    """
    pdf_root = Path("data") / "pdfs"
    pdf_root.mkdir(parents=True, exist_ok=True)
    run_dir = pdf_root / NOW.strftime("%Y-%m-%d") / NOW.strftime("%H%M")
    # versions already on disk; folder names sort oldest to newest
    versions = {}
    for p in sorted(pdf_root.rglob("*.pdf")):
        versions.setdefault(p.name, []).append(p)
    hrefs = page.eval_on_selector_all(
        "a[href$='.pdf']",
        "els => els.map(e => [(e.textContent || '').trim(), e.href])",
    )
    seen = set()
    rows = []
    for text, href in hrefs:
        fname = href.split("/")[-1]
        if "download" not in text.lower() or fname in seen:
            continue
        seen.add(fname)
        data, err = fetch_pdf(page, href)
        if not data:
            manifest["errors"].append(f"pdf {fname}: {err}")
            continue
        digest = hashlib.sha256(data).hexdigest()
        prev = versions.get(fname, [])
        if prev and hashlib.sha256(prev[-1].read_bytes()).hexdigest() == digest:
            status, path = "unchanged", prev[-1]
        else:
            status = "updated" if prev else "new"
            run_dir.mkdir(parents=True, exist_ok=True)
            path = run_dir / fname
            path.write_bytes(data)
            versions.setdefault(fname, []).append(path)
        rel = path.relative_to(pdf_root).as_posix()
        first = versions[fname][0].parent.relative_to(pdf_root).as_posix()
        rows.append([fname, status, f"data/pdfs/{rel}", first, len(data), digest[:12]])
        manifest["entries"].append(
            {"section": "pdf", "option": text, "file": f"../../pdfs/{rel}", "status": status}
        )
    with open(OUT / "pdf_status.csv", "w", newline="", encoding="utf-8") as f:
        w = csv.writer(f)
        w.writerow(["file", "status", "stored_at", "first_saved_run", "bytes", "sha256_12"])
        w.writerows(rows)
    with open(pdf_root / "index.csv", "w", newline="", encoding="utf-8") as f:
        w = csv.writer(f)
        w.writerow(["file", "first_saved_run", "latest_saved_run", "versions", "latest_path"])
        for name, paths in sorted(versions.items()):
            w.writerow([
                name,
                paths[0].parent.relative_to(pdf_root).as_posix(),
                paths[-1].parent.relative_to(pdf_root).as_posix(),
                len(paths),
                f"data/pdfs/{paths[-1].relative_to(pdf_root).as_posix()}",
            ])


def scrape_stats(page):
    page.goto(STATS, wait_until="domcontentloaded", timeout=60000)
    accept_cookies(page)
    settle(page, 2000)
    download_pdfs(page)
    for tab in STATS_TABS:
        try:
            page.get_by_text(tab, exact=True).first.click(timeout=8000)
            settle(page, 800)
            if page.locator("select:visible").count() == 0:
                save(tab, "all", visible_tables(page), as_of(page))
                continue
            options = [
                o.strip()
                for o in page.locator("select:visible").first.locator("option").all_inner_texts()
                if o.strip() and not o.strip().lower().startswith("select")
            ]
            for opt in options:
                try:
                    page.locator("select:visible").first.select_option(label=opt)
                    settle(page)
                    save(tab, opt, visible_tables(page), as_of(page))
                except Exception as e:
                    manifest["errors"].append(f"{tab}/{opt}: {e}")
        except Exception as e:
            manifest["errors"].append(f"{tab}: {e}")


def main():
    with sync_playwright() as p:
        browser = p.chromium.launch()
        ctx = browser.new_context(viewport={"width": 1280, "height": 1800})
        # block web fonts so screenshots never hang on "waiting for fonts to load"
        ctx.route("**/*.{woff,woff2,ttf,otf}", lambda route: route.abort())
        page = ctx.new_page()

        def on_response(resp):
            try:
                ctype = resp.headers.get("content-type", "")
                if "json" in ctype or "admin-ajax" in resp.url or "wp-json" in resp.url:
                    net_log.append({
                        "url": resp.url,
                        "method": resp.request.method,
                        "post_data": resp.request.post_data,
                        "status": resp.status,
                        "body": resp.text()[:500000 if "/nseticker/" in resp.url else 20000],
                    })
            except Exception:
                pass

        page.on("response", on_response)
        for fn in (scrape_home, scrape_stats):
            try:
                fn(page)
            except Exception as e:
                manifest["errors"].append(f"{fn.__name__}: {e}")
                try:
                    page.screenshot(path=str(OUT / f"error_{fn.__name__}.png"), timeout=5000)
                except Exception as se:
                    manifest["errors"].append(f"{fn.__name__} screenshot failed: {se}")
        browser.close()

    (OUT / "network_log.json").write_text(json.dumps(net_log, indent=1), encoding="utf-8")
    ticker_saved = any(
        entry.get("section") == "api"
        and entry.get("option") == "v1_ticker"
        and entry.get("rows", 0) > 0
        and entry.get("file")
        for entry in manifest["entries"]
    )
    if not ticker_saved:
        manifest["errors"].append("required API response api_v1_ticker.csv was not collected")
    manifest["status"] = (
        "complete"
        if ticker_saved and not manifest["errors"]
        else "failed"
    )
    (OUT / "manifest.json").write_text(json.dumps(manifest, indent=1), encoding="utf-8")
    summary = [
        f"{n['method']} {n['status']} {n['url']} post={str(n['post_data'])[:200]} len={len(n['body'])}"
        for n in net_log
        if "google" not in n["url"] and "cookie" not in n["url"].lower()
    ]
    (OUT / "network_summary.txt").write_text("\n".join(summary), encoding="utf-8")
    print("=== ERRORS ===")
    for err in manifest["errors"]:
        print(err[:300])
    print("=== EMPTY ON SITE (no rows) ===")
    for e in manifest["entries"]:
        if e.get("note") == "no data":
            print(f"{e['section']} / {e['option']}")
    print("=== NETWORK (first 25) ===")
    for line in summary[:25]:
        print(line)
    files = sum(1 for e in manifest["entries"] if "file" in e)
    print(f"Saved {files} tables, {len(manifest['errors'])} errors, {len(net_log)} network calls logged")
    try:
        subprocess.run([sys.executable, "merge.py"], check=True, timeout=300)
    except Exception as e:
        print(f"merge failed: {e}")
    sys.exit(0 if manifest["status"] == "complete" and files else 1)


if __name__ == "__main__":
    main()
