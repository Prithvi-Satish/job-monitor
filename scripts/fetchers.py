"""
One fetch function per ATS / career platform type.

Every fetcher has the signature

    fetch_x(ats_identifier, **ats_options) -> list[dict]

where `ats_options` is the company's optional "ats_options" object in
config/companies.json. Each posting is normalized to:

    {"id": str, "title": str, "location": str, "department": str,
     "url": str, "description": str, "structured_level": str|None}

Fetchers may also attach private keys (leading underscore) that main.py uses
and then strips before reporting:

    _detail_url        consumed by ENRICHERS to pull the full job description
                       (only for new postings that already passed the filters)
    _experience_text   text to scan for "N+ years of experience" without an
                       extra request (e.g. Amazon's basic qualifications)
    _bypass_filters    a synthetic "go check this page" notice that should
                       skip the location / role filters

Fetchers raise FetchError (or PlatformMaintenance) so the run health report
can tell "broken" apart from "zero openings today".
"""

import asyncio
import hashlib
import html as html_lib
import json
import re
import threading
import time
from concurrent.futures import ThreadPoolExecutor
from urllib.parse import quote, urljoin, urlparse

import requests
from bs4 import BeautifulSoup
from requests.adapters import HTTPAdapter
from urllib3.util.retry import Retry

UA = "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/124.0.0.0 Safari/537.36"
HEADERS = {
    "User-Agent": UA,
    "Accept": "application/json, text/plain, */*",
    "Accept-Encoding": "gzip, deflate",
    "Accept-Language": "en-US,en;q=0.9",
}
HTML_HEADERS = {**HEADERS, "Accept": "text/html,application/xhtml+xml,application/xml;q=0.9,*/*;q=0.8"}

# Fetchers that drive a headless browser; main.py runs these on the main thread.
PLAYWRIGHT_TYPES = {"apple_playwright", "honda_india"}


class FetchError(Exception):
    """A fetch failed in a way worth surfacing in the run health report."""


class PlatformMaintenance(FetchError):
    """The ATS is in a scheduled maintenance window (not a broken fetcher)."""


class PartialList(list):
    """Postings from a fetch that stopped early (e.g. rate-limited mid-way).
    main.py reports the source as PARTIAL instead of OK."""
    partial_reason = None


def _partial(postings: list, reason: str) -> list:
    out = PartialList(postings)
    out.partial_reason = reason
    return out


# ---- run time budget ------------------------------------------------------
# main.py sets a deadline so a run always finishes and saves its results
# (GitHub Actions kills a job at its timeout and then nothing gets committed).
_DEADLINE = None


def set_deadline(seconds_from_now: float):
    global _DEADLINE
    _DEADLINE = time.monotonic() + seconds_from_now


def out_of_time() -> bool:
    return _DEADLINE is not None and time.monotonic() >= _DEADLINE


class RateLimited(FetchError):
    pass


class _Throttle:
    """Spaces out requests to one platform across *all* threads, backs off
    together on HTTP 429, and - if the platform keeps refusing - trips a
    breaker so the rest of the run fails fast instead of crawling. (Workday
    rate-limits GitHub's shared servers; long back-offs pushed runs past
    GitHub's 45-minute timeout.)"""

    def __init__(self, name: str, min_interval: float, retry_delays=(5, 15), trip_seconds: float = 900):
        self.name = name
        self.min_interval = min_interval
        self.retry_delays = retry_delays
        self.trip_seconds = trip_seconds
        self._lock = threading.Lock()
        self._next_ok = 0.0
        self._tripped_until = 0.0

    def request(self, sess, method, url, **kw):
        for attempt in range(len(self.retry_delays) + 1):
            if out_of_time():
                raise FetchError("run time budget reached")
            if time.monotonic() < self._tripped_until:
                raise RateLimited(f"{self.name} is rate-limiting this machine (HTTP 429) - skipped for this run")
            with self._lock:
                wait = self._next_ok - time.monotonic()
                if wait > 0:
                    time.sleep(wait)
                self._next_ok = time.monotonic() + self.min_interval
            resp = sess.request(method, url, **kw)
            if resp.status_code != 429:
                return resp
            if attempt < len(self.retry_delays):
                ra = resp.headers.get("Retry-After", "")
                delay = min(float(ra), 30) if ra.isdigit() else self.retry_delays[attempt]
                with self._lock:
                    self._next_ok = max(self._next_ok, time.monotonic() + delay)
        self._tripped_until = time.monotonic() + self.trip_seconds
        raise RateLimited(f"{self.name} is rate-limiting this machine (HTTP 429) - skipped for this run")


WORKDAY_THROTTLE = _Throttle("Workday", min_interval=0.75)


def _session(retries: int = 3, retry_429: bool = True) -> requests.Session:
    s = requests.Session()
    statuses = (429, 500, 502, 503, 504) if retry_429 else (500, 502, 503, 504)
    retry = Retry(
        total=retries, connect=retries, read=retries, status=retries,
        backoff_factor=1.0, status_forcelist=statuses,
        allowed_methods=None, respect_retry_after_header=False, raise_on_status=False,
    )
    adapter = HTTPAdapter(max_retries=retry, pool_maxsize=16)
    s.mount("https://", adapter)
    s.mount("http://", adapter)
    s.headers.update(HEADERS)
    return s


def html_to_text(markup: str) -> str:
    if not markup:
        return ""
    markup = html_lib.unescape(markup)
    if "<" not in markup:
        return re.sub(r"\s+", " ", markup).strip()
    text = BeautifulSoup(markup, "html.parser").get_text(" ", strip=True)
    return re.sub(r"\s+", " ", text)


