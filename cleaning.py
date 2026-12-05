"""Deliberate CSV cleaning.

Pure functions (no DB, no network). Every rule is small and testable. Each clean_*
function returns (value, warning). A warning is shown to the person doing the import;
a value of None means "could not be cleaned, leave blank".
"""
import csv
import difflib
import io
import re

from db import STAGES

MAX_BYTES = 2_000_000
MAX_ROWS = 5000

HEADER_ALIASES = {
    "name": {"name", "candidate name", "full name", "candidate", "applicant"},
    "email": {"email", "e-mail", "email id", "email address", "mail"},
    "phone": {"phone", "mobile", "contact", "contact no", "phone number", "mobile no", "mobile number"},
    "position": {"position", "job", "role", "applied for", "job title", "applied position"},
    "stage": {"stage", "status", "hiring stage", "current stage"},
    "notice": {"notice period", "notice", "np", "notice days", "availability"},
    "experience": {"experience", "exp", "years of experience", "yoe", "total experience", "exp yrs"},
    "company": {"current company", "company", "employer", "current employer", "organization"},
    "source": {"source", "channel", "sourced from"},
    "notes": {"notes", "remarks", "comments", "note"},
}
FIELDS = ["name", "email", "phone", "job_id", "stage", "notice_period_days",
          "experience_years", "current_company", "source", "notes"]

BLANKS = {"", "na", "n/a", "-", "--", "nil", "none", "tbd", "?", "not specified", "unknown"}


def _squash(s):
    return re.sub(r"\s+", " ", (s or "").strip())


def clean_name(raw):
    s = _squash(raw)
    if not s:
        return None, "name is missing"
    if s.islower() or s.isupper():       # leave mixed case like "McDonald" alone
        s = s.title()
    return s[:200], None


DOMAIN_TYPOS = {"gmial.com": "gmail.com", "gmai.com": "gmail.com", "gamil.com": "gmail.com",
                "gmail.con": "gmail.com", "gmail.co": "gmail.com", "yahoo.con": "yahoo.com",
                "hotmial.com": "hotmail.com", "outlok.com": "outlook.com"}
EMAIL_RE = re.compile(r"^[a-z0-9._%+\-]+@[a-z0-9\-]+(\.[a-z0-9\-]+)*\.[a-z]{2,}$")


def clean_email(raw):
    s = (raw or "").strip().lower().replace("mailto:", "").strip("<>;, ")
    if not s:
        return None, "email is missing"
    local, _, domain = s.rpartition("@")
    warn = None
    if domain in DOMAIN_TYPOS:
        s = f"{local}@{DOMAIN_TYPOS[domain]}"
        warn = f"fixed domain typo '{domain}' to '{DOMAIN_TYPOS[domain]}'"
    if not EMAIL_RE.match(s):
        return None, f"'{(raw or '').strip()}' is not a valid email"
    return s, warn


def clean_phone(raw):
    s = _squash(raw)
    if not s:
        return None, None
    parts = [p for p in re.split(r"[/;,]|\bor\b", s) if re.search(r"\d", p)]
    d = re.sub(r"\D", "", parts[0]) if parts else ""
    if d.startswith("00"):
        d = d[2:]
    if len(d) == 11 and d.startswith("0"):
        d = d[1:]
    if len(d) == 12 and d.startswith("91"):
        d = d[2:]
    if len(d) == 10 and d[0] in "6789":
        return "+91" + d, ("several numbers given; kept the first" if len(parts) > 1 else None)
    return None, f"'{s}' is not a valid Indian mobile number; left blank"


def clean_notice(raw):
    """Notice period -> whole days."""
    s = (raw or "").strip().lower()
    if s in BLANKS:
        return None, ("notice period is missing" if s == "" else None)
    nums = [float(x) for x in re.findall(r"\d+(?:\.\d+)?", s)]
    if not nums:
        if re.search(r"\b(immediate|immediately|asap|now)\b", s):
            return 0, None
        if "serving" in s:
            return None, "'serving notice' gives no duration; left blank"
        return None, f"could not read notice period '{(raw or '').strip()}'"
    n = max(nums)
    if "month" in s or re.search(r"\d\s*(mo|mos|m)\b", s):
        n *= 30
    elif "week" in s or re.search(r"\d\s*(w|wk|wks)\b", s):
        n *= 7
    days = int(round(n))
    if days > 365:
        return None, f"notice '{(raw or '').strip()}' looks implausible (over 365 days); left blank"
    return days, ("a range was given; used the upper bound" if len(nums) > 1 else None)


def clean_experience(raw):
    s = (raw or "").strip().lower()
    if s in BLANKS:
        return None, None
    if re.search(r"fresh|trainee|no exp", s):
        return 0.0, None
    m = re.search(r"\d+(?:\.\d+)?", s)
    if not m:
        return None, f"could not read experience '{(raw or '').strip()}'"
    n = float(m.group())
    if "month" in s:
        n = round(n / 12, 1)
    if n > 50:
        return None, f"experience '{(raw or '').strip()}' looks implausible; left blank"
    return n, None


# checked in this order: "offer declined" must be Rejected, not Offer
STAGE_KEYWORDS = [
    ("Rejected", ("reject", "declin", "not selected", "no show", "drop")),
    ("Hired", ("hired", "joined", "onboard")),
    ("Offer", ("offer",)),
    ("Interview", ("interview", "r1", "r2", "r3", "l1", "l2", "round", "tech")),
    ("Screening", ("screen", "phone", "call", "shortlist")),
    ("Applied", ("appl", "new", "fresh", "received", "open")),
]


