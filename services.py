"""All business rules live here: permissions, validation, stage moves, approvals.

The REST API and the chatbot both call these functions, so there is exactly one place
that decides "may this user do this?".
"""
import datetime as dt
import json
import re
import sqlite3

import cleaning
import db
from db import STAGES, audit, now


class AppError(Exception):
    status = 400

    def __init__(self, message):
        super().__init__(message)
        self.message = message


class Unauthorized(AppError):
    status = 401


class Forbidden(AppError):
    status = 403


class NotFound(AppError):
    status = 404


class Invalid(AppError):
    status = 422


class Conflict(AppError):
    status = 409


PERMS = {
    "recruiter": {"candidate.create", "candidate.delete", "candidate.edit_contact", "candidate.stage",
                  "candidate.notes", "candidate.notice", "job.write", "import", "policy.upload"},
    "hiring_manager": {"candidate.stage", "candidate.notes"},
    "viewer": set(),
}
FIELD_PERM = {"stage": "candidate.stage", "notes": "candidate.notes",
              "notice_period_days": "candidate.notice"}       # every other field: candidate.edit_contact
EDITABLE = {"name", "email", "phone", "job_id", "stage", "notice_period_days",
            "experience_years", "current_company", "source", "notes"}
CHAT_FIELDS = ("stage", "notice_period_days", "notes")       # all the assistant may ever propose
ACTION_TTL_MINUTES = 15


# ---------- users & permissions ----------
def get_user(conn, username):
    row = conn.execute("SELECT * FROM users WHERE username=?", (username or "",)).fetchone()
    if not row:
        raise Unauthorized("unknown user; send an X-User header")
    return dict(row)


def can(user, perm):
    return perm in PERMS.get(user["role"], set())


def require(user, perm, what="do that"):
    if not can(user, perm):
        raise Forbidden(f"your role ({user['role']}) is not allowed to {what}")


def field_perm(field):
    return FIELD_PERM.get(field, "candidate.edit_contact")


# ---------- stage rules ----------
def check_transition(old, new):
    """Forward moves (skipping allowed), reject from any live stage, reopen Rejected -> Applied."""
    if new not in STAGES:
        raise Invalid(f"unknown stage '{new}'")
    if old == new:
        return
    if old == "Hired":
        raise Invalid("Hired is final")
    if old == "Rejected":
        if new != "Applied":
            raise Invalid("a Rejected candidate can only be reopened to Applied")
        return
    if new != "Rejected" and STAGES.index(new) < STAGES.index(old):
        raise Invalid(f"cannot move backwards from {old} to {new}")


def next_stages(stage):
    ok = []
    for s in STAGES:
        try:
            if s != stage:
                check_transition(stage, s)
                ok.append(s)
        except Invalid:
            pass
    return ok


# ---------- validation ----------
def validate_field(conn, field, value):
    if field == "name":
        v, w = cleaning.clean_name(str(value or ""))
        if w:
            raise Invalid("name cannot be empty")
        return v
    if field == "email":
        v, w = cleaning.clean_email(str(value or ""))
        if not v:
            raise Invalid(w or "invalid email")
        return v
    if field == "phone":
        if value in (None, ""):
            return None
        v, w = cleaning.clean_phone(str(value))
        if not v:
            raise Invalid(w)
        return v
    if field == "job_id":
        if value in (None, ""):
            return None
        if not conn.execute("SELECT 1 FROM jobs WHERE id=?", (value,)).fetchone():
            raise Invalid("no such job")
        return int(value)
    if field == "stage":
        if value not in STAGES:
            raise Invalid(f"stage must be one of {', '.join(STAGES)}")
        return value
    if field == "notice_period_days":
        if value in (None, ""):
            return None
        try:
            n = int(value)
        except (TypeError, ValueError):
            raise Invalid("notice period must be a whole number of days")
        if not 0 <= n <= 365:
            raise Invalid("notice period must be between 0 and 365 days")
        return n
    if field == "experience_years":
        if value in (None, ""):
            return None
        try:
            n = float(value)
        except (TypeError, ValueError):
            raise Invalid("experience must be a number")
        if not 0 <= n <= 50:
            raise Invalid("experience must be between 0 and 50 years")
        return n
    if field in ("current_company", "source"):
        s = str(value or "").strip()
        return s[:200] or None
    if field == "notes":
        s = str(value or "")
        if len(s) > 4000:
            raise Invalid("notes are limited to 4000 characters")
        return s
    raise Invalid(f"'{field}' cannot be edited")