def _posting(id, title, location, url, department="", description="", structured_level=None, **private):
    p = {
        "id": str(id),
        "title": (title or "").strip(),
        "location": (location or "").strip(),
        "department": department or "",
        "url": url or "",
        "description": description or "",
        "structured_level": structured_level,
    }
    p.update({k: v for k, v in private.items() if v is not None})
    return p


# --------------------------------------------------------------------------
# Workday  (Nvidia, Cisco, Marvell, GlobalFoundries, Samsung, Visa, Walmart, Zeiss)
# --------------------------------------------------------------------------

# Workday's tenant-independent country reference ID for India (it's the value
# Samsung's own SRI-B careers page links with: ?Location_Country=c4f78b...).
WORKDAY_INDIA_COUNTRY_ID = "c4f78be1a8f14da0ab49ce1162348a5e"


_wd_local = threading.local()


def _workday_session() -> requests.Session:
    # One per thread. 429s are handled by WORKDAY_THROTTLE (shared, slower
    # back-off), not by urllib3's quick retries.
    if getattr(_wd_local, "sess", None) is None:
        sess = _session(retry_429=False)
        sess.headers["Content-Type"] = "application/json"
        _wd_local.sess = sess
    return _wd_local.sess


def _workday_get_json(sess, url):
    resp = WORKDAY_THROTTLE.request(sess, "GET", url, timeout=20)
    resp.raise_for_status()
    return resp.json()


def _workday_post(sess, url, payload):
    resp = WORKDAY_THROTTLE.request(sess, "POST", url, json=payload, timeout=30, allow_redirects=False)
    if resp.status_code in (301, 302, 303, 307, 308):
        loc = resp.headers.get("Location", "")
        if "maintenance" in loc.lower():
            raise PlatformMaintenance("Workday is in a scheduled maintenance window - retry later")
        raise FetchError(f"Workday redirected to {loc or '?'} (tenant/site may have moved)")
    if resp.status_code == 422:
        raise FetchError("Workday returned 422 - tenant or site name in ats_identifier is wrong")
    resp.raise_for_status()
    return resp.json()


def _workday_find_facet(facets, country):
    """Return {facetParameter: [ids]} selecting `country`, or None.

    Prefers a value named exactly `country` (a Country facet, e.g. Samsung,
    Nvidia). Otherwise - boards like Cisco only have a location facet - selects
    every location value whose name mentions the country ("Bangalore, India").
    """
    values = []

    def walk(items, parent_param):
        for f in items or []:
            param = f.get("facetParameter") or parent_param
            for v in f.get("values") or []:
                if v.get("values"):
                    walk([v], v.get("facetParameter") or param)
                elif v.get("id"):
                    values.append((param, (v.get("descriptor") or "").strip(), v["id"], v.get("count") or 0))

    walk(facets, None)
    exact = [v for v in values if v[1].lower() == country.lower()]
    if exact:
        exact.sort(key=lambda v: ("country" not in (v[0] or "").lower(), -v[3]))
        return {exact[0][0]: [exact[0][2]]}

    pattern = re.compile(r"\b" + re.escape(country) + r"\b", re.IGNORECASE)
    by_param = {}
    for param, desc, vid, count in values:
        if pattern.search(desc):
            ids, total = by_param.get(param, ([], 0))
            by_param[param] = (ids + [vid], total + count)
    if not by_param:
        return None
    param, (ids, _) = max(by_param.items(), key=lambda kv: kv[1][1])
    return {param: ids}


def fetch_workday(ats_identifier: str, country: str = "India", max_results: int = 1000,
                  fallback_search_terms=None, **_) -> list:
    """
    ats_identifier: '<tenant>.wd<N>.myworkdayjobs.com/<siteName>'

    Uses the board's own Country facet so we get exactly the postings located
    in India (a free-text "India" search misses jobs whose text doesn't say
    India, and matches US cities like Indianapolis). Falls back to keyword
    search only if the board has no country facet.
    """
    host, site = ats_identifier.split("/", 1)
    tenant = host.split(".")[0]
    base = f"https://{host}/wday/cxs/{tenant}/{site}"
    url = f"{base}/jobs"
    sess = _workday_session()

    head = _workday_post(sess, url, {"appliedFacets": {}, "limit": 1, "offset": 0, "searchText": ""})
    plans = []
    facet = _workday_find_facet(head.get("facets") or [], country)
    if facet:
        plans.append((facet, ""))
    elif country.lower() == "india":
        probe_facets = {"Location_Country": [WORKDAY_INDIA_COUNTRY_ID]}
        probe = _workday_post(sess, url, {"appliedFacets": probe_facets, "limit": 1, "offset": 0, "searchText": ""})
        if probe.get("total"):
            plans.append((probe_facets, ""))
    if not plans:
        plans = [({}, term) for term in (fallback_search_terms or [country])]

    postings, seen_ids, stopped = [], set(), None
    for applied, term in plans:
        offset, total = 0, None
        while offset < max_results:
            try:
                data = _workday_post(sess, url, {"appliedFacets": applied, "limit": 20, "offset": offset, "searchText": term})
            except PlatformMaintenance:
                raise
            except Exception as e:
                if offset == 0 and not postings:
                    raise
                stopped = f"stopped at {offset}/{total} jobs: {type(e).__name__}: {str(e)[:90]}"
                break
            jobs = data.get("jobPostings") or []
            if total is None:
                total = data.get("total") or 0
            if not jobs:
                break
            for job in jobs:
                path = job.get("externalPath", "")
                bullets = job.get("bulletFields") or []
                job_id = str(bullets[0] if bullets else path)
                if job_id in seen_ids:
                    continue
                seen_ids.add(job_id)
                postings.append(_posting(
                    job_id, job.get("title"), job.get("locationsText", ""),
                    f"https://{host}/en-US/{site}{path}",
                    _detail_url=f"{base}{path}" if path else None,
                ))
            offset += 20
            if offset >= total:
                break

    # Multi-location postings only say "3 Locations"; pull the real list so the
    # city filter can see it.
    multi = [p for p in postings if re.fullmatch(r"\d+\s+Locations?", p["location"]) and p.get("_detail_url")]
    for p in multi[:200]:
        try:
            info = _workday_get_json(sess, p["_detail_url"]).get("jobPostingInfo") or {}
            locs = [info.get("location")] + list(info.get("additionalLocations") or [])
            p["location"] = "; ".join(l for l in locs if l) or p["location"]
            p["_experience_text"] = html_to_text(info.get("jobDescription", ""))
        except Exception:
            pass
    return _partial(postings, stopped) if stopped else postings


