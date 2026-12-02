# Job Monitor — India internships / 0-3 yr tech roles at 27 companies

Twice-daily monitor for internship, fresher and early-career (≤3 years) tech
roles in India, read from each company's own careers backend (not job
aggregators), with a notification for anything new.

## Coverage (verified 2026-11-28)

| Company | Source | How |
|---|---|---|
| Microsoft, Qualcomm, Ericsson | Eightfold (`/api/pcsx/search`) | `location=India` filter, all pages, 429 back-off |
| Nvidia, Cisco, Marvell, GlobalFoundries, Samsung, Visa, Walmart, Carl Zeiss | Workday (`/wday/cxs/.../jobs`) | Board's Country (or India-location) facet, not a text search |
| Oracle, Texas Instruments, Honeywell | Oracle Recruiting Cloud REST API | India location facet; no browser needed |
| SAP | New jobs.sap.com (SmartRecruiters-backed) **and** legacy careers.sap.com | SAP is mid-migration; both are read |
| EY, ANZ | SuccessFactors search pages | Newest-first; EY capped at its newest 250 (3,000+ India jobs, ~25 s/page) |
| IBM | IBM's public search API | Limited to IBM's own **Entry Level + Internship** levels (`ats_options.levels`); the other ~3,600 India roles are all "Professional" |
| Apple (retail) | – | Apple Store roles ("IN-Technical Specialist") are skipped via `exclude_title_regex` |
| Amazon | amazon.jobs `search.json` | All ~2,000 India jobs; basic qualifications used for the years check |
| Western Digital, NielsenIQ | SmartRecruiters API | `country=in` |
| FourKites | Greenhouse API | |
| LG | LG Global Careers API | |
| LinkedIn | LinkedIn guest job search (company ID 1337) | |
| Apple | jobs.apple.com via headless Playwright | No public API; paged |
| PIMIC ("Pimic AI") | pimic.ai/careers (Squarespace) | Edge-AI chip startup; some roles are "India or USA (remote)" |
| Honda | Honda Cars India JSON feed + HMSI TurboHire page | Both had **0 openings** on 2026-11-28; HMSI is watched for openings appearing |
| MathWorks | ⚠️ MathWorks' posts **on LinkedIn** | mathworks.com returns 403 to all automated clients (Akamai), so the official site can't be monitored. Check it manually for the EDG fresher programme. |

Samsung: limited to Delhi / Noida / Bengaluru (SRI-D, SRI-N, SRI-B, SSIR).

## Run it

```bash
pip install -r requirements.txt
python -m playwright install chromium      # for Apple + Honda (HMSI)

python scripts/main.py --test-fetch Cisco   # one company, no state saved
python scripts/main.py --dry-run            # everything, no state saved / no notification
python scripts/main.py                      # real run
```

Companies are fetched in parallel (`--workers 8`); a full run takes ~3-5 minutes.

Every run writes three reports:

| Report | Contents | Best for |
|---|---|---|
| `data/latest_job_postings.md` | **All open matching roles**, new ones marked 🆕, grouped Internships → Freshers → 1-3 yrs | Reading on GitHub / your phone (links are tappable) |
| `data/latest_job_postings.html` | Same list with search, company / city / tier filters and a "New only" toggle | Opening in a browser on your PC |
| `data/latest_job_postings.txt` | Only postings **new since the last run** | A plain log (Ctrl+Click links in VS Code) |