# ---------- jobs ----------
def list_jobs(conn):
    rows = conn.execute(
        "SELECT j.*, (SELECT COUNT(*) FROM candidates c WHERE c.job_id=j.id) AS candidate_count "
        "FROM jobs j ORDER BY j.id").fetchall()
    return [dict(r) for r in rows]


def _job_fields(data, partial=False):
    out = {}
    for k in ("title", "department", "location", "status"):
        if k in data:
            v = str(data[k] or "").strip()[:200]
            if k == "title" and not v:
                raise Invalid("job title is required")
            if k == "status" and v not in ("open", "closed"):
                raise Invalid("status must be open or closed")
            out[k] = v or None
    if not partial and "title" not in out:
        raise Invalid("job title is required")
    return out


def create_job(conn, user, data):
    require(user, "job.write", "create jobs")
    f = _job_fields(data)
    cur = conn.execute("INSERT INTO jobs(title, department, location, status, created_at) VALUES (?,?,?,?,?)",
                       (f["title"], f.get("department"), f.get("location"), f.get("status") or "open", now()))
    audit(conn, user["username"], "job.create", "job", cur.lastrowid, f)
    return get_job(conn, cur.lastrowid)


def get_job(conn, jid):
    r = conn.execute("SELECT * FROM jobs WHERE id=?", (jid,)).fetchone()
    if not r:
        raise NotFound("job not found")
    return dict(r)


def update_job(conn, user, jid, data):
    require(user, "job.write", "edit jobs")
    get_job(conn, jid)
    f = _job_fields(data, partial=True)
    if f:
        sets = ", ".join(f"{k}=?" for k in f)
        conn.execute(f"UPDATE jobs SET {sets} WHERE id=?", (*f.values(), jid))
        audit(conn, user["username"], "job.update", "job", jid, f)
    return get_job(conn, jid)


def delete_job(conn, user, jid):
    require(user, "job.write", "delete jobs")
    get_job(conn, jid)
    if conn.execute("SELECT 1 FROM candidates WHERE job_id=?", (jid,)).fetchone():
        raise Conflict("this job still has candidates; close it instead of deleting it")
    conn.execute("DELETE FROM jobs WHERE id=?", (jid,))
    audit(conn, user["username"], "job.delete", "job", jid)


# ---------- candidates ----------
def _cand(row):
    d = dict(row)
    d["next_stages"] = next_stages(d["stage"])
    return d


def list_candidates(conn, job_id=None, stage=None, q=None, max_notice=None, min_exp=None, active_only=False):
    sql = ("SELECT c.*, j.title AS job_title FROM candidates c "
           "LEFT JOIN jobs j ON j.id=c.job_id WHERE 1=1")
    args = []
    if job_id:
        sql += " AND c.job_id=?"
        args.append(job_id)
    if stage:
        sql += " AND c.stage=?"
        args.append(stage)
    if q:
        sql += " AND (c.name LIKE ? OR c.email LIKE ? OR c.current_company LIKE ?)"
        args += [f"%{q}%"] * 3
    if max_notice is not None:
        sql += " AND c.notice_period_days IS NOT NULL AND c.notice_period_days<=?"
        args.append(max_notice)
    if min_exp is not None:
        sql += " AND c.experience_years>=?"
        args.append(min_exp)
    if active_only:
        sql += " AND c.stage NOT IN ('Hired','Rejected')"
    sql += " ORDER BY c.updated_at DESC, c.id DESC"
    return [_cand(r) for r in conn.execute(sql, args).fetchall()]


def get_candidate(conn, cid):
    r = conn.execute("SELECT c.*, j.title AS job_title FROM candidates c "
                     "LEFT JOIN jobs j ON j.id=c.job_id WHERE c.id=?", (cid,)).fetchone()
    if not r:
        raise NotFound("candidate not found")
    return _cand(r)


def pipeline_summary(conn, job_id=None):
    sql, args = "SELECT stage, COUNT(*) n FROM candidates", []
    if job_id:
        sql += " WHERE job_id=?"
        args.append(job_id)
    counts = {r["stage"]: r["n"] for r in conn.execute(sql + " GROUP BY stage", args)}
    return {s: counts.get(s, 0) for s in STAGES}