def enrich_workday(posting: dict, _sess=None) -> str:
    # Ignores the caller's session: every Workday call goes through the throttle.
    info = _workday_get_json(_workday_session(), posting["_detail_url"]).get("jobPostingInfo") or {}
    return html_to_text(info.get("jobDescription", ""))


# --------------------------------------------------------------------------
# Oracle Recruiting Cloud  (Oracle, Texas Instruments)
# --------------------------------------------------------------------------

def _orc_search(sess, host, site, limit, offset, extra="", with_facets=False):
    finder = f"findReqs;siteNumber={site},limit={limit},offset={offset}{extra},sortBy=POSTING_DATES_DESC"
    expand = "requisitionList.secondaryLocations"
    if with_facets:
        finder += ",facetsList=LOCATIONS"
        expand += ",locationsFacet"
    url = f"https://{host}/hcmRestApi/resources/latest/recruitingCEJobRequisitions?onlyData=true&expand={expand}&finder={finder}"
    resp = sess.get(url, timeout=30)
    resp.raise_for_status()
    items = resp.json().get("items") or []
    return items[0] if items else {}


def fetch_oracle_orc(ats_identifier: str, job_url: str = None, country: str = "India",
                     max_results: int = 2000, **_) -> list:
    """
    Oracle Recruiting Cloud's public candidate-experience REST API (the same
    calls the careers site makes, no login).
    ats_identifier: '<pod>.fa.<region>.oraclecloud.com/<siteNumber>'
    job_url: public job link template, e.g. 'https://careers.oracle.com/en/sites/jobsearch/job/{id}'
    """
    host, site = ats_identifier.split("/", 1)
    sess = _session()
    head = _orc_search(sess, host, site, 1, 0, with_facets=True)
    loc_id = next((f.get("Id") for f in head.get("locationsFacet") or []
                   if (f.get("Name") or "").strip().lower() == country.lower()), None)
    extra = f",locationId={loc_id}" if loc_id else f",keyword=%22{quote(country)}%22"
    template = job_url or f"https://{host}/hcmUI/CandidateExperience/en/sites/{site}/job/{{id}}"

    postings, seen_ids = [], set()
    offset, total, page_size = 0, None, 200
    while offset < max_results:
        if out_of_time():
            return _partial(postings, "run time budget reached")
        try:
            page = _orc_search(sess, host, site, page_size, offset, extra)
        except Exception as e:
            if offset == 0:
                raise
            return _partial(postings, f"stopped at {offset}/{total} jobs: {type(e).__name__}")
        reqs = page.get("requisitionList") or []
        if total is None:
            total = page.get("TotalJobsCount") or 0
        for r in reqs:
            rid = str(r.get("Id"))
            if rid in seen_ids:
                continue
            seen_ids.add(rid)
            locs = [r.get("PrimaryLocation")] + [s.get("Name") for s in r.get("secondaryLocations") or []]
            postings.append(_posting(
                rid, r.get("Title"), "; ".join(dict.fromkeys(l for l in locs if l)),
                template.format(id=rid),
                department=r.get("JobFamily") or r.get("JobFunction") or "",
                description=r.get("ShortDescriptionStr") or "",
                _detail_url=(f"https://{host}/hcmRestApi/resources/latest/recruitingCEJobRequisitionDetails"
                             f"?expand=all&onlyData=true&finder=ById;Id=%22{rid}%22,siteNumber={site}"),
            ))
        offset += page_size
        if not reqs or offset >= total:
            break
        time.sleep(0.2)
    return postings


def enrich_orc(posting: dict, sess=None) -> str:
    resp = (sess or _session()).get(posting["_detail_url"], timeout=25)
    resp.raise_for_status()
    item = (resp.json().get("items") or [{}])[0]
    parts = [item.get(k) or "" for k in ("ExternalQualificationsStr", "ExternalResponsibilitiesStr", "ExternalDescriptionStr")]
    return html_to_text(" ".join(parts))


# --------------------------------------------------------------------------
# Greenhouse / Lever / SmartRecruiters
# --------------------------------------------------------------------------

def fetch_greenhouse(ats_identifier: str, **_) -> list:
    """ats_identifier = board token, e.g. 'fourkites'"""
    resp = _session().get(f"https://boards-api.greenhouse.io/v1/boards/{ats_identifier}/jobs?content=true", timeout=30)
    resp.raise_for_status()
    return [
        _posting(
            job.get("id"), job.get("title"), (job.get("location") or {}).get("name", ""),
            job.get("absolute_url", ""),
            department=", ".join(d.get("name", "") for d in job.get("departments", [])),
            description=html_to_text(job.get("content", "")),
        )
        for job in resp.json().get("jobs", [])
    ]


def fetch_lever(ats_identifier: str, **_) -> list:
    """ats_identifier = company slug"""
    resp = _session().get(f"https://api.lever.co/v0/postings/{ats_identifier}?mode=json", timeout=30)
    resp.raise_for_status()
    out = []
    for job in resp.json():
        cats = job.get("categories") or {}
        out.append(_posting(
            job.get("id"), job.get("text"), cats.get("location", ""), job.get("hostedUrl", ""),
            department=cats.get("team", ""), description=job.get("descriptionPlain", ""),
            structured_level=cats.get("commitment"),
        ))
    return out


