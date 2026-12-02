"""
Set up the companies listed in config/add_companies.txt.

    python scripts/add_companies.py
        -> sets up every new line in the list (main.py also does this at the
           start of every run, so editing the list on GitHub is enough)

    python scripts/add_companies.py "Adobe" https://adobe.wd5.myworkdayjobs.com/external_experienced
    python scripts/add_companies.py "Palantir" https://jobs.lever.co/palantir "Bangalore, Bengaluru"
        -> appends the line to the list and sets it up right away

A company is "new" if no entry in config/companies.json has the same name.
"""

import datetime
import json
import re
import sys
from pathlib import Path
from urllib.parse import urlparse

sys.path.insert(0, str(Path(__file__).parent))

from ats_detect import DetectError, detect

ROOT = Path(__file__).parent.parent
ADD_LIST_PATH = ROOT / "config" / "add_companies.txt"
COMPANIES_PATH = ROOT / "config" / "companies.json"

DEFAULT_CITIES = ["Bangalore", "Bengaluru", "Hyderabad", "Pune", "Chennai", "Mumbai", "Noida", "Greater Noida",
                  "Delhi", "New Delhi", "Gurgaon", "Gurugram"]

BOARD_URLS = {
    "greenhouse": "https://job-boards.greenhouse.io/{}",
    "lever": "https://jobs.lever.co/{}",
    "ashby": "https://jobs.ashbyhq.com/{}",
    "smartrecruiters": "https://jobs.smartrecruiters.com/{}",
}


def _key(name: str) -> str:
    return re.sub(r"[^a-z0-9]", "", (name or "").lower())


_ATS_HOSTS = ("lever.co", "greenhouse.io", "ashbyhq.com", "smartrecruiters.com")


def _name_from_url(url: str) -> str:
    u = urlparse(url)
    if any(u.netloc.endswith(h) for h in _ATS_HOSTS):      # jobs.lever.co/palantir -> Palantir
        slug = next((s for s in u.path.split("/") if s), "")
        return slug.replace("-", " ").replace("_", " ").title() or u.netloc
    if "myworkdayjobs.com" in u.netloc:                    # adobe.wd5.myworkdayjobs.com -> Adobe
        return u.netloc.split(".")[0].title()
    labels = u.netloc.split(".")
    skip = ("www", "careers", "career", "jobs", "job", "apply", "join", "work", "hiring")
    return next((l for l in labels if l not in skip), labels[0]).title()


def parse_list(path: Path = None) -> list:
    """Lines of 'Name | link | cities' (link and cities optional; a bare link works too)."""
    path = path or ADD_LIST_PATH
    if not path.exists():
        return []
    entries = []
    for raw in path.read_text(encoding="utf-8").splitlines():
        line = raw.strip()
        if not line or line.startswith("#"):
            continue
        parts = [p.strip() for p in line.split("|")]
        if parts[0].lower().startswith("http"):
            url = parts[0]
            name = _name_from_url(url)
            cities = parts[1] if len(parts) > 1 else ""
        else:
            name = parts[0]
            url = parts[1] if len(parts) > 1 and parts[1] else None
            cities = parts[2] if len(parts) > 2 else ""
        city_list = [c.strip() for c in re.split(r"[,;]", cities) if c.strip()]
        entries.append({"name": name, "url": url, "cities": city_list})
    return entries


def _format_config(config: dict) -> str:
    text = json.dumps(config, indent=2, ensure_ascii=False)
    # keep short lists (cities) and small objects (ats_options) on one line,
    # like the hand-written entries, so auto-adds give small, readable diffs
    text = re.sub(r"\[\s*\n\s*([^\[\]{}]*?)\s*\n\s*\]",
                  lambda m: "[" + re.sub(r"\s*\n\s*", " ", m.group(1)) + "]", text)

    def one_line(m):
        flat = "{" + re.sub(r"\s*\n\s*", " ", m.group(1)).strip() + "}"
        return flat if len(flat) <= 110 else m.group(0)
    text = re.sub(r"\{\s*\n([^{}]*?)\n\s*\}", one_line, text)
    return text + "\n"


def process(config: dict, save: bool = True, log=print):
    """Set up new list entries. Mutates `config`. Returns (added, problems):
    added = [(name, ats_type, postings_found)], problems = [(name, reason)]."""
    existing = {_key(c["name"]) for c in config.get("companies", [])}
    added, problems = [], []
    for e in parse_list():
        if _key(e["name"]) in existing:
            continue
        log(f"Setting up {e['name']} from add_companies.txt ...")
        try:
            found = detect(e["name"], e["url"], log=lambda m: log(m))
        except DetectError as err:
            log(f"  -> could not set up {e['name']}: {err}")
            problems.append((e["name"], str(err)))
            continue
        entry = {
            "name": e["name"],
            "careers_url": e["url"] or BOARD_URLS.get(found["ats_type"], "{}").format(found["ats_identifier"]),
            "ats_type": found["ats_type"],
            "ats_identifier": found["ats_identifier"],
        }
        if found["ats_options"]:
            entry["ats_options"] = found["ats_options"]
        entry.update({
            "confidence": "confirmed",
            "india_locations": e["cities"] or DEFAULT_CITIES,
            "note": f"Added from add_companies.txt on {datetime.date.today().isoformat()} "
                    f"(auto-detected {found['ats_type']}, {found['raw_count']} postings at setup).",
        })
        config["companies"].append(entry)
        existing.add(_key(e["name"]))
        added.append((e["name"], found["ats_type"], found["raw_count"]))
        log(f"  -> added {e['name']} ({found['ats_type']}, {found['raw_count']} postings)")
    if added and save:
        COMPANIES_PATH.write_text(_format_config(config), encoding="utf-8")
    return added, problems


def main():
    if hasattr(sys.stdout, "reconfigure"):
        sys.stdout.reconfigure(encoding="utf-8", errors="replace")
    args = sys.argv[1:]
    if args:
        line = " | ".join(args)
        with ADD_LIST_PATH.open("a", encoding="utf-8") as f:
            f.write(("" if ADD_LIST_PATH.read_text(encoding="utf-8").endswith("\n") else "\n") + line + "\n")
        print(f"Appended to {ADD_LIST_PATH.name}: {line}")
    config = json.loads(COMPANIES_PATH.read_text(encoding="utf-8"))
    added, problems = process(config)
    if not added and not problems:
        print("Nothing new to set up - every company in the list is already in companies.json.")
    for name, ats, n in added:
        print(f"ADDED   {name}: {ats}, {n} postings. Try: python scripts/main.py --test-fetch \"{name}\"")
    for name, reason in problems:
        print(f"PROBLEM {name}: {reason}")


if __name__ == "__main__":
    main()
