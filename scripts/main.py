"""
Daily entry point. Run with:
    python scripts/main.py

For each enabled company in config/companies.json:
  1. fetch current postings via the matching fetcher (companies run in parallel)
  2. keep only postings in this company's india_locations
  3. apply filters.matches() (configurable via config/filters.json or CLI flags)
  4. diff against data/seen_postings.json (persisted between runs)
  5. for new matches, read the full description where the ATS supports it and
     drop roles whose body asks for more than max_years_experience_allowed
  6. write a formatted report (with a per-company source-health table) and
     notify about anything new, plus any source that keeps failing
"""

import argparse
import datetime
import json
import re
import sys
import threading
import time
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path

if hasattr(sys.stdout, "reconfigure"):
    sys.stdout.reconfigure(encoding="utf-8", errors="replace")
if hasattr(sys.stderr, "reconfigure"):
    sys.stderr.reconfigure(encoding="utf-8", errors="replace")

sys.path.insert(0, str(Path(__file__).parent))

from fetchers import ENRICHERS, FETCHERS, PLAYWRIGHT_TYPES, PlatformMaintenance, _session, out_of_time, set_deadline
from filters import _CFG, classify_job_tier, matches, parse_min_years, required_years
import notify
import add_companies

ROOT = Path(__file__).parent.parent
COMPANIES_PATH = ROOT / "config" / "companies.json"
SEEN_PATH = ROOT / "data" / "seen_postings.json"
HEALTH_PATH = ROOT / "data" / "fetch_health.json"
EXPERIENCE_CACHE_PATH = ROOT / "data" / "experience_cache.json"
DEFAULT_REPORT_PATH = ROOT / "data" / "latest_job_postings.txt"

RUNNABLE_CONFIDENCE = {"confirmed", "partially_confirmed", "confirmed_hard_to_automate", "fallback_source"}
FAILURE_ALERT_THRESHOLD = 3  # consecutive failed runs before a source gets a notification

_print_lock = threading.Lock()


def log(msg: str):
    with _print_lock:
        print(msg, flush=True)


def _load_json(path: Path, default):
    if not path.exists():
        return default
    try:
        return json.loads(path.read_text(encoding="utf-8"))
    except Exception:
        return default


def _save_json(path: Path, data):
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(data, indent=2, sort_keys=True, ensure_ascii=False), encoding="utf-8")


def load_seen() -> set:
    return set(_load_json(SEEN_PATH, []))


def save_seen(seen: set):
    SEEN_PATH.parent.mkdir(parents=True, exist_ok=True)
    SEEN_PATH.write_text(json.dumps(sorted(seen), indent=2), encoding="utf-8")


def location_matches(posting_loc: str, target_locations: list) -> bool:
    if not target_locations:
        return True
    loc_lower = (posting_loc or "").lower()
    for loc in target_locations:
        if re.search(r"\b" + re.escape(loc.lower().strip()) + r"\b", loc_lower):
            return True
    return False


def _public(p: dict) -> dict:
    return {k: v for k, v in p.items() if not k.startswith("_")}