def fetch_ashby(ats_identifier: str, **_) -> list:
    """ats_identifier = Ashby job-board name (jobs.ashbyhq.com/<name>)."""
    resp = _session().get(f"https://api.ashbyhq.com/posting-api/job-board/{ats_identifier}",
                          params={"includeCompensation": "false"}, timeout=30)
    resp.raise_for_status()
    out = []
    for job in resp.json().get("jobs", []):
        if job.get("isListed") is False:
            continue
        locs = [job.get("location")] + [s.get("location") for s in job.get("secondaryLocations") or []]
        out.append(_posting(
            job.get("id"), job.get("title"), "; ".join(dict.fromkeys(l for l in locs if l)),
            job.get("jobUrl") or f"https://jobs.ashbyhq.com/{ats_identifier}/{job.get('id')}",
            department=job.get("department") or job.get("team") or "",
            structured_level=job.get("employmentType"),
            _experience_text=job.get("descriptionPlain") or None,
        ))
    return out


def fetch_smartrecruiters(ats_identifier: str, country: str = None, max_results: int = 1000, **_) -> list:
    """
    ats_identifier = SmartRecruiters company identifier, e.g. 'WesternDigital'.
    country = ISO code ('in') - filters server-side so we page through India
    jobs only instead of the company's whole global list.
    """
    sess = _session()
    url = f"https://api.smartrecruiters.com/v1/companies/{ats_identifier}/postings"
    postings, offset = [], 0
    while offset < max_results:
        params = {"limit": 100, "offset": offset}
        if country:
            params["country"] = country
        resp = sess.get(url, params=params, timeout=30)
        resp.raise_for_status()
        data = resp.json()
        content = data.get("content") or []
        for job in content:
            loc = job.get("location") or {}
            city, ctry = loc.get("city", ""), loc.get("country", "")
            postings.append(_posting(
                job.get("id"), job.get("name"),
                f"{city}, {ctry}" if city and ctry else (city or ctry),
                f"https://jobs.smartrecruiters.com/{ats_identifier}/{job.get('id')}",
                department=(job.get("department") or {}).get("label", ""),
                structured_level=(job.get("experienceLevel") or {}).get("label"),
            ))
        offset += 100
        if not content or offset >= (data.get("totalFound") or 0):
            break
    return postings


# --------------------------------------------------------------------------
# SuccessFactors Recruiting Marketing sites (EY, ANZ, SAP's legacy site)
# --------------------------------------------------------------------------

_SF_LEGACY_BASES = {
    "ey": "https://careers.ey.com/ey",
    "sap": "https://careers.sap.com",
    "anz": "https://careers.anz.com",
}


def _sf_page(sess, base, location_search, startrow, sort_newest):
    url = f"{base}/search/?createNewAlert=false&q=&locationsearch={quote(location_search)}&startrow={startrow}"
    if sort_newest:
        url += "&sortColumn=referencedate&sortDirection=desc"
    resp = sess.get(url, headers=HTML_HEADERS, timeout=90)
    resp.raise_for_status()
    soup = BeautifulSoup(resp.text, "html.parser")
    total = None
    label = soup.select_one(".paginationLabel")
    if label:
        m = re.search(r"of\s+([\d,]+)", label.get_text(" ", strip=True))
        if m:
            total = int(m.group(1).replace(",", ""))
    rows = []
    for row in soup.select("tr.data-row"):
        a = row.select_one("a.jobTitle-link")
        if not a:
            continue
        href = a.get("href", "")
        loc = row.select_one(".jobLocation")
        m = re.search(r"/(\d{5,})/?(?:\?|$)", href)
        rows.append(_posting(
            m.group(1) if m else href, a.get_text(strip=True),
            loc.get_text(" ", strip=True) if loc else location_search,
            urljoin(resp.url, href),
        ))
    return rows, total


def fetch_successfactors(ats_identifier: str, base_url: str = None, location_search: str = "India",
                         max_results: int = 250, sort_newest: bool = True, workers: int = 6, **_) -> list:
    """
    Scrapes the public search results table. Pages are fetched in parallel and
    sorted newest-first, so big boards (EY has 3,000+ India jobs at ~25s per
    page) are capped to the most recent `max_results` - enough for a monitor
    that runs twice a day.
    """
    base = (base_url or _SF_LEGACY_BASES.get(ats_identifier.lower()) or f"https://{ats_identifier}").rstrip("/")
    sess = _session()
    first, total = _sf_page(sess, base, location_search, 0, sort_newest)
    limit = min(total if total is not None else len(first), max_results)
    starts = list(range(len(first) or 25, limit, 25)) if first else []

    results = list(first)
    if starts:
        def grab(start):
            if out_of_time():
                return []
            try:
                return _sf_page(sess, base, location_search, start, sort_newest)[0]
            except Exception:
                return []
        with ThreadPoolExecutor(max_workers=workers) as ex:
            for rows in ex.map(grab, starts):
                results.extend(rows)

    seen_ids, out = set(), []
    for p in results:
        if p["id"] not in seen_ids:
            seen_ids.add(p["id"])
            out.append(p)
    if starts and out_of_time() and len(results) < limit - 25:
        return _partial(out, f"run time budget reached after {len(results)}/{limit} jobs")
    return out


# --------------------------------------------------------------------------
# SAP: new SmartRecruiters-backed site (jobs.sap.com) + legacy SuccessFactors site
# --------------------------------------------------------------------------

