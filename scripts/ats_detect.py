"""
Work out which careers system (ATS) a company uses from its careers-page link,
and return a ready-to-use config/companies.json entry.

    detect("Honeywell", "https://careers.honeywell.com")
    -> {"ats_type": "oracle_orc", "ats_identifier": "ibqbjb.fa.ocs.oraclecloud.com/Honeywell", ...}

Steps: (1) match the link itself against known ATS URL shapes, (2) fetch the
page and look for ATS links/hosts in its HTML, (3) optionally render it in a
headless browser and watch the requests it makes. Every candidate is then
test-fetched; the first one that works wins. Name-only lines (no link) try
the company's name as a Greenhouse / Lever / Ashby / SmartRecruiters board.
"""

import html as html_lib
import re
from urllib.parse import urlparse

import requests

from fetchers import FETCHERS, HTML_HEADERS, UA, PlatformMaintenance


class DetectError(Exception):
    pass


# (pattern, builder) - builder(match, page_url) -> (ats_type, ats_identifier, ats_options) or None
def _workday(m, _):
    host, site = m.group(1).lower(), m.group(2)
    if site.lower() in ("wday", "en-us", "job", "jobs", "login"):
        return None
    return "workday", f"{host}/{site}", {}


def _orc(m, page_url):
    host, site = m.group(1).lower(), m.group(2)
    return "oracle_orc", f"{host}/{site}", {"country": "India", "job_url": f"https://{host}/hcmUI/CandidateExperience/en/sites/{site}/job/{{id}}"}


PATTERNS = [
    (r"https?://([a-z0-9-]+\.wd\d+\.myworkdayjobs\.com)/wday/cxs/[^/\"']+/([A-Za-z0-9_\-]+)", _workday),
    (r"https?://([a-z0-9-]+\.wd\d+\.myworkdayjobs\.com)/(?:[a-z]{2}-[A-Z]{2}/)?([A-Za-z0-9_\-]+)", _workday),
    (r"https?://([a-z0-9]+\.fa\.(?:[a-z0-9]+\.)*oraclecloud\.com)/hcmUI/CandidateExperience/[a-z]{2}(?:-[A-Z]{2})?/sites/([A-Za-z0-9_]+)", _orc),
    (r"boards-api\.greenhouse\.io/v1/boards/([A-Za-z0-9_\-]+)", lambda m, _: ("greenhouse", m.group(1), {})),
    (r"(?:job-boards|boards)(?:\.eu)?\.greenhouse\.io/(?:embed/job_board(?:/js)?\?for=)?([A-Za-z0-9_\-]+)", lambda m, _: ("greenhouse", m.group(1), {})),
    (r"api\.lever\.co/v0/postings/([A-Za-z0-9_\-]+)", lambda m, _: ("lever", m.group(1), {})),
    (r"jobs\.(?:eu\.)?lever\.co/([A-Za-z0-9_\-]+)", lambda m, _: ("lever", m.group(1), {})),
    (r"api\.smartrecruiters\.com/v1/companies/([A-Za-z0-9_\-]+)", lambda m, _: ("smartrecruiters", m.group(1), {"country": "in"})),
    (r"(?:jobs|careers)\.smartrecruiters\.com/([A-Za-z0-9_\-]+)", lambda m, _: ("smartrecruiters", m.group(1), {"country": "in"})),
    (r"jobs\.ashbyhq\.com/([A-Za-z0-9_\-.%]+)", lambda m, _: ("ashby", m.group(1), {})),
    (r"api\.ashbyhq\.com/posting-api/job-board/([A-Za-z0-9_\-.%]+)", lambda m, _: ("ashby", m.group(1), {})),
]
_SKIP_SLUGS = {"embed", "v1", "api", "jobs", "job", "careers", "search", "en", "static", "assets"}


def _candidates_from_text(text: str, page_url: str = ""):
    out = []
    for pat, build in PATTERNS:
        for m in re.finditer(pat, text or ""):
            if m.groups() and m.group(m.lastindex or 1).lower() in _SKIP_SLUGS:
                continue
            c = build(m, page_url)
            if c and c not in out:
                out.append(c)
    return out