def run_company(company: dict, seen: set, exp_cache: dict) -> dict:
    """Fetch + filter one company. Never raises; returns a result dict with
    new postings, health status and the experience-cache entries it used."""
    name = company["name"]
    ats_type = company["ats_type"]
    result = {"name": name, "status": "ok", "error": None, "raw": 0, "in_location": 0,
              "matched": 0, "new": [], "current": [], "too_experienced": 0, "seconds": 0.0, "cache": {}}
    t0 = time.time()

    fetcher = FETCHERS.get(ats_type)
    if not fetcher:
        result.update(status="no_fetcher", error=f"no fetcher for ats_type={ats_type}")
        return result

    ats_id = company.get("ats_identifier")
    opts = company.get("ats_options") or {}
    try:
        postings = fetcher(ats_id, **opts) if ats_id else fetcher(**opts)
    except PlatformMaintenance as e:
        result.update(status="maintenance", error=str(e), seconds=time.time() - t0)
        return result
    except Exception as e:
        result.update(status="error", error=f"{type(e).__name__}: {str(e)[:200]}", seconds=time.time() - t0)
        return result

    result["raw"] = len(postings)
    partial_reason = getattr(postings, "partial_reason", None)
    if partial_reason:  # fetch stopped early (e.g. rate-limited) - keep what we got, but say so
        result.update(status="partial", error=partial_reason)
    max_exp = _CFG.get("max_years_experience_allowed", 3)
    enricher = ENRICHERS.get(ats_type)
    sess = _session(retries=2) if enricher else None
    # Per-company title exclusions, e.g. Apple's retail-store roles ("IN-Technical Specialist").
    exclude_re = re.compile(company["exclude_title_regex"], re.IGNORECASE) if company.get("exclude_title_regex") else None

    keys_this_run = set()
    for p in postings:
        key = f"{name}::{p['id']}"
        if key in keys_this_run:  # some sources list a job more than once
            continue
        keys_this_run.add(key)
        bypass = p.get("_bypass_filters")
        if not bypass and not location_matches(p["location"], company.get("india_locations", [])):
            continue
        result["in_location"] += 1
        if not bypass and exclude_re and exclude_re.search(p["title"]):
            continue
        if not bypass and not matches(p["title"], p.get("description", ""), p.get("department", ""),
                                      p.get("structured_level"), url=p.get("url", "")):
            continue
        result["matched"] += 1
        is_new = key not in seen  # seen ones still go in the "all open roles" report

        tier, tier_label = classify_job_tier(p["title"], p.get("description", ""), p.get("structured_level"))

        # Full-description experience check (not for internships / synthetic notices).
        years = None
        title_years = parse_min_years(p["title"])
        if title_years is not None and not bypass:
            years = title_years  # e.g. "SW Engineer (1 - 2 years of exp)"; already vetted by matches()
        elif not bypass and tier != 1:
            if key in exp_cache:
                years = exp_cache[key]
            else:
                text = p.get("_experience_text")
                if text is None and enricher and p.get("_detail_url") and not out_of_time():
                    try:
                        text = enricher(p, sess)
                    except Exception:
                        text = None
                    time.sleep(0.1)
                if text is not None:
                    years = required_years(text)
                    result["cache"][key] = years
            if key in exp_cache:
                result["cache"][key] = years
            if years is not None and years > max_exp:
                result["too_experienced"] += 1
                continue
            if years in (0, 1) and tier == 3:
                tier, tier_label = 2, "FRESHER_CAMPUS"
            elif years is not None and years >= 2 and tier == 2:
                # e.g. "Data Engineer I" whose description asks for 3+ years
                tier, tier_label = 3, "FULLTIME_1_TO_3_YRS"

        p = _public(p)
        p.update(tier=tier, tier_label=tier_label, company=name, is_new=is_new,
                 careers_url=company.get("careers_url", ""), required_years=years)
        result["current"].append(p)
        if is_new:
            result["new"].append(p)

    result["seconds"] = time.time() - t0
    return result


def update_health(health: dict, results: list) -> list:
    """Record per-source outcomes; return alert strings for sources that just
    crossed the consecutive-failure threshold or recovered."""
    now = datetime.datetime.now().isoformat(timespec="seconds")
    alerts = []
    for r in results:
        h = health.setdefault(r["name"], {"consecutive_failures": 0})
        h["last_run"] = now
        h["last_status"] = r["status"]
        if r["status"] == "ok":
            if h.get("consecutive_failures", 0) >= FAILURE_ALERT_THRESHOLD:
                alerts.append(f"✅ {r['name']} is fetching again ({r['raw']} postings).")
            h["consecutive_failures"] = 0
            h["last_ok"] = now
            h["last_raw"] = r["raw"]
            h.pop("last_error", None)
        elif r["status"] in ("error", "partial"):
            h["consecutive_failures"] = h.get("consecutive_failures", 0) + 1
            h["last_error"] = r["error"]
            if r["status"] == "partial":
                h["last_raw"] = r["raw"]
            if h["consecutive_failures"] == FAILURE_ALERT_THRESHOLD:
                what = "returned incomplete results" if r["status"] == "partial" else "failed"
                alerts.append(f"⚠️ {r['name']} has {what} {FAILURE_ALERT_THRESHOLD} runs in a row: {r['error']}")
        elif r["status"] == "needs_setup":
            if h.get("last_error") != r["error"]:  # tell once, not every run
                alerts.append(f"⚠️ Couldn't add {r['name']} from add_companies.txt: {r['error']}")
            h["last_error"] = r["error"]
        else:
            h["last_error"] = r["error"]
    return alerts