def _next_flight_text(page_html: str) -> str:
    """Concatenate a Next.js App Router page's embedded RSC payload strings."""
    out = []
    for lit in re.findall(r'self\.__next_f\.push\(\[1,("(?:[^"\\]|\\.)*")\]\)', page_html):
        try:
            out.append(json.loads(lit))
        except ValueError:
            continue
    return "".join(out)


def _sap_new_site(sess, country, max_pages):
    jobs, ids, total = [], set(), None
    for page_no in range(1, max_pages + 1):
        resp = sess.get("https://jobs.sap.com/en/jobs/", params={"country": country, "page": page_no},
                        headers=HTML_HEADERS, timeout=40)
        resp.raise_for_status()
        flight = _next_flight_text(resp.text)
        m = re.search(r'"totalJobs":(\d+)', flight)
        if m and total is None:
            total = int(m.group(1))
        i = flight.find('"jobs":[', m.end() if m else 0)
        if i < 0:
            break
        arr, _ = json.JSONDecoder().raw_decode(flight, i + len('"jobs":'))
        fresh = [j for j in arr if j.get("id") and j["id"] not in ids]
        if not fresh:
            break
        for j in fresh:
            ids.add(j["id"])
            jobs.append(_posting(
                j["id"], j.get("title"), j.get("locations", ""),
                urljoin("https://jobs.sap.com", j.get("url", "")),
                department=j.get("teams", ""), structured_level=j.get("contractType"),
            ))
        if total is not None and len(jobs) >= total:
            break
        time.sleep(0.3)
    if total is None:
        raise FetchError("jobs.sap.com page layout changed (no totalJobs in payload)")
    return jobs


def fetch_sap(ats_identifier: str = "sap", country: str = "India", max_pages: int = 30,
              legacy_base_url: str = "https://careers.sap.com", **_) -> list:
    """SAP is mid-migration: most roles are on the new jobs.sap.com, some remain
    on the old careers.sap.com. Fetch both."""
    sess = _session()
    postings, errors = [], []
    try:
        postings.extend(_sap_new_site(sess, country, max_pages))
    except Exception as e:
        errors.append(f"jobs.sap.com: {e}")
    if legacy_base_url:
        try:
            postings.extend(fetch_successfactors("sap", base_url=legacy_base_url, location_search=country, max_results=500))
        except Exception as e:
            errors.append(f"careers.sap.com: {e}")
    if errors and not postings:
        raise FetchError("; ".join(errors))
    return postings


# --------------------------------------------------------------------------
# IBM  (careers.ibm.com is backed by IBM's public search API)
# --------------------------------------------------------------------------

def fetch_ibm(ats_identifier: str = "careers.ibm.com", country: str = "India", levels=None,
              max_results: int = 6000, **_) -> list:
    """
    field_keyword_05 = country, _08 = job category, _18 = experience level
    (Internship / Entry Level / Professional), _19 = city.
    levels: optional list of experience levels to keep, filtered server-side
    (e.g. ["Entry Level", "Internship"]).
    """
    must = [{"term": {"field_keyword_05": country}}]
    if levels:
        must.append({"terms": {"field_keyword_18": list(levels)}})
    sess = _session()
    url = "https://www-api.ibm.com/search/api/v2"
    source = ["title", "url", "description", "field_keyword_05", "field_keyword_08",
              "field_keyword_18", "field_keyword_19", "field_text_01"]
    postings, seen_ids, frm, total = [], set(), 0, None
    while frm < max_results:
        if out_of_time():
            return _partial(postings, "run time budget reached")
        body = {
            "appId": "careers", "scopes": ["careers2"], "query": {"bool": {"must": []}},
            "post_filter": {"bool": {"must": must}},
            # dcdate+_id gives a stable order; sorting by _score (all equal for a
            # match-all query) reshuffles between pages and drops ~15% of jobs.
            "size": 100, "from": frm, "sort": [{"dcdate": "desc"}, {"_id": "asc"}], "lang": "zz",
            "localeSelector": {}, "sm": {"query": "", "lang": "zz"}, "_source": source,
        }
        try:
            resp = sess.post(url, json=body, timeout=30)
            resp.raise_for_status()
            hits_obj = resp.json().get("hits") or {}
        except Exception as e:
            if frm == 0:
                raise
            return _partial(postings, f"stopped at {frm}/{total} jobs: {type(e).__name__}")
        if total is None:
            total = (hits_obj.get("total") or {}).get("value", 0)
        hits = hits_obj.get("hits") or []
        for h in hits:
            s = h.get("_source") or {}
            job_url = s.get("url", "")
            m = re.search(r"jobId=(\d+)", job_url)
            jid = str(s.get("field_text_01") or (m.group(1) if m else h.get("_id")))
            if jid in seen_ids:
                continue
            seen_ids.add(jid)
            postings.append(_posting(
                jid, s.get("title"), s.get("field_keyword_19") or country, job_url,
                department=s.get("field_keyword_08") or "", description=s.get("description") or "",
                structured_level=s.get("field_keyword_18"),
            ))
        frm += 100
        if not hits or frm >= total:
            break
        time.sleep(0.1)
    return postings


# --------------------------------------------------------------------------
# Amazon
# --------------------------------------------------------------------------