Each report ends with a **source health table** (per company: fetched / in
your cities / matched / new / errors). A source that errors 3 runs in a row
triggers a notification, so a site redesign no longer fails silently.
Workday's weekly maintenance window is reported as `MAINTENANCE`, not as a
failure, and a fetch that was cut short (e.g. rate-limited mid-way) shows as
`PARTIAL` rather than OK. Workday requests are spaced out across all
companies and back off briefly on HTTP 429; if Workday keeps refusing
(it rate-limits GitHub's shared servers far more than a home connection),
Workday is skipped for that run instead of stalling it. Each run also has a
time budget (`--time-budget`, 25 min on GitHub) so it always finishes and
saves, well inside GitHub's 45-minute job limit.

## Automate + use from your phone (GitHub Actions)

`.github/workflows/daily.yml` runs at 08:00 and 18:00 IST and commits the
state files and reports back to the repo.

- **Run it now from your phone:** GitHub app → this repo → Actions →
  *Daily job check* → *Run workflow*. (Website: Actions tab → same button.)
- **Read results on your phone:** open `data/latest_job_postings.md` in the
  repo, or the run's summary page, which shows the same report.
- **Notifications (optional):** add a Discord or Slack incoming-webhook URL as
  the repo secret `WEBHOOK_URL` (Settings → Secrets and variables → Actions).
  New roles arrive as a message with a link to the full list.

| File | Purpose |
|---|---|
| `data/seen_postings.json` | Postings already seen (`Company::id`), used to mark 🆕 and notify once |
| `data/fetch_health.json` | Per-source consecutive failures, last error, last OK |
| `data/experience_cache.json` | Years-of-experience read from full descriptions, so detail pages aren't re-fetched every run |

## How filtering works

Edit `config/filters.json`; no code changes needed.

- **Location:** `india_locations` per company in `config/companies.json`
  (word match; `"India"` matches any India location).
- **Role** (checked on the title, in this order):
  1. **No management roles**, interns included: manager / Mgr / PM / director /
     head of / VP / product owner / scrum master / "… management". Technical
     uses such as *Identity & Access Management* or *Data Management* are fine.
  2. No senior / staff / principal / lead / architect titles (internships,
     post-docs and fellowships exempt).
  3. No hardware / semiconductor roles.
  4. No non-tech functions (HR, finance, sales, legal, logistics, market
     research, retail…) unless the title is clearly technical
     (*Data Analyst – Finance*, *SAP FICO Consultant*).
  5. **Must have a tech aspect in the title.** Analyst / consultant /
     specialist / intern roles are welcome when the title names data, AI/ML,
     software, SAP, Salesforce, cloud, cyber, IT, automation… (*Associate
     Consultant – Tech Consulting – AI & Data* ✔, *Business Analyst, Return
     Policy* ✘).
  The word lists are in `config/filters.json`. A company can also skip titles
  with `exclude_title_regex` (Apple's "IN-…" retail-store roles).
- **Experience:** years in the title/snippet are parsed first. For new
  matches, the **full job description** is then read where the ATS allows
  (Workday, Oracle; Amazon's qualifications and PIMIC's page come inline) and
  the role is dropped if it asks for more than `max_years_experience_allowed`
  (default 3). Only "N years" next to experience wording counts, so "a
  25-year history" or "a 4-year degree" are ignored.
- **Structured levels:** used when the ATS provides one (IBM, SmartRecruiters,
  SAP). SmartRecruiters' generic "Mid-Senior Level" is treated as neutral,
  since many companies put it on every role.

## Adding a company (the easy way)

Add a line to **`config/add_companies.txt`**, on your PC or on GitHub from
your phone (open the file → ✏️ edit → commit):

```
Company name | careers page link | cities (optional)

Honeywell | https://careers.honeywell.com
Razorpay  | https://jobs.lever.co/razorpay | Bangalore, Bengaluru
Postman                     <- name only: tries Greenhouse / Lever / Ashby / SmartRecruiters
```

The next run works out which careers system the link uses (Workday, Oracle
Recruiting Cloud, Greenhouse, Lever, SmartRecruiters, Ashby, Eightfold,
SuccessFactors), test-fetches it, adds it to `config/companies.json` and
starts monitoring it. You get a notification ("➕ Now monitoring …" or
"⚠️ Couldn't add …"), and anything it couldn't set up shows as
**NEEDS SETUP** with the reason in the report's source-health table. If a
link fails, try the company's job-*search* page instead of its careers home
page.

To set one up immediately on your PC: `python scripts/add_companies.py`
(or `python scripts/add_companies.py "Adobe" https://adobe.wd5.myworkdayjobs.com/external_experienced`),
then `python scripts/main.py --test-fetch "Adobe"`.

## Adding a company by hand

For sites the auto-detection can't handle, add an entry to
`config/companies.json`. Most need only `ats_type` + `ats_identifier`:

```json
{"name": "Example", "careers_url": "https://…", "ats_type": "workday",
 "ats_identifier": "example.wd5.myworkdayjobs.com/External",
 "confidence": "confirmed", "india_locations": ["Bangalore", "Bengaluru"]}
```

Supported `ats_type`s: `workday`, `oracle_orc`, `greenhouse`, `lever`, `ashby`,
`smartrecruiters`, `successfactors`, `eightfold`, `linkedin_guest`,
`squarespace_careers`, plus company-specific ones (`sap`, `ibm`,
`amazon_custom`, `lg_custom`, `honda_india`, `apple_playwright`). Optional
`ats_options` are passed through to the fetcher (see its docstring in
`scripts/fetchers.py`). `scripts/discover_ats.py` helps identify an unknown
careers site's backend. Then run `--test-fetch <Name>`.

Set `"enabled": false` on an entry to pause it.
