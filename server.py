"""HTTP server (standard library only). Run: python server.py"""
import json
import os
import re
import sys
import traceback
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from urllib.parse import parse_qs, urlparse

import chat
import db
import policy
import services
from services import AppError

HERE = os.path.dirname(os.path.abspath(__file__))
MAX_BODY = 4_000_000
ROUTES, PUBLIC = [], set()


def route(method, pattern, public=False):
    def deco(fn):
        ROUTES.append((method, re.compile("^" + pattern + "$"), fn))
        if public:
            PUBLIC.add(fn)
        return fn
    return deco


class Ctx:
    def __init__(self, conn, user, args, query, body):
        self.conn, self.user, self.args, self.query, self.body = conn, user, args, query, body


def _int(v, what="id"):
    try:
        return int(v)
    except (TypeError, ValueError):
        raise services.Invalid(f"{what} must be a number")


# ---- meta ----
@route("GET", "/api/users", public=True)
def users(c):
    rows = [dict(r) for r in c.conn.execute("SELECT username, display, role FROM users")]
    return 200, {"users": rows, "stages": db.STAGES, "llm_configured": chat.llm_configured()}


@route("GET", "/api/me")
def me(c):
    return 200, {**c.user, "permissions": sorted(services.PERMS.get(c.user["role"], []))}


# ---- jobs ----
@route("GET", "/api/jobs")
def jobs_list(c):
    return 200, {"jobs": services.list_jobs(c.conn)}


@route("POST", "/api/jobs")
def jobs_create(c):
    return 201, services.create_job(c.conn, c.user, c.body)


@route("PATCH", r"/api/jobs/(\d+)")
def jobs_update(c):
    return 200, services.update_job(c.conn, c.user, _int(c.args[0]), c.body)


@route("DELETE", r"/api/jobs/(\d+)")
def jobs_delete(c):
    services.delete_job(c.conn, c.user, _int(c.args[0]))
    return 200, {"ok": True}


# ---- candidates ----
@route("GET", "/api/candidates")
def cands_list(c):
    q = c.query
    rows = services.list_candidates(
        c.conn, job_id=int(q["job_id"]) if q.get("job_id") else None, stage=q.get("stage") or None,
        q=q.get("q") or None)
    return 200, {"candidates": rows, "summary": services.pipeline_summary(
        c.conn, int(q["job_id"]) if q.get("job_id") else None)}


@route("POST", "/api/candidates")
def cands_create(c):
    return 201, services.create_candidate(c.conn, c.user, c.body)


@route("GET", r"/api/candidates/(\d+)")
def cands_get(c):
    return 200, services.get_candidate(c.conn, _int(c.args[0]))


@route("PATCH", r"/api/candidates/(\d+)")
def cands_update(c):
    return 200, services.update_candidate(c.conn, c.user, _int(c.args[0]), c.body)


@route("POST", r"/api/candidates/(\d+)/move")
def cands_move(c):
    return 200, services.update_candidate(c.conn, c.user, _int(c.args[0]), {"stage": c.body.get("stage")})


@route("DELETE", r"/api/candidates/(\d+)")
def cands_delete(c):
    services.delete_candidate(c.conn, c.user, _int(c.args[0]))
    return 200, {"ok": True}


# ---- CSV import ----
@route("POST", "/api/import/preview")
def import_preview(c):
    return 200, services.import_preview(c.conn, c.user, str(c.body.get("text") or ""))


@route("POST", "/api/import/commit")
def import_commit(c):
    lines = c.body.get("include") or []
    if not isinstance(lines, list):
        raise services.Invalid("include must be a list of line numbers")
    return 200, services.import_commit(c.conn, c.user, str(c.body.get("batch_id") or ""), lines)


# ---- policy ----
@route("GET", "/api/policy")
def policy_list(c):
    return 200, {"docs": policy.list_docs(c.conn)}


@route("POST", "/api/policy")
def policy_upload(c):
    name = str(c.body.get("filename") or "policy.txt")
    text = policy.extract_text(name, c.body.get("text"), c.body.get("base64"))
    return 200, policy.upload(c.conn, c.user, name, text)