def fetch_amazon_custom(ats_identifier: str = None, country: str = "IND", max_results: int = 2500, **_) -> list:
    """amazon.jobs search.json, newest first, paged with offset (India has ~2,000 open roles)."""
    sess = _session()
    postings, seen_ids, offset, total = [], set(), 0, None
    while offset < max_results:
        if out_of_time():
            return _partial(postings, "run time budget reached")
        params = {"country": country, "result_limit": 100, "offset": offset, "sort": "recent"}
        try:
            resp = sess.get("https://www.amazon.jobs/en/search.json", params=params, timeout=30)
            resp.raise_for_status()
            data = resp.json()
        except Exception as e:
            if offset == 0:
                raise
            return _partial(postings, f"stopped at {offset}/{total} jobs: {type(e).__name__}")
        if total is None:
            total = data.get("hits") or 0
        jobs = data.get("jobs") or []
        for job in jobs:
            jid = str(job.get("id_icims") or job.get("job_path"))
            if jid in seen_ids:
                continue
            seen_ids.add(jid)
            postings.append(_posting(
                jid, job.get("title"), job.get("normalized_location", ""),
                f"https://www.amazon.jobs{job.get('job_path', '')}",
                department=job.get("business_category", ""),
                description=job.get("description_short", ""),
                _experience_text=html_to_text(job.get("basic_qualifications", "")),
            ))
        offset += 100
        if not jobs or offset >= total:
            break
        time.sleep(0.2)
    return postings


# --------------------------------------------------------------------------
# Eightfold (Microsoft, Qualcomm, Ericsson)
# --------------------------------------------------------------------------

EIGHTFOLD_HOSTS = {
    "microsoft": "apply.careers.microsoft.com",
    "qualcomm": "careers.qualcomm.com",
    "ericsson": "jobs.ericsson.com",
}


def _eightfold_page(url):
    """GET one PCSX page, riding out the frequent 429s (about 1 in 4 requests)."""
    last_err = None
    for attempt in range(7):
        if out_of_time():
            raise FetchError("run time budget reached")
        try:
            resp = requests.get(url, headers=HEADERS, timeout=20)
            if resp.status_code == 429:
                time.sleep(min(3.0 * (attempt + 1), 15))
                continue
            resp.raise_for_status()
            return resp.json().get("data") or {}
        except Exception as e:
            last_err = e
            time.sleep(1.5)
    raise FetchError(f"Eightfold kept failing ({last_err or 'HTTP 429 rate limit'})")


def fetch_eightfold(ats_identifier: str, country: str = "India", max_results: int = 1500,
                    base_host: str = None, domain: str = None, **_) -> list:
    """
    Eightfold AI career sites (PCSX platform): Microsoft, Qualcomm, Ericsson.
    Uses the `location` filter (exact India set - Qualcomm has ~550, more than
    the old 300 cap) rather than a free-text "India" query, which matched
    2,000+ global Microsoft jobs.
    """
    ident = ats_identifier.lower()
    base_host = base_host or EIGHTFOLD_HOSTS.get(ident)
    if base_host:
        domain = domain or f"{ident}.com"
        postings, seen_ids, start, total = [], set(), 0, None
        while start < max_results:
            if out_of_time():
                return _partial(postings, "run time budget reached")
            url = f"https://{base_host}/api/pcsx/search?domain={domain}&query=&location={quote(country)}&start={start}"
            try:
                data = _eightfold_page(url)
            except FetchError as e:
                if start == 0:
                    raise
                return _partial(postings, f"stopped at {start}/{total} jobs: {e}")
            positions = data.get("positions") or []
            if total is None:
                total = data.get("count") or 0
            if not positions:
                break
            for p in positions:
                job_id = str(p.get("atsJobId") or p.get("id"))
                if job_id in seen_ids:
                    continue
                seen_ids.add(job_id)
                locs = p.get("locations") or []
                loc_str = "; ".join(locs) if isinstance(locs, list) else str(locs)
                raw_url = p.get("positionUrl") or f"/careers/job/{job_id}"
                job_url = f"https://{base_host}{raw_url}" if raw_url.startswith("/") else raw_url
                postings.append(_posting(job_id, p.get("name", ""), loc_str, job_url, department=p.get("department", "")))
            start += len(positions)
            if start >= total:
                break
            time.sleep(0.6)
        return postings

    postings = []

    # Generic Eightfold fallback
    resp = requests.get(f"https://{ats_identifier}.eightfold.ai/api/apply/v2/jobs",
                        params={"domain": f"{ats_identifier}.com", "location": "India", "num": 50},
                        headers=HEADERS, timeout=20)
    resp.raise_for_status()
    for job in resp.json().get("positions", []):
        postings.append(_posting(job.get("id"), job.get("name", ""), job.get("location", ""),
                                 job.get("canonicalPositionUrl", ""), department=job.get("department", "")))
    return postings


# --------------------------------------------------------------------------
# LinkedIn guest job search (LinkedIn itself; MathWorks' own LinkedIn posts)
# --------------------------------------------------------------------------

def fetch_linkedin_guest(ats_identifier: str = None, company_id: str = None, keywords: str = None,
                         company_name: str = None, location: str = "India", max_results: int = 100, **_) -> list:
    """
    LinkedIn's public (logged-out) job search. Use either:
      company_id   - LinkedIn numeric company ID (f_C filter), e.g. '1337' for LinkedIn
      company_name - keep only cards whose company line matches this name
    """
    if company_id is None and ats_identifier and str(ats_identifier).isdigit():
        company_id = str(ats_identifier)
    if keywords is None:
        keywords = company_name or ""
    sess = _session(retries=2)
    postings, seen_ids, start = [], set(), 0
    while start < max_results:
        if out_of_time():
            return _partial(postings, "run time budget reached")
        params = {"keywords": keywords, "location": location, "start": start}
        if company_id:
            params["f_C"] = company_id
        try:
            resp = sess.get("https://www.linkedin.com/jobs-guest/jobs/api/seeMoreJobPostings/search",
                            params=params, headers=HTML_HEADERS, timeout=20)
        except Exception:
            if start == 0:
                raise
            break
        if resp.status_code == 429:
            if start == 0:
                raise FetchError("LinkedIn rate-limited the guest search (429) - retry later")
            return _partial(postings, f"LinkedIn rate-limited (429) after {start} results")
        if resp.status_code != 200:
            if start == 0:
                raise FetchError(f"LinkedIn guest search returned HTTP {resp.status_code}")
            break

        cards = BeautifulSoup(resp.text, "html.parser").select("li")
        if not cards:
            break
        for c in cards:
            t_el = c.select_one(".base-search-card__title")
            a_el = c.select_one("a.base-card__full-link")
            if not t_el or not a_el:
                continue
            co_el = c.select_one(".base-search-card__subtitle")
            if company_name and (not co_el or company_name.lower() not in co_el.get_text(" ", strip=True).lower()):
                continue
            href = a_el.get("href", "")
            urn = c.select_one("[data-entity-urn]")
            m = re.search(r"(\d{6,})", urn["data-entity-urn"]) if urn else None
            m = m or re.search(r"-(\d{6,})(?:\?|$)", href)
            job_id = m.group(1) if m else href.split("?")[0]
            if job_id in seen_ids:
                continue
            seen_ids.add(job_id)
            l_el = c.select_one(".job-search-card__location")
            postings.append(_posting(job_id, t_el.get_text(strip=True),
                                     l_el.get_text(strip=True) if l_el else location, href.split("?")[0]))
        start += len(cards)
        time.sleep(1.0)
    return postings