def health_lines(results: list) -> list:
    lines = ["=" * 80, "SOURCE HEALTH (this run)", "=" * 80,
             f"  {'Company':<20} {'Status':<12} {'Fetched':>7} {'InLoc':>6} {'Match':>6} {'New':>5} {'>Exp':>5} {'Secs':>6}"]
    for r in sorted(results, key=lambda r: (r["status"] != "ok", r["name"].lower())):
        status = r["status"].upper().replace("_", " ")
        if r["status"] == "ok" and r["raw"] == 0:
            status = "OK (0)"
        lines.append(f"  {r['name']:<20} {status:<12} {r['raw']:>7} {r['in_location']:>6} {r['matched']:>6} "
                     f"{len(r['new']):>5} {r['too_experienced']:>5} {r['seconds']:>6.1f}")
        if r.get("error"):
            lines.append(f"      -> {r['error']}")
    lines.append("")
    lines.append("  Fetched = postings returned by the source, InLoc = in your target cities,")
    lines.append("  Match = passed role filters, New = not seen before, >Exp = dropped because the")
    lines.append("  full description asks for more years than max_years_experience_allowed.")
    return lines


def save_postings_to_txt(postings: list, output_path: Path, results: list = None):
    output_path.parent.mkdir(parents=True, exist_ok=True)
    timestamp = datetime.datetime.now().strftime("%Y-%m-%d %H:%M:%S")

    for p in postings:
        if "tier" not in p:
            p["tier"], p["tier_label"] = classify_job_tier(p.get("title", ""), p.get("description", ""), p.get("structured_level"))

    t1 = [p for p in postings if p.get("tier") == 1]
    t2 = [p for p in postings if p.get("tier") == 2]
    t3 = [p for p in postings if p.get("tier") == 3]

    lines = [
        "=" * 80,
        f"JOB MONITOR RESULTS — {timestamp}",
        f"Total Postings Found: {len(postings)} | Internships: {len(t1)} | Freshers (0-1y): {len(t2)} | Full-Time (1-3y): {len(t3)}",
        "This file lists only postings NEW since the last run. All open matching roles, with clickable links:",
        f"  {output_path.with_suffix('.html').name} (open in a browser)  |  {output_path.with_suffix('.md').name} (on GitHub / phone)",
        "In VS Code, Ctrl+Click a link below to open it.",
        "=" * 80,
        "",
    ]
    if not postings:
        lines.append("No matching postings found for this query/run.")
        lines.append("")
    else:
        idx = 1
        sections = [
            ("⭐ SECTION 1: INTERNSHIPS & APPRENTICESHIPS (Priority 1)", t1),
            ("🎓 SECTION 2: FRESHERS & EARLY TALENT (0-1 YRS) (Priority 2)", t2),
            ("💼 SECTION 3: FULL-TIME TECH ROLES (1-3 YRS) (Priority 3)", t3),
        ]
        for section_title, section_postings in sections:
            if not section_postings:
                continue
            lines.extend(["=" * 80, section_title, "=" * 80, ""])
            section_postings.sort(key=lambda p: (p.get("company", "").upper(), p.get("title", "")))
            for p in section_postings:
                exp = p.get("required_years")
                lines.extend([
                    f"[{idx}] {p.get('company', '').upper()}",
                    "-" * 80,
                    f"  Title:       {p.get('title', 'N/A')}",
                    f"  Location:    {p.get('location', 'N/A')}",
                    f"  Department:  {p.get('department', 'N/A') or 'N/A'}",
                    *( [f"  Experience:  {exp}+ years (from description)"] if exp is not None else [] ),
                    f"  Job Link:    {p.get('url', 'N/A')}",
                    f"  Career Site: {p.get('careers_url', 'N/A')}",
                    "-" * 80,
                    "",
                ])
                idx += 1

    if results:
        lines.extend(health_lines(results))

    output_path.write_text("\n".join(lines), encoding="utf-8")
    print(f"\n[output] Formatted results saved to: {output_path}")