def clean_stage(raw):
    s = (raw or "").strip().lower()
    if not s:
        return "Applied", "stage is missing; set to Applied"
    for stage, words in STAGE_KEYWORDS:
        if any(w in s for w in words):
            return stage, None
    return "Applied", f"unrecognised stage '{(raw or '').strip()}'; set to Applied"


_ABBR = {"dev": "engineer", "developer": "engineer", "sde": "engineer", "exec": "executive"}


def _norm_title(s):
    words = re.sub(r"[^a-z0-9 ]", " ", (s or "").lower()).split()
    return " ".join(_ABBR.get(w, w) for w in words)


def clean_position(raw, jobs):
    """jobs: list of (id, title). Returns (job_id, warning)."""
    s = _norm_title(raw)
    if not s:
        return None, "no position given"
    titles = {_norm_title(t): jid for jid, t in jobs}
    if s in titles:
        return titles[s], None
    close = difflib.get_close_matches(s, list(titles), n=1, cutoff=0.8)
    if close:
        return titles[close[0]], None
    return None, f"no job matches '{(raw or '').strip()}'; imported without a job"


def clean_text(raw, limit):
    s = _squash(raw)
    return (s[:limit] if s else None)


def clean_row(raw, jobs):
    """raw: canonical-name -> string. Returns (clean, warnings, fatals)."""
    warnings, fatals = [], []

    def take(fn, key, *extra):
        value, warn = fn(raw.get(key, ""), *extra)
        if warn:
            warnings.append(f"{key}: {warn}")
        return value

    name, w = clean_name(raw.get("name"))
    if w:
        fatals.append(f"name: {w}")
    email, w = clean_email(raw.get("email"))
    if w and not email:
        fatals.append(f"email: {w}")
    elif w:
        warnings.append(f"email: {w}")
    clean = {
        "name": name, "email": email,
        "phone": take(clean_phone, "phone"),
        "job_id": take(clean_position, "position", jobs),
        "stage": take(clean_stage, "stage"),
        "notice_period_days": take(clean_notice, "notice"),
        "experience_years": take(clean_experience, "experience"),
        "current_company": clean_text(raw.get("company"), 200),
        "source": clean_text(raw.get("source"), 200),
        "notes": (clean_text(raw.get("notes"), 4000) or ""),
    }
    return clean, warnings, fatals


def _header_key(h):
    return _squash(re.sub(r"[^a-z0-9 ]", " ", h.lower().replace("_", " ")))


def map_headers(headers):
    """Return {column index: canonical name}. First column wins if two map to the same field."""
    mapping, used = {}, set()
    for i, h in enumerate(headers):
        key = _header_key(h)
        for canon, aliases in HEADER_ALIASES.items():
            if key in {_header_key(a) for a in aliases} and canon not in used:
                mapping[i] = canon
                used.add(canon)
                break
    return mapping


def preview(text, existing_emails, jobs):
    """Clean a CSV without touching the database.

    existing_emails: {email: candidate_id} already in the tracker. jobs: [(id, title)].
    Row status: ok | warn | rejected | duplicate (repeat inside the file, merged) | exists.
    """
    if len(text.encode("utf-8", "ignore")) > MAX_BYTES:
        raise ValueError("file is too large (limit 2 MB)")
    text = text.lstrip("\ufeff")
    try:
        dialect = csv.Sniffer().sniff(text[:2048], delimiters=",;\t|")
    except csv.Error:
        dialect = csv.excel
    rows = list(csv.reader(io.StringIO(text), dialect))
    if not rows:
        raise ValueError("file is empty")
    if len(rows) > MAX_ROWS + 1:
        raise ValueError(f"too many rows (limit {MAX_ROWS})")
    headers = rows[0]
    mapping = map_headers(headers)
    if "name" not in mapping.values() or "email" not in mapping.values():
        raise ValueError("could not find Name and Email columns. Columns found: " + ", ".join(headers))
    ignored = [h for i, h in enumerate(headers) if i not in mapping and h.strip()]

    out, first_by_email = [], {}
    for line, r in enumerate(rows[1:], start=2):
        if not any(c.strip() for c in r):
            continue
        raw = {canon: (r[i] if i < len(r) else "") for i, canon in mapping.items()}
        clean, warnings, fatals = clean_row(raw, jobs)
        entry = {"line": line, "raw": raw, "clean": clean, "warnings": warnings,
                 "status": "ok", "note": None}
        email = clean["email"]
        if fatals:
            entry["status"], entry["warnings"] = "rejected", fatals + warnings
        elif email in existing_emails:
            entry["status"] = "exists"
            entry["note"] = f"already in the tracker as #{existing_emails[email]}; will be skipped"
        elif email in first_by_email:
            first = first_by_email[email]
            filled = [k for k in FIELDS
                      if first["clean"][k] in (None, "") and clean[k] not in (None, "")]
            for k in filled:
                first["clean"][k] = clean[k]
            entry["status"], entry["warnings"] = "duplicate", []
            entry["note"] = f"repeat of line {first['line']}; merged into it" + (
                f" (filled: {', '.join(filled)})" if filled else "")
            if filled:
                first["note"] = f"filled {', '.join(filled)} from line {line}"
        else:
            entry["status"] = "warn" if warnings else "ok"
            first_by_email[email] = entry
        out.append(entry)

    summary = {}
    for e in out:
        summary[e["status"]] = summary.get(e["status"], 0) + 1
    return {"rows": out, "summary": summary, "ignored_columns": ignored,
            "mapped_columns": {headers[i]: c for i, c in mapping.items()}}