def _candidates_from_page(page_url: str, html: str):
    out = _candidates_from_text(page_url, page_url) + _candidates_from_text(html, page_url)
    origin = "{0.scheme}://{0.netloc}".format(urlparse(page_url))
    path = urlparse(page_url).path

    # Oracle Recruiting Cloud on a custom domain (careers.ti.com/en/sites/CX,
    # careers.honeywell.com/en/sites/Honeywell): site from the path, pod host from the HTML.
    m_site = re.search(r"/[a-z]{2}(?:-[A-Z]{2})?/sites/([A-Za-z0-9_]+)", path)
    m_host = re.search(r"([a-z0-9]+\.fa\.(?:[a-z0-9]+\.)*oraclecloud\.com)", html or "")
    if m_site and m_host:
        site = m_site.group(1)
        c = ("oracle_orc", f"{m_host.group(1).lower()}/{site}",
             {"country": "India", "job_url": f"{origin}/en/sites/{site}/job/{{id}}"})
        if c not in out:
            out.insert(0, c)

    # Eightfold PCSX sites (e.g. jobs.ericsson.com): {"domain": "ericsson.com"} in the page.
    if re.search(r"eightfold|pcsx", html or "", re.I):
        plain = html_lib.unescape(html or "")
        m_dom = (re.search(r"[\"']domain[\"']\s*:\s*[\"']([a-z0-9.\-]+\.[a-z]{2,})[\"']", plain)
                 or re.search(r"[?&]domain=([a-z0-9.\-]+\.[a-z]{2,})", plain))
        if m_dom:
            host = urlparse(page_url).netloc
            out.append(("eightfold", m_dom.group(1).split(".")[0], {"base_host": host, "domain": m_dom.group(1)}))

    # SuccessFactors Recruiting Marketing ("jobs2web" / RMK search table).
    if re.search(r"jobs2web|rmk-|class=\"jobTitle-link|/search/\?createNewAlert", html or "", re.I):
        first = path.strip("/").split("/")[0] if path.strip("/") else ""
        bases = [origin] + ([f"{origin}/{first}"] if first and first not in ("search", "go", "content") else [])
        for b in bases:
            out.append(("successfactors", urlparse(b).netloc, {"base_url": b, "location_search": "India", "max_results": 250}))
    return out


def _browser_candidates(url: str):
    """Render the page and watch its network traffic (for JS-only career sites)."""
    import asyncio
    from playwright.async_api import async_playwright

    async def run():
        seen = []
        async with async_playwright() as p:
            browser = await p.chromium.launch(headless=True)
            try:
                page = await browser.new_page(user_agent=UA)
                page.on("request", lambda r: seen.append(r.url))
                await page.goto(url, wait_until="domcontentloaded", timeout=45000)
                await page.wait_for_timeout(6000)
                return page.url, await page.content(), "\n".join(seen)
            finally:
                await browser.close()

    final_url, html, traffic = asyncio.run(run())
    return _candidates_from_page(final_url, html + "\n" + traffic)


def _name_slugs(name: str):
    base = re.sub(r"[^A-Za-z0-9 ]", "", name).strip()
    words = base.split()
    slugs = [base.replace(" ", "").lower(), "-".join(w.lower() for w in words), base.replace(" ", "")]
    return list(dict.fromkeys(s for s in slugs if s))


def _guess_from_name(name: str):
    out = []
    for s in _name_slugs(name):
        out += [("greenhouse", s.lower(), {}), ("lever", s.lower(), {}), ("ashby", s, {})]
    out.append(("smartrecruiters", re.sub(r"[^A-Za-z0-9]", "", name), {"country": "in"}))
    return out


def _try(cand):
    ats_type, ident, opts = cand
    postings = FETCHERS[ats_type](ident, **opts)
    if ats_type == "smartrecruiters" and not postings:
        raise DetectError("no SmartRecruiters postings under that name")  # SR answers 200 for any name
    if ats_type in ("greenhouse", "lever", "ashby") and postings is None:
        raise DetectError("empty board")
    return postings


def detect(name: str, url: str = None, use_browser: bool = True, log=print) -> dict:
    """Return {"ats_type", "ats_identifier", "ats_options", "careers_url", "raw_count"} or raise DetectError."""
    tried, candidates = [], []
    if url:
        candidates += _candidates_from_text(url, url)
        try:
            resp = requests.get(url, headers=HTML_HEADERS, timeout=30)
            candidates += _candidates_from_page(resp.url, resp.text)
        except Exception as e:
            log(f"    could not load {url}: {type(e).__name__}")
    else:
        candidates += _guess_from_name(name)

    def attempt(cands):
        for cand in cands:
            if cand in tried:
                continue
            tried.append(cand)
            try:
                postings = _try(cand)
            except PlatformMaintenance:
                raise DetectError(f"{cand[0]} is in maintenance - will retry next run")
            except Exception as e:
                log(f"    {cand[0]} {cand[1]}: no ({type(e).__name__})")
                continue
            log(f"    {cand[0]} {cand[1]}: OK, {len(postings)} postings")
            return {"ats_type": cand[0], "ats_identifier": cand[1], "ats_options": cand[2],
                    "careers_url": url or "", "raw_count": len(postings)}
        return None

    found = attempt(candidates)
    if not found and url and use_browser:
        log("    nothing in the page source - rendering it in a browser...")
        try:
            found = attempt(_browser_candidates(url))
        except Exception as e:
            log(f"    browser check failed: {type(e).__name__}: {str(e)[:80]}")
    if found:
        return found
    if not url:
        raise DetectError("no Greenhouse/Lever/Ashby/SmartRecruiters board under that name - add the careers page link")
    raise DetectError("couldn't recognise this careers site's system (supported: Workday, Oracle, Greenhouse, Lever, "
                      "SmartRecruiters, Ashby, Eightfold, SuccessFactors) - try the link of its job-search page")