_HTML_TEMPLATE = """<!doctype html>
<html lang="en">
<head>
<meta charset="utf-8">
<meta name="viewport" content="width=device-width, initial-scale=1">
<title>Job monitor - __TIMESTAMP__</title>
<style>
  :root { color-scheme: light dark; --bg:#fafafa; --fg:#1d1d1f; --muted:#6b6b70; --card:#fff; --line:#e3e3e6; --accent:#0a66c2;
          --t1:#b45309; --t2:#047857; --t3:#4b5563; }
  @media (prefers-color-scheme: dark) { :root { --bg:#151517; --fg:#ececef; --muted:#9a9aa2; --card:#1e1e21; --line:#2e2e33; --accent:#6cb2ff;
          --t1:#f59e0b; --t2:#34d399; --t3:#9ca3af; } }
  * { box-sizing: border-box; }
  body { margin:0; font:15px/1.45 system-ui,-apple-system,"Segoe UI",Roboto,sans-serif; background:var(--bg); color:var(--fg); }
  header { position:sticky; top:0; z-index:2; background:var(--bg); border-bottom:1px solid var(--line); padding:14px 20px 12px; }
  h1 { font-size:18px; margin:0 0 2px; }
  .sub { color:var(--muted); font-size:13px; }
  .controls { display:flex; flex-wrap:wrap; gap:8px; margin-top:10px; align-items:center; }
  input, select { font:inherit; padding:6px 10px; border:1px solid var(--line); border-radius:8px; background:var(--card); color:var(--fg); }
  input[type=search] { flex:1 1 260px; min-width:200px; }
  .tabs button { font:inherit; border:1px solid var(--line); background:var(--card); color:var(--fg); padding:6px 12px; border-radius:999px; cursor:pointer; }
  .tabs button.on { background:var(--fg); color:var(--bg); border-color:var(--fg); }
  main { padding:12px 20px 40px; max-width:1100px; }
  .count { color:var(--muted); font-size:13px; margin:6px 0 10px; }
  .job { background:var(--card); border:1px solid var(--line); border-radius:10px; padding:10px 14px; margin-bottom:8px; }
  .job a.title { font-weight:600; color:var(--accent); text-decoration:none; font-size:15.5px; }
  .job a.title:hover { text-decoration:underline; }
  .meta { color:var(--muted); font-size:13px; margin-top:2px; display:flex; flex-wrap:wrap; gap:4px 14px; }
  .co { font-weight:600; color:var(--fg); }
  .tier { font-size:11.5px; font-weight:600; padding:1px 8px; border-radius:999px; border:1px solid currentColor; }
  .tier1 { color:var(--t1); } .tier2 { color:var(--t2); } .tier3 { color:var(--t3); }
  .site { font-size:12.5px; color:var(--muted); }
  .new { font-size:11px; font-weight:700; letter-spacing:.04em; color:#fff; background:#dc2626; padding:1px 7px; border-radius:999px; margin-right:6px; vertical-align:2px; }
  label.chk { display:flex; gap:6px; align-items:center; font-size:14px; cursor:pointer; }
  details { margin-top:28px; } summary { cursor:pointer; font-weight:600; }
  table { border-collapse:collapse; font-size:13px; margin-top:8px; }
  th, td { text-align:right; padding:4px 10px; border-bottom:1px solid var(--line); font-variant-numeric:tabular-nums; }
  th:first-child, td:first-child, td.st { text-align:left; }
  .bad { color:#dc2626; }
</style>
</head>
<body>
<header>
  <h1>Job monitor - open roles matching your filters</h1>
  <div class="sub">__TIMESTAMP__ &middot; __SUMMARY__</div>
  <div class="controls">
    <input type="search" id="q" placeholder="Search title, company, location..." autofocus>
    <select id="co"><option value="">All companies</option></select>
    <select id="loc"><option value="">All cities</option></select>
    <span class="tabs" id="tabs">
      <button data-t="" class="on">All</button>
      <button data-t="1">Internships</button>
      <button data-t="2">Freshers</button>
      <button data-t="3">1-3 yrs</button>
    </span>
    <label class="chk"><input type="checkbox" id="newonly"> New only</label>
  </div>
</header>
<main>
  <div class="count" id="count"></div>
  <div id="list"></div>
  __HEALTH__
</main>
<script id="data" type="application/json">__DATA__</script>
<script>
const jobs = JSON.parse(document.getElementById('data').textContent);
const TIER = {1:'Internship', 2:'Fresher', 3:'1-3 yrs'};
const CITIES = ['Bengaluru|Bangalore','Hyderabad','Noida','Delhi','Gurugram|Gurgaon','Pune','Chennai','Mumbai','Kolkata','Kochi'];
const $ = id => document.getElementById(id);
let tier = '';
[...new Set(jobs.map(j => j.company))].sort().forEach(c => $('co').add(new Option(`${c} (${jobs.filter(j=>j.company===c).length})`, c)));
CITIES.forEach(c => $('loc').add(new Option(c.split('|')[0], c)));
function esc(s) { return String(s ?? '').replace(/[&<>"']/g, ch => ({'&':'&amp;','<':'&lt;','>':'&gt;','"':'&quot;',"'":'&#39;'}[ch])); }
function render() {
  const q = $('q').value.trim().toLowerCase(), co = $('co').value, loc = $('loc').value;
  const locRe = loc ? new RegExp('\\\\b(' + loc + ')\\\\b', 'i') : null;
  const newOnly = $('newonly').checked;
  const shown = jobs.filter(j => (!tier || String(j.tier) === tier) && (!co || j.company === co) && (!newOnly || j.is_new)
      && (!locRe || locRe.test(j.location)) && (!q || (j.title + ' ' + j.company + ' ' + j.location + ' ' + j.department).toLowerCase().includes(q)));
  $('count').textContent = `${shown.length} of ${jobs.length} roles`;
  $('list').innerHTML = shown.map(j => `
    <div class="job">
      ${j.is_new ? '<span class="new">NEW</span>' : ''}<a class="title" href="${esc(j.url)}" target="_blank" rel="noopener">${esc(j.title)}</a>
      <div class="meta">
        <span class="co">${esc(j.company)}</span>
        <span>${esc(j.location)}</span>
        ${j.department ? `<span>${esc(j.department)}</span>` : ''}
        ${j.required_years != null ? `<span>${esc(j.required_years)}+ yrs (from description)</span>` : ''}
        <span class="tier tier${j.tier}">${TIER[j.tier] || ''}</span>
        ${j.careers_url ? `<a class="site" href="${esc(j.careers_url)}" target="_blank" rel="noopener">careers site</a>` : ''}
      </div>
    </div>`).join('');
}
$('q').addEventListener('input', render);
$('co').addEventListener('change', render);
$('loc').addEventListener('change', render);
$('newonly').addEventListener('change', render);
$('tabs').addEventListener('click', e => {
  if (!e.target.dataset || e.target.tagName !== 'BUTTON') return;
  tier = e.target.dataset.t;
  [...$('tabs').children].forEach(b => b.classList.toggle('on', b === e.target));
  render();
});
render();
</script>
</body>
</html>
"""