# ---- assistant ----
@route("POST", "/api/chat")
def chat_ask(c):
    return 200, chat.ask(c.conn, c.user, c.body.get("message"), c.body.get("history"))


@route("GET", "/api/actions")
def actions_list(c):
    return 200, {"actions": services.list_actions(c.conn, c.user)}


@route("POST", r"/api/actions/(\d+)/(approve|reject)")
def actions_resolve(c):
    return 200, services.resolve_action(c.conn, c.user, _int(c.args[0]), c.args[1] == "approve")


@route("GET", "/api/audit")
def audit_list(c):
    return 200, {"audit": services.list_audit(c.conn)}


class Handler(BaseHTTPRequestHandler):
    server_version = "Tracker/1.0"

    def log_message(self, fmt, *args):
        if os.environ.get("TRACKER_QUIET") != "1":
            super().log_message(fmt, *args)

    def _send(self, status, obj, ctype="application/json; charset=utf-8"):
        data = obj if isinstance(obj, bytes) else json.dumps(obj).encode()
        self.send_response(status)
        self.send_header("Content-Type", ctype)
        self.send_header("Content-Length", str(len(data)))
        self.send_header("X-Content-Type-Options", "nosniff")
        self.send_header("Cache-Control", "no-store")
        if ctype.startswith("text/html"):
            self.send_header("Content-Security-Policy",
                             "default-src 'self'; style-src 'self' 'unsafe-inline'; script-src 'self' 'unsafe-inline'")
        self.end_headers()
        self.wfile.write(data)

    def _body(self):
        n = int(self.headers.get("Content-Length") or 0)
        if n > MAX_BODY:
            raise services.Invalid("request too large")
        if not n:
            return {}
        data = json.loads(self.rfile.read(n))
        if not isinstance(data, dict):
            raise services.Invalid("JSON object expected")
        return data

    def _handle(self, method):
        url = urlparse(self.path)
        if method == "GET" and not url.path.startswith("/api/"):
            if url.path in ("/", "/index.html"):
                with open(os.path.join(HERE, "static", "index.html"), "rb") as f:
                    return self._send(200, f.read(), "text/html; charset=utf-8")
            return self._send(404, {"error": "not found"})
        for m, rx, fn in ROUTES:
            match = rx.match(url.path) if m == method else None
            if match:
                break
        else:
            return self._send(404, {"error": "not found"})
        conn = db.connect()
        try:
            body = self._body() if method in ("POST", "PATCH") else {}
            user = None if fn in PUBLIC else services.get_user(conn, self.headers.get("X-User"))
            query = {k: v[0] for k, v in parse_qs(url.query).items()}
            status, obj = fn(Ctx(conn, user, match.groups(), query, body))
            conn.commit()
        except AppError as e:
            conn.rollback()
            status, obj = e.status, {"error": e.message}
        except json.JSONDecodeError:
            conn.rollback()
            status, obj = 400, {"error": "request body is not valid JSON"}
        except Exception:
            conn.rollback()
            traceback.print_exc()
            status, obj = 500, {"error": "internal error"}
        finally:
            conn.close()
        self._send(status, obj)

    def do_GET(self): self._handle("GET")
    def do_POST(self): self._handle("POST")
    def do_PATCH(self): self._handle("PATCH")
    def do_DELETE(self): self._handle("DELETE")


def make_server(port=8000, host="127.0.0.1"):
    db.init()
    return ThreadingHTTPServer((host, port), Handler)


if __name__ == "__main__":
    port = int(sys.argv[1]) if len(sys.argv) > 1 else 8000
    srv = make_server(port)
    mode = "LLM mode" if chat.llm_configured() else "offline mode (set LLM_API_KEY to use a language model)"
    print(f"Recruiter tracker on http://127.0.0.1:{port}  |  assistant: {mode}")
    try:
        srv.serve_forever()
    except KeyboardInterrupt:
        print("\nbye")
