"""
Run this locally to discover ATS backends for unconfirmed companies:
    python scripts/discover_ats.py [--browser]

What it does:
  - For every company in config/companies.json marked "unconfirmed":
  - First attempts lightweight HTTP request to scan for ATS signatures.
  - If --browser is passed (or if static fetch finds no signatures), launches
    headless Playwright Chromium to load the page, follow JS redirects, and
    sniff network requests for JSON job APIs and ATS domains.
  - Saves all discoveries to data/ats_discovery_results.json.
"""

import argparse
import asyncio
import json
import re
from pathlib import Path

import requests

CONFIG_PATH = Path(__file__).parent.parent / "config" / "companies.json"
HEADERS = {
    "User-Agent": "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/120.0.0.0 Safari/537.36"
}

SIGNATURES = {
    "workday": [r"myworkdayjobs\.com", r"wd\d\.myworkday", r"/wday/cxs/"],
    "greenhouse": [r"greenhouse\.io", r"boards\.greenhouse"],
    "lever": [r"jobs\.lever\.co", r"api\.lever\.co"],
    "smartrecruiters": [r"smartrecruiters\.com", r"api\.smartrecruiters\.com"],
    "icims": [r"icims\.com"],
    "avature": [r"avature\.net"],
    "phenom": [r"phenompeople\.com", r"careers\..*\.phenom", r"phenom\.com"],
    "oracle_recruiting_cloud": [r"oraclecloud\.com/hcmUI", r"eightfold\.oraclecloud"],
    "successfactors": [r"successfactors\.com", r"jobs\.sap\.com"],
    "eightfold": [r"eightfold\.ai", r"/api/pcsx/"],
    "taleo": [r"taleo\.net"],
    "ashby": [r"jobs\.ashbyhq\.com"],
}


def detect(haystack: str):
    hits = []
    for ats_name, patterns in SIGNATURES.items():
        for pat in patterns:
            if re.search(pat, haystack, re.IGNORECASE):
                hits.append(ats_name)
                break
    return hits


async def sniff_with_playwright(url: str):
    try:
        from playwright.async_api import async_playwright
    except ImportError:
        return {"error": "Playwright not installed"}

    captured_urls = []
    detected_signatures = set()

    async with async_playwright() as p:
        browser = await p.chromium.launch(headless=True)
        page = await browser.new_page(user_agent=HEADERS["User-Agent"])

        async def on_response(response):
            u = response.url
            captured_urls.append(u)
            for ats_name, patterns in SIGNATURES.items():
                for pat in patterns:
                    if re.search(pat, u, re.IGNORECASE):
                        detected_signatures.add(ats_name)

        page.on("response", on_response)

        try:
            await page.goto(url, wait_until="domcontentloaded", timeout=20000)
            await page.wait_for_timeout(3000)
            final_url = page.url
            content = await page.content()
            for ats in detect(content + " " + final_url):
                detected_signatures.add(ats)
            return {
                "final_url": final_url,
                "detected": sorted(list(detected_signatures)),
                "sniffed_api_candidates": [u for u in captured_urls if any(k in u for k in ["api", "job", "search", "graphql"])][:8]
            }
        except Exception as e:
            return {"error": str(e)}
        finally:
            await browser.close()


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument("--browser", action="store_true", help="Use Playwright browser to sniff dynamic network requests")
    args = parser.parse_args()

    config = json.loads(CONFIG_PATH.read_text())
    results = []

    for company in config["companies"]:
        if company["confidence"] != "unconfirmed" or not company.get("careers_url"):
            continue

        name = company["name"]
        url = company["careers_url"]
        print(f"\nChecking {name} ({url}) ...")

        # Step 1: Lightweight static check
        static_hits = []
        final_url = url
        try:
            resp = requests.get(url, headers=HEADERS, timeout=12, allow_redirects=True)
            final_url = resp.url
            static_hits = detect(resp.text + " " + final_url)
        except Exception as e:
            print(f"  [static check failed] {e}")

        if static_hits:
            print(f"  -> Detected via static check: {static_hits} (Final URL: {final_url})")
            results.append({"name": name, "final_url": final_url, "detected": static_hits, "method": "static"})
            continue

        # Step 2: Playwright browser check if requested or as fallback
        if args.browser:
            print(f"  -> Launching Playwright Chromium sniffer for {name}...")
            pw_res = asyncio.run(sniff_with_playwright(url))
            if "error" in pw_res:
                print(f"  -> Browser error: {pw_res['error']}")
                results.append({"name": name, "error": pw_res["error"], "method": "browser"})
            else:
                detected = pw_res.get("detected", [])
                print(f"  -> Browser detected ATS: {detected} (Final URL: {pw_res.get('final_url')})")
                if pw_res.get("sniffed_api_candidates"):
                    print(f"  -> Sniffed API candidates: {pw_res['sniffed_api_candidates'][:3]}")
                results.append({"name": name, **pw_res, "method": "browser"})
        else:
            print(f"  -> No static signatures found. Run with --browser to inspect network calls.")
            results.append({"name": name, "final_url": final_url, "detected": [], "method": "static"})

    out_path = Path(__file__).parent.parent / "data" / "ats_discovery_results.json"
    out_path.write_text(json.dumps(results, indent=2))
    print(f"\nSaved discovery results to {out_path}")


if __name__ == "__main__":
    main()