def save_postings_to_md(postings: list, output_path: Path, results: list = None, timestamp: str = None):
    """GitHub renders this with tappable links - the report to read on a phone."""
    def cell(s, limit=None):
        s = re.sub(r"\s+", " ", str(s or "")).strip()
        if limit and len(s) > limit:
            s = s[: limit - 1] + "…"
        return s.replace("|", "\\|").replace("[", "(").replace("]", ")")

    timestamp = timestamp or datetime.datetime.now().strftime("%Y-%m-%d %H:%M")
    n_new = sum(1 for p in postings if p.get("is_new", True))
    lines = [
        f"# Job monitor — {timestamp}",
        "",
        f"**{len(postings)} open roles** match your filters · **{n_new} new** since the last run (🆕). "
        "Tap a role to open it.",
        "",
    ]
    for tier, heading in ((1, "⭐ Internships & apprenticeships"), (2, "🎓 Freshers / early talent (0-1 yrs)"),
                          (3, "💼 Full-time (1-3 yrs)")):
        group = sorted((p for p in postings if p.get("tier") == tier),
                       key=lambda p: (not p.get("is_new", True), (p.get("company") or "").lower(), p.get("title") or ""))
        if not group:
            continue
        lines += [f"## {heading} ({len(group)})", "", "| | Role | Company | Location |", "|---|---|---|---|"]
        for p in group:
            lines.append(f"| {'🆕' if p.get('is_new', True) else ''} | [{cell(p.get('title'))}](<{p.get('url', '')}>) "
                         f"| {cell(p.get('company'))} | {cell(p.get('location'), 60)} |")
        lines.append("")
    if results:
        lines += ["<details><summary>Source health (this run)</summary>", "",
                  "| Company | Status | Fetched | In cities | Matched | New |", "|---|---|---:|---:|---:|---:|"]
        for r in sorted(results, key=lambda r: (r["status"] != "ok", r["name"].lower())):
            status = r["status"].upper().replace("_", " ") + (f" — {cell(r['error'], 120)}" if r.get("error") else "")
            lines.append(f"| {r['name']} | {status} | {r['raw']} | {r['in_location']} | {r['matched']} | {len(r['new'])} |")
        lines += ["", "</details>", ""]
    output_path.parent.mkdir(parents=True, exist_ok=True)
    output_path.write_text("\n".join(lines), encoding="utf-8")
    print(f"[output] Phone-friendly report saved to: {output_path}")