def create_candidate(conn, user, data):
    require(user, "candidate.create", "add candidates")
    fields = {k: validate_field(conn, k, data.get(k)) for k in ("name", "email")}
    for k in ("phone", "job_id", "notice_period_days", "experience_years", "current_company", "source", "notes"):
        if k in data:
            fields[k] = validate_field(conn, k, data[k])
    fields["stage"] = validate_field(conn, "stage", data.get("stage") or "Applied")
    fields["created_at"] = fields["updated_at"] = now()
    cols = ", ".join(fields)
    try:
        cur = conn.execute(f"INSERT INTO candidates({cols}) VALUES ({', '.join('?' * len(fields))})",
                           list(fields.values()))
    except sqlite3.IntegrityError:
        raise Conflict("a candidate with this email already exists")
    audit(conn, user["username"], "candidate.create", "candidate", cur.lastrowid, {"email": fields["email"]})
    return get_candidate(conn, cur.lastrowid)


def update_candidate(conn, user, cid, changes, via="api"):
    """The single choke point for every candidate edit (UI, API and approved assistant actions)."""
    cand = get_candidate(conn, cid)
    if not changes:
        raise Invalid("nothing to change")
    new_values = {}
    for field, value in changes.items():
        if field not in EDITABLE:
            raise Invalid(f"'{field}' cannot be edited")
        require(user, field_perm(field), f"change {field.replace('_', ' ')}")
        v = validate_field(conn, field, value)
        if field == "stage":
            check_transition(cand["stage"], v)
        if v != cand[field]:
            new_values[field] = v
    if not new_values:
        return cand
    new_values["updated_at"] = now()
    sets = ", ".join(f"{k}=?" for k in new_values)
    try:
        conn.execute(f"UPDATE candidates SET {sets} WHERE id=?", (*new_values.values(), cid))
    except sqlite3.IntegrityError:
        raise Conflict("another candidate already uses this email")
    diff = {k: {"from": cand[k], "to": v} for k, v in new_values.items() if k != "updated_at"}
    audit(conn, user["username"], "candidate.update", "candidate", cid, {"via": via, "changes": diff})
    return get_candidate(conn, cid)


def delete_candidate(conn, user, cid):
    require(user, "candidate.delete", "delete candidates")
    get_candidate(conn, cid)
    conn.execute("DELETE FROM candidates WHERE id=?", (cid,))
    audit(conn, user["username"], "candidate.delete", "candidate", cid)


# ---------- assistant proposals: nothing changes until the same user approves ----------
def propose_update(conn, user, cid, field, value, reason=""):
    if field not in CHAT_FIELDS:
        raise Invalid(f"the assistant can only change: {', '.join(CHAT_FIELDS)}")
    require(user, field_perm(field), f"change {field.replace('_', ' ')}")
    cand = get_candidate(conn, cid)
    old = cand[field]
    new = validate_field(conn, field, value)
    if field == "stage":
        check_transition(cand["stage"], new)
    if field == "notes":      # the assistant appends a dated note; it never rewrites notes
        stamp = db.today().isoformat()
        new = (old + "\n" if old else "") + f"[{stamp} via assistant] {new.strip()}"
        validate_field(conn, "notes", new)
    if new == old:
        raise Invalid("that would not change anything")
    cur = conn.execute(
        "INSERT INTO pending_actions(created_at, actor, candidate_id, field, old_value, new_value, reason) "
        "VALUES (?,?,?,?,?,?,?)",
        (now(), user["username"], cid, field, json.dumps(old), json.dumps(new), (reason or "")[:300]))
    audit(conn, user["username"], "assistant.propose", "candidate", cid,
          {"field": field, "from": old, "to": new, "action_id": cur.lastrowid})
    return get_action(conn, cur.lastrowid)


def _action_dict(conn, row):
    d = dict(row)
    d["old_value"], d["new_value"] = json.loads(d["old_value"]), json.loads(d["new_value"])
    c = conn.execute("SELECT name FROM candidates WHERE id=?", (d["candidate_id"],)).fetchone()
    d["candidate_name"] = c["name"] if c else "(deleted)"
    return d


def get_action(conn, aid):
    r = conn.execute("SELECT * FROM pending_actions WHERE id=?", (aid,)).fetchone()
    if not r:
        raise NotFound("action not found")
    return _action_dict(conn, r)


