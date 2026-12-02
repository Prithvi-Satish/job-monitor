# Job Monitor — India internships / 0-3 yr tech roles

Twice-daily monitor for internship, fresher and early-career (≤3 years) tech
roles in India, read from each company's own careers backend (not job
aggregators), with a notification for anything new.

**Quick links:** [➕ Add a company](#-add-a-company) ·
[Coverage](#coverage) · [Run it](#run-it) ·
[Use from your phone](#automate--use-from-your-phone-github-actions) ·
[How filtering works](#how-filtering-works)

## ➕ Add a company

You don't need to touch any code. Add **one line** to
[`config/add_companies.txt`](config/add_companies.txt) and the next run sets
the company up by itself.

### Steps

**On your phone**

1. Open this repo on **github.com** in your phone's browser (the GitHub app
   can view files but may not let you edit them).
2. Go to `config` → `add_companies.txt` → tap the ✏️ **Edit** (pencil) icon.
3. Add your line at the bottom (syntax below) → **Commit changes**.
4. Wait for the next scheduled run, or start one now: **Actions → Daily job
   check → Run workflow**.

**On your PC**

```bash
# either edit config/add_companies.txt and run:
python scripts/add_companies.py
# or add + set up in one go:
python scripts/add_companies.py "Adobe" https://adobe.wd5.myworkdayjobs.com/external_experienced
python scripts/add_companies.py "Palantir" https://jobs.lever.co/palantir "Bangalore, Bengaluru"

# then check what it finds:
python scripts/main.py --test-fetch "Adobe"
```

Then commit and push `config/add_companies.txt` and `config/companies.json`
so the GitHub runs include the company too.

### Syntax

One company per line, with the parts separated by a `|` (vertical bar):

```
Company name | careers page link | cities
```

| Part | Required? | What to put |
|---|---|---|
| **Company name** | yes* | How you want it shown in reports, e.g. `Adobe`. Must differ from companies already monitored (case, spaces and punctuation are ignored when comparing). |
| **Careers page link** | recommended | Full link starting with `https://`. Best is the page that **lists the jobs** (see *Which link to use*). |
| **Cities** | no | Comma-separated, e.g. `Bangalore, Bengaluru, Pune`. Leave out for the default: Bangalore/Bengaluru, Hyderabad, Pune, Chennai, Mumbai, Noida, Greater Noida, Delhi/New Delhi, Gurgaon/Gurugram. Write `India` for anywhere in India. Include both spellings where they differ (`Bangalore, Bengaluru`). |

\* A line can also be just a link (the name is taken from it) or just a name
(see below).

Other rules: spaces around `|` don't matter; lines starting with `#` are
comments; blank lines are ignored; leaving a line in the file after the
company has been added is fine (it's skipped).

### Examples

```
# Careers home page - works when the site embeds its job system
Honeywell | https://careers.honeywell.com

# Workday (link contains myworkdayjobs.com)
Adobe | https://adobe.wd5.myworkdayjobs.com/external_experienced

# Oracle Recruiting Cloud (link contains /sites/<name>, often on oraclecloud.com)
Oracle | https://careers.oracle.com/en/sites/jobsearch/jobs

# Greenhouse / Lever / Ashby / SmartRecruiters job boards
FourKites | https://job-boards.greenhouse.io/fourkites
Palantir  | https://jobs.lever.co/palantir | Bangalore, Bengaluru
OpenAI    | https://jobs.ashbyhq.com/openai | India
NielsenIQ | https://jobs.smartrecruiters.com/NielsenIQ

# Just a link - name is taken from it ("Palantir")
https://jobs.lever.co/palantir

# Just a name - tries Greenhouse, Lever, Ashby and SmartRecruiters boards
# with that name (good for startups; add a link if it doesn't work)
OpenAI
```

### What happens next

On the next run (or `python scripts/add_companies.py`) the monitor:

1. opens the link and works out which careers system it uses: **Workday,
   Oracle Recruiting Cloud, Greenhouse, Lever, SmartRecruiters, Ashby,
   Eightfold or SuccessFactors** (it also renders the page in a browser if
   the plain page doesn't say);
2. test-fetches the jobs;
3. adds the company to `config/companies.json` and starts monitoring it.

You get a notification either way: **"➕ Now monitoring Adobe (from add_companies.txt): workday, 58
postings found"** or **"⚠️ Couldn't add Adobe: <reason>"**. A company that
couldn't be added shows as **NEEDS SETUP** with the reason in the *Source
health* table at the bottom of the report, until you fix or remove its line.

### Which link to use

Open the company's careers site, click **Search jobs / View all jobs**, and
copy the address of the page that lists the jobs. Links that work directly:

| If the link contains… | System |
|---|---|
| `myworkdayjobs.com` | Workday |
| `oraclecloud.com/hcmUI/CandidateExperience` or `/sites/…` | Oracle Recruiting Cloud |
| `greenhouse.io` | Greenhouse |
| `jobs.lever.co` | Lever |
| `jobs.ashbyhq.com` | Ashby |
| `smartrecruiters.com` | SmartRecruiters |
| a careers site "powered by Eightfold" | Eightfold |
| `/search/?…` results table (SAP SuccessFactors sites) | SuccessFactors |

### Troubleshooting

| You see | Fix |
|---|---|
| NEEDS SETUP: *couldn't recognise this careers site's system* | Use the link of the job-**search** results page instead of the careers home page. If it still fails, the site uses a system without auto-detection; add it by hand (below) or ask for a custom fetcher. |
| NEEDS SETUP: *no … board under that name* | You gave only a name; add the careers link. |
| Added, but 0 jobs in the report | The company may have no matching roles in your cities right now. Check the *Source health* table: *InLoc* 0 means none in your cities (add cities or `India`); *Match* 0 means none passed the role filters. |
| Wrong cities | Edit the company's `india_locations` in `config/companies.json`. |
| Name already monitored | The line is skipped. Pick a different name, or edit the existing entry in `config/companies.json`. |

### Pause or remove a company

In `config/companies.json`, set `"enabled": false` on its entry to pause it,
or delete the entry to remove it (also delete its line from
`add_companies.txt`, or it will be added again on the next run).

## Coverage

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

`.github/workflows/daily.yml` runs at about 08:10 and 18:10 IST and commits
the state files and reports back to the repo. GitHub sometimes starts
scheduled runs late (by hours when it's busy); a manual run starts right
away.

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

## Adding a company by hand (advanced)

Use this only for sites the auto-detection in
[➕ Add a company](#-add-a-company) can't handle. Add an entry to the
`"companies"` list in `config/companies.json` (mind the commas between
entries). Most need only `ats_type` + `ats_identifier`:

```json
{
  "name": "Example",
  "careers_url": "https://example.wd5.myworkdayjobs.com/External",
  "ats_type": "workday",
  "ats_identifier": "example.wd5.myworkdayjobs.com/External",
  "confidence": "confirmed",
  "india_locations": ["Bangalore", "Bengaluru", "Hyderabad"]
}
```

| Field | Meaning |
|---|---|
| `name` | Shown in reports; must be unique |
| `careers_url` | Link shown next to each job in the report |
| `ats_type` | Which fetcher to use (list below) |
| `ats_identifier` | Fetcher-specific ID: Workday `host/site`, Oracle `pod-host/siteNumber`, Greenhouse/Lever/Ashby board name, SmartRecruiters company ID |
| `ats_options` | Optional extra settings, e.g. `{"country": "in"}` for SmartRecruiters, `{"country": "India", "job_url": "https://…/job/{id}"}` for Oracle |
| `confidence` | `"confirmed"` to run it |
| `india_locations` | Cities to keep (word match; `"India"` = anywhere in India) |
| `enabled` | Optional; `false` pauses the company |
| `exclude_title_regex` | Optional; skip titles matching this pattern (e.g. `"^IN-"`) |

Supported `ats_type`s: `workday`, `oracle_orc`, `greenhouse`, `lever`, `ashby`,
`smartrecruiters`, `successfactors`, `eightfold`, `linkedin_guest`,
`squarespace_careers`, plus company-specific ones (`sap`, `ibm`,
`amazon_custom`, `lg_custom`, `honda_india`, `apple_playwright`). Optional
`ats_options` are passed through to the fetcher (see its docstring in
`scripts/fetchers.py`). `scripts/discover_ats.py` helps identify an unknown
careers site's backend. Then run `python scripts/main.py --test-fetch "<Name>"`.