def save_postings_to_html(postings: list, output_path: Path, results: list = None, timestamp: str = None):
    """Same postings as the .txt report, as a page with one-click links,
    search and company / city / tier filters. Open it in any browser."""
    import html as html_lib

    timestamp = timestamp or datetime.datetime.now().strftime("%Y-%m-%d %H:%M")
    keep = ("title", "company", "location", "department", "url", "careers_url", "tier", "required_years", "is_new")
    rows = sorted(
        ({k: p.get(k, True if k == "is_new" else None) for k in keep} for p in postings),
        key=lambda p: (p.get("tier") or 3, not p.get("is_new"), (p.get("company") or "").lower(), p.get("title") or ""),
    )
    counts = {t: sum(1 for p in rows if p.get("tier") == t) for t in (1, 2, 3)}
    n_new = sum(1 for p in rows if p.get("is_new"))
    summary = (f"{len(rows)} open roles ({n_new} new since last run) &middot; {counts[1]} internships &middot; "
               f"{counts[2]} freshers (0-1 y) &middot; {counts[3]} full-time (1-3 y)")

    health = ""
    if results:
        trs = []
        for r in sorted(results, key=lambda r: (r["status"] != "ok", r["name"].lower())):
            cls = "" if r["status"] == "ok" else ' class="bad"'
            err = f" - {html_lib.escape(r['error'])}" if r.get("error") else ""
            trs.append(f"<tr><td>{html_lib.escape(r['name'])}</td><td class=\"st\"{cls}>{r['status'].upper().replace('_', ' ')}{err}</td>"
                       f"<td>{r['raw']}</td><td>{r['in_location']}</td><td>{r['matched']}</td>"
                       f"<td>{len(r['new'])}</td><td>{r['too_experienced']}</td></tr>")
        health = ("<details><summary>Source health (this run)</summary><table><tr><th>Company</th><th>Status</th>"
                  "<th>Fetched</th><th>In cities</th><th>Matched</th><th>New</th><th>&gt;Exp</th></tr>"
                  + "".join(trs) + "</table></details>")

    data = json.dumps(rows, ensure_ascii=False).replace("</", "<\\/")
    page = (_HTML_TEMPLATE.replace("__TIMESTAMP__", html_lib.escape(timestamp))
            .replace("__SUMMARY__", summary).replace("__HEALTH__", health).replace("__DATA__", data))
    output_path.parent.mkdir(parents=True, exist_ok=True)
    output_path.write_text(page, encoding="utf-8")
    print(f"[output] Clickable report saved to: {output_path}")


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument("--test-fetch", help="Only run one company by name, print results, don't save state")
    parser.add_argument("--dry-run", action="store_true", help="Don't persist state or send notifications")
    parser.add_argument("--entry-only", action="store_true", help="Enforce intern and entry-level filtering")
    parser.add_argument("--tech-only", action="store_true", help="Enforce tech category filtering")
    parser.add_argument("--all", action="store_true", help="Show all job listings (disable experience and tech filtering)")
    parser.add_argument("--workers", type=int, default=8, help="Companies fetched in parallel (default 8)")
    parser.add_argument("--time-budget", type=float, default=25,
                        help="Minutes before slow sources are cut short so the run can finish and save (default 25)")
    parser.add_argument("--output", help="Custom text file path to write formatted postings", default=str(DEFAULT_REPORT_PATH))
    args = parser.parse_args()

    if args.entry_only:
        _CFG["require_entry_level"] = True
    if args.tech_only:
        _CFG["require_tech_role"] = True
    if args.all:
        _CFG.update(require_entry_level=False, require_tech_role=False, exclude_hardware=False,
                    exclude_senior_management=False, max_years_experience_allowed=99)

    set_deadline(args.time_budget * 60)
    config = json.loads(COMPANIES_PATH.read_text(encoding="utf-8"))
    seen = load_seen()
    exp_cache = _load_json(EXPERIENCE_CACHE_PATH, {})
    health = _load_json(HEALTH_PATH, {})

    # New lines in config/add_companies.txt -> detect their careers system and
    # add them to companies.json before fetching (saved only on real runs).
    added, setup_problems = add_companies.process(config, save=not (args.dry_run or args.test_fetch), log=log)
    setup_rows = [{"name": n, "status": "needs_setup", "error": reason, "raw": 0, "in_location": 0, "matched": 0,
                   "new": [], "current": [], "too_experienced": 0, "seconds": 0.0, "cache": {}}
                  for n, reason in setup_problems
                  if not args.test_fetch or n.lower() == args.test_fetch.lower()]

    companies, skipped = [], []
    for company in config["companies"]:
        if args.test_fetch and company["name"].lower() != args.test_fetch.lower():
            continue
        if company.get("enabled") is False or company.get("confidence") not in RUNNABLE_CONFIDENCE:
            skipped.append(company)
            print(f"[skip] {company['name']}: confidence='{company.get('confidence')}', enabled={company.get('enabled', True)}")
            continue
        companies.append(company)

    if args.test_fetch and not companies and not skipped:
        if setup_rows:
            print("\n".join(health_lines(setup_rows)))
        else:
            print(f"No company named '{args.test_fetch}' in {COMPANIES_PATH} or config/add_companies.txt")
        return

    def job(company):
        log(f"Fetching {company['name']}...")
        r = run_company(company, seen, exp_cache)
        note = f" - {r['error']}" if r["error"] else ""
        log(f"  {r['name']}: {r['status']} | fetched {r['raw']}, in-location {r['in_location']}, "
            f"matched {r['matched']}, new {len(r['new'])} ({r['seconds']:.0f}s){note}")
        return r

    # Browser-driven fetchers stay on the main thread; HTTP ones run in a pool.
    browser_cos = [c for c in companies if c["ats_type"] in PLAYWRIGHT_TYPES]
    http_cos = [c for c in companies if c["ats_type"] not in PLAYWRIGHT_TYPES]
    with ThreadPoolExecutor(max_workers=max(1, args.workers)) as ex:
        futures = [ex.submit(job, c) for c in http_cos]
        results = [job(c) for c in browser_cos]
        results.extend(f.result() for f in futures)

    order = {c["name"]: i for i, c in enumerate(config["companies"])}
    results.sort(key=lambda r: order.get(r["name"], 999))
    results.extend(setup_rows)

    all_new = [p for r in results for p in r["new"]]
    for p in all_new:
        seen.add(f"{p['company']}::{p['id']}")

    if args.test_fetch:
        print(json.dumps(all_new, indent=2, ensure_ascii=False))
        print("\n".join(health_lines(results)))
        return

    all_current = [p for r in results for p in r["current"]]
    save_postings_to_txt(all_new, Path(args.output), results)
    save_postings_to_html(all_current, Path(args.output).with_suffix(".html"), results)
    save_postings_to_md(all_current, Path(args.output).with_suffix(".md"), results)
    print("\n".join(health_lines(results)))
    print(f"\n{len(all_new)} new matching posting(s) found.")
    for p in all_new:
        print(f"  - [{p['company']}] {p['title']} ({p['location']}) -> {p['url']}")

    if not args.dry_run:
        save_seen(seen)
        # Keep cache entries for postings still listed, plus everything from
        # sources that didn't fetch this run (so a blip doesn't wipe them).
        failed = {r["name"] for r in results if r["status"] != "ok"}
        new_cache = {k: v for k, v in exp_cache.items() if k.split("::", 1)[0] in failed}
        for r in results:
            new_cache.update(r["cache"])
        _save_json(EXPERIENCE_CACHE_PATH, new_cache)
        alerts = [f"➕ Now monitoring {n} (from add_companies.txt): {ats}, {cnt} postings found."
                  for n, ats, cnt in added]
        alerts += update_health(health, results)
        _save_json(HEALTH_PATH, health)
        if all_new or alerts:
            notify.send(all_new, alerts=alerts)


if __name__ == "__main__":
    main()