# --------------------------------------------------------------------------
# LG
# --------------------------------------------------------------------------

def fetch_lg(ats_identifier: str = "globalcareers.lge.com", max_pages: int = 5, **_) -> list:
    """LG Global Careers REST API, filtered to Indian locations."""
    postings, seen_ids = [], set()
    sess = _session()
    for page in range(1, max_pages + 1):
        try:
            r = sess.get(f"https://globalcareers.lge.com/api/job/v1/jobs/?page={page}&size=100", timeout=20)
            r.raise_for_status()
            data = r.json().get("data", {})
        except Exception:
            if page == 1:
                raise
            break
        job_list = data.get("list", [])
        if not job_list:
            break
        for j in job_list:
            cntry = j.get("cntryCd") or ""
            cntry_name = (j.get("cntryNm") or "").lower()
            loc = j.get("location") or ""
            if cntry == "IN" or "india" in cntry_name or any(
                city in loc.lower() for city in ["bengaluru", "bangalore", "noida", "delhi", "pune", "hyderabad", "chennai"]
            ):
                jid = str(j.get("id"))
                if jid in seen_ids:  # the API repeats jobs across pages
                    continue
                seen_ids.add(jid)
                postings.append(_posting(
                    jid, j.get("title", ""), f"{loc}, India" if loc else "India",
                    f"https://globalcareers.lge.com/jobs/{jid}",
                    department=j.get("jobFamily") or "", description=j.get("content", ""),
                ))
        time.sleep(0.2)
    return postings


# --------------------------------------------------------------------------
# Small company sites
# --------------------------------------------------------------------------

def fetch_squarespace_careers(ats_identifier: str, **_) -> list:
    """
    A Squarespace careers page that links to one page per role (PIMIC:
    https://www.pimic.ai/careers -> /careers/<slug>). Reads each role page
    for its title, 'Location' line and description.
    """
    sess = _session()
    listing = ats_identifier if ats_identifier.startswith("http") else f"https://{ats_identifier}"
    resp = sess.get(listing, headers=HTML_HEADERS, timeout=30)
    resp.raise_for_status()
    prefix = urlparse(resp.url).path.rstrip("/") + "/"
    soup = BeautifulSoup(resp.text, "html.parser")
    links = {}
    for a in soup.select("a[href]"):
        path = urlparse(urljoin(resp.url, a["href"])).path
        if path.startswith(prefix) and len(path) > len(prefix):
            text = a.get_text(" ", strip=True)
            if text and text.lower() not in ("apply", "apply now", "learn more"):
                links.setdefault(path, text)
            else:
                links.setdefault(path, "")

    postings = []
    for path, link_text in links.items():
        url = urljoin(resp.url, path)
        try:
            page = BeautifulSoup(sess.get(url, headers=HTML_HEADERS, timeout=30).text, "html.parser")
        except Exception:
            continue
        h1 = page.select_one("h1")
        title = (h1.get_text(" ", strip=True) if h1 else "") or link_text or path.rsplit("/", 1)[-1].replace("-", " ").title()
        main = page.select_one("main, article, #page") or page
        text = re.sub(r"\s+", " ", main.get_text(" ", strip=True))
        m = re.search(r"Location\s*:?\s*([A-Za-z][A-Za-z ,/&()\-]{1,80}?)(?=\s*(?:\.|Employment|Education|Experience|Position|Job Type|$))", text)
        # Full page text only feeds the years-of-experience check: a chip
        # startup's boilerplate ("silicon", "RTL"...) would trip the hardware
        # filter for every role, including software/IT ones.
        postings.append(_posting(
            path.rstrip("/").rsplit("/", 1)[-1], title, m.group(1).strip() if m else "", url,
            _experience_text=text,
        ))
    return postings


async def _render_body_text(url: str, ready_re: str, max_wait_ms: int = 30000) -> tuple:
    """Render `url` and poll its text until `ready_re` matches or the text stops
    changing. Returns (text, ready_matched)."""
    from playwright.async_api import async_playwright
    async with async_playwright() as p:
        browser = await p.chromium.launch(headless=True)
        try:
            page = await browser.new_page(user_agent=UA)
            await page.goto(url, wait_until="domcontentloaded", timeout=45000)
            last, stable, waited = "", 0, 0
            while waited < max_wait_ms:
                await page.wait_for_timeout(1500)
                waited += 1500
                text = await page.inner_text("body")
                if re.search(ready_re, text, re.IGNORECASE):
                    return text, True
                stable = stable + 1 if text == last and len(text) > 300 else 0
                last = text
                if stable >= 4 and waited >= 12000:
                    break
            return last, False
        finally:
            await browser.close()