def list_actions(conn, user):
    rows = conn.execute("SELECT * FROM pending_actions WHERE actor=? AND status='pending' ORDER BY id DESC",
                        (user["username"],)).fetchall()
    return [_action_dict(conn, r) for r in rows]


def resolve_action(conn, user, aid, approve):
    a = get_action(conn, aid)
    if a["actor"] != user["username"]:
        raise Forbidden("only the person the assistant was working for can approve or reject this")
    if a["status"] != "pending":
        raise Conflict(f"this action is already {a['status']}")
    age = dt.datetime.now(dt.timezone.utc) - dt.datetime.strptime(a["created_at"], "%Y-%m-%dT%H:%M:%SZ").replace(
        tzinfo=dt.timezone.utc)
    if age > dt.timedelta(minutes=ACTION_TTL_MINUTES):
        _close(conn, user, a, "expired")
        conn.commit()
        raise Conflict("this proposal expired; ask the assistant again")
    if not approve:
        _close(conn, user, a, "rejected")
        return get_action(conn, aid)
    try:
        current = get_candidate(conn, a["candidate_id"])
    except NotFound:
        _close(conn, user, a, "stale")
        conn.commit()
        raise Conflict("the candidate no longer exists")
    if current[a["field"]] != a["old_value"]:
        _close(conn, user, a, "stale")
        conn.commit()
        raise Conflict("this candidate changed after the proposal was made; ask the assistant again")
    update_candidate(conn, user, a["candidate_id"], {a["field"]: a["new_value"]}, via=f"assistant action {aid}")
    _close(conn, user, a, "approved")
    return get_action(conn, aid)


def _close(conn, user, a, status):
    conn.execute("UPDATE pending_actions SET status=?, resolved_at=? WHERE id=?", (status, now(), a["id"]))
    audit(conn, user["username"], f"assistant.{status}", "candidate", a["candidate_id"], {"action_id": a["id"]})


# ---------- CSV import (preview is stored server-side; commit only takes an id) ----------
def import_preview(conn, user, text):
    require(user, "import", "import candidates")
    jobs = [(r["id"], r["title"]) for r in conn.execute("SELECT id, title FROM jobs")]
    existing = {r["email"].lower(): r["id"] for r in conn.execute("SELECT id, email FROM candidates")}
    try:
        result = cleaning.preview(text, existing, jobs)
    except ValueError as e:
        raise Invalid(str(e))
    import uuid
    batch_id = uuid.uuid4().hex
    conn.execute("INSERT INTO import_batches(id, actor, payload, created_at) VALUES (?,?,?,?)",
                 (batch_id, user["username"], json.dumps(result), now()))
    result["batch_id"] = batch_id
    return result


def import_commit(conn, user, batch_id, include_lines):
    require(user, "import", "import candidates")
    b = conn.execute("SELECT * FROM import_batches WHERE id=?", (batch_id,)).fetchone()
    if not b or b["actor"] != user["username"]:
        raise NotFound("import preview not found")
    if b["committed"]:
        raise Conflict("this import was already committed")
    result = json.loads(b["payload"])
    wanted = set(include_lines)
    added = skipped = 0
    for row in result["rows"]:
        if row["line"] not in wanted or row["status"] not in ("ok", "warn"):
            skipped += 1
            continue
        c = row["clean"]
        try:
            conn.execute(
                "INSERT INTO candidates(name,email,phone,job_id,stage,notice_period_days,experience_years,"
                "current_company,source,notes,created_at,updated_at) VALUES (?,?,?,?,?,?,?,?,?,?,?,?)",
                (c["name"], c["email"], c["phone"], c["job_id"], c["stage"], c["notice_period_days"],
                 c["experience_years"], c["current_company"], c["source"], c["notes"], now(), now()))
            added += 1
        except sqlite3.IntegrityError:
            skipped += 1
    conn.execute("UPDATE import_batches SET committed=1 WHERE id=?", (batch_id,))
    audit(conn, user["username"], "import.commit", "import", None, {"added": added, "skipped": skipped})
    return {"added": added, "skipped": skipped}


def list_audit(conn, limit=100):
    return [dict(r) for r in conn.execute("SELECT * FROM audit ORDER BY id DESC LIMIT ?", (limit,))]