HCIL_JOBS_API = "https://www.hondacarindia.com/api/getJobOpenings"
HCIL_CAREERS = "https://www.hondacarindia.com/careers"
HMSI_CAREERS = "https://hmsi.turbohire.co/careerpage/ac210007-77a2-4e11-91b9-79697a126680"


def _pick(d: dict, keys):
    for k in keys:
        v = d.get(k)
        if isinstance(v, (str, int)) and str(v).strip():
            return str(v).strip()
    return ""


def fetch_honda_india(ats_identifier: str = None, **_) -> list:
    """
    Honda's two India employers:
      * Honda Cars India (Greater Noida) - JSON feed behind hondacarindia.com/careers
      * Honda Motorcycle & Scooter India (Gurugram/Manesar) - TurboHire page
    Both had zero openings when this was written, so the HCIL field names are
    matched loosely, and HMSI is watched for its "no vacancies" message going
    away (you get one "go check the page" alert when openings appear).
    """
    sess = _session()
    postings, errors = [], []

    try:
        resp = sess.get(HCIL_JOBS_API, timeout=25)
        resp.raise_for_status()
        items = resp.json().get("data") or []
        for it in items if isinstance(items, list) else []:
            if not isinstance(it, dict):
                continue
            title = _pick(it, ["JobTitle", "jobTitle", "title", "Title", "Designation", "designation", "PositionName", "position", "name"])
            slug = _pick(it, ["slug", "Slug", "JobSlug", "jobSlug", "PageUrl", "pageUrl", "url", "Url"])
            jid = _pick(it, ["JobCode", "jobCode", "Id", "id", "JobId", "jobId"]) or slug or title
            url = slug if slug.startswith("http") else (f"{HCIL_CAREERS}/{slug.strip('/')}" if slug else HCIL_CAREERS)
            postings.append(_posting(
                f"hcil-{jid}", title or "Honda Cars India opening", _pick(it, ["Location", "location", "JobLocation", "jobLocation", "City", "city"]) or "Greater Noida, India",
                url, department=_pick(it, ["Department", "department", "Function", "function"]),
                description=html_to_text(_pick(it, ["Description", "description", "JobDescription", "jobDescription"])),
            ))
    except Exception as e:
        errors.append(f"Honda Cars India: {e}")

    try:
        text, empty = asyncio.run(_render_body_text(HMSI_CAREERS, r"no vacanc|no open (?:positions|jobs)|no jobs"))
        if len(text.strip()) < 300:
            raise FetchError("HMSI careers page did not render")
        if not empty:
            digest = hashlib.sha1(re.sub(r"\d+", "", text).encode("utf-8")).hexdigest()[:12]
            postings.append(_posting(
                f"hmsi-page-{digest}", "HMSI (Honda 2-Wheelers India) careers page now lists openings - check it",
                "Gurugram, India", HMSI_CAREERS, _bypass_filters=True,
            ))
    except Exception as e:
        errors.append(f"HMSI: {e}")

    if len(errors) == 2:
        raise FetchError("; ".join(errors))
    return postings


# --------------------------------------------------------------------------
# Apple (headless browser - no public API)
# --------------------------------------------------------------------------

def fetch_apple_playwright(ats_identifier: str = "jobs.apple.com", max_pages: int = 15, **_) -> list:
    """Renders jobs.apple.com's India search page by page and reads the job links."""
    async def _run():
        from playwright.async_api import async_playwright
        jobs, ids = [], set()
        async with async_playwright() as p:
            browser = await p.chromium.launch(headless=True)
            page = await browser.new_page(user_agent=UA)
            try:
                for page_no in range(1, max_pages + 1):
                    if out_of_time():
                        break
                    await page.goto(f"https://jobs.apple.com/en-in/search?location=india-INDC&page={page_no}",
                                    wait_until="domcontentloaded", timeout=30000)
                    await page.wait_for_timeout(3500)
                    extracted = await page.eval_on_selector_all(
                        "h3 a[href*='/details/']",
                        """links => links.map(a => ({
                            title: a.innerText.trim(),
                            href: a.href,
                            containerText: a.parentElement && a.parentElement.parentElement ? a.parentElement.parentElement.innerText : ''
                        }))""",
                    )
                    fresh = 0
                    for item in extracted:
                        href, title = item["href"], item["title"]
                        if not href or not title:
                            continue
                        m = re.search(r"/details/([\w-]+)/", href)
                        job_id = m.group(1) if m else href
                        if job_id in ids:
                            continue
                        ids.add(job_id)
                        fresh += 1
                        jobs.append(_posting(job_id, title, "India", href, description=item.get("containerText", "")))
                    if not fresh:
                        break
            finally:
                await browser.close()
        return jobs

    return asyncio.run(_run())


FETCHERS = {
    "workday": fetch_workday,
    "oracle_orc": fetch_oracle_orc,
    "greenhouse": fetch_greenhouse,
    "lever": fetch_lever,
    "ashby": fetch_ashby,
    "smartrecruiters": fetch_smartrecruiters,
    "successfactors": fetch_successfactors,
    "sap": fetch_sap,
    "ibm": fetch_ibm,
    "amazon_custom": fetch_amazon_custom,
    "eightfold": fetch_eightfold,
    "linkedin_guest": fetch_linkedin_guest,
    "lg_custom": fetch_lg,
    "squarespace_careers": fetch_squarespace_careers,
    "honda_india": fetch_honda_india,
    "apple_playwright": fetch_apple_playwright,
}

# Pull a full description for new, filter-passing postings so "5+ years"
# requirements buried in the body can be enforced.
ENRICHERS = {
    "workday": enrich_workday,
    "oracle_orc": enrich_orc,
}
