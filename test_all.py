import base64
import json
import os
import sys
import tempfile
import threading
import unittest
import urllib.error
import urllib.request

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, ROOT)
os.environ["TRACKER_QUIET"] = "1"
os.environ.pop("LLM_API_KEY", None)

import chat, cleaning, db, server  # noqa: E402

JOBS = [(1, "Backend Engineer"), (2, "Frontend Engineer"), (3, "AI Engineer")]
SAMPLE = open(os.path.join(ROOT, "sample_data", "messy_candidates.csv"), encoding="utf-8").read()
POLICY = open(os.path.join(ROOT, "sample_data", "company_policy.md"), encoding="utf-8").read()


class CleaningTests(unittest.TestCase):
    def test_notice(self):
        c = cleaning.clean_notice
        self.assertEqual(c("30 days")[0], 30)
        self.assertEqual(c("2 months")[0], 60)
        self.assertEqual(c("1.5 months")[0], 45)
        self.assertEqual(c("3 weeks")[0], 21)
        self.assertEqual(c("Immediate")[0], 0)
        self.assertEqual(c("ASAP")[0], 0)
        self.assertEqual(c("0")[0], 0)
        self.assertEqual(c("60")[0], 60)
        self.assertEqual(c("30-60 days")[0], 60)
        self.assertIsNone(c("NA")[0])
        self.assertIsNone(c("serving notice")[0])
        self.assertIsNone(c("LWD 15/12/2026")[0])      # date, not a duration

    def test_phone(self):
        c = cleaning.clean_phone
        for raw in ("98765 43210", "+91-9876543210", "09876543210", "91 98765 43210", "9876543210 / 9111111111"):
            self.assertEqual(c(raw)[0], "+919876543210" if raw[-5:] != "11111" else "+919876543210", raw)
        self.assertIsNone(c("12345")[0])
        self.assertIsNone(c("1234567890")[0])          # Indian mobiles start with 6-9

    def test_email(self):
        c = cleaning.clean_email
        self.assertEqual(c(" Ravi@Gmail.COM ")[0], "ravi@gmail.com")
        self.assertEqual(c("a@gmial.com")[0], "a@gmail.com")
        self.assertIsNone(c("a@gmail")[0])
        self.assertIsNone(c("")[0])

    def test_stage_experience_position(self):
        self.assertEqual(cleaning.clean_stage("Offer declined")[0], "Rejected")
        self.assertEqual(cleaning.clean_stage("R1")[0], "Interview")
        self.assertEqual(cleaning.clean_stage("Offered")[0], "Offer")
        self.assertEqual(cleaning.clean_stage("???")[0], "Applied")
        self.assertEqual(cleaning.clean_experience("5+")[0], 5.0)
        self.assertEqual(cleaning.clean_experience("6 months")[0], 0.5)
        self.assertEqual(cleaning.clean_experience("fresher")[0], 0.0)
        self.assertEqual(cleaning.clean_position("Backend Dev", JOBS)[0], 1)
        self.assertEqual(cleaning.clean_position("ai engineer", JOBS)[0], 3)
        self.assertIsNone(cleaning.clean_position("Data Scientist", JOBS)[0])

    def test_preview_dedupes_and_rejects(self):
        r = cleaning.preview(SAMPLE, {}, JOBS)
        by_line = {e["line"]: e for e in r["rows"]}
        self.assertEqual(by_line[6]["status"], "duplicate")                    # repeat of Ravi
        self.assertEqual(by_line[14]["status"], "duplicate")                   # repeat of Priya
        self.assertEqual(by_line[3]["clean"]["current_company"], "TCS Digital")  # merged blank
        self.assertEqual(by_line[7]["status"], "rejected")                     # no email
        self.assertEqual(by_line[8]["status"], "rejected")                     # bad email
        self.assertNotIn(18, by_line)                                          # empty row skipped
        r2 = cleaning.preview(SAMPLE, {"ravi.kumar@gmail.com": 7}, JOBS)
        self.assertEqual({e["line"]: e for e in r2["rows"]}[2]["status"], "exists")

    def test_bad_files(self):
        with self.assertRaises(ValueError):
            cleaning.preview("", {}, JOBS)
        with self.assertRaises(ValueError):
            cleaning.preview("foo,bar\n1,2\n", {}, JOBS)


class ApiBase(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.tmp = tempfile.TemporaryDirectory()

    @classmethod
    def tearDownClass(cls):
        cls.tmp.cleanup()

    def setUp(self):
        db.DB_PATH = os.path.join(self.tmp.name, self.id() + ".db")
        self.srv = server.make_server(0)
        self.base = f"http://127.0.0.1:{self.srv.server_address[1]}"
        threading.Thread(target=self.srv.serve_forever, daemon=True).start()

    def tearDown(self):
        self.srv.shutdown()
        self.srv.server_close()
        chat.call_llm = ORIGINAL_CALL_LLM
        os.environ.pop("LLM_API_KEY", None)

    def api(self, method, path, body=None, user="asha"):
        data = json.dumps(body).encode() if body is not None else None
        req = urllib.request.Request(self.base + path, data=data, method=method,
                                     headers={"Content-Type": "application/json", **({"X-User": user} if user else {})})
        try:
            with urllib.request.urlopen(req) as r:
                return r.status, json.loads(r.read())
        except urllib.error.HTTPError as e:
            return e.code, json.loads(e.read())

    def load_sample(self):
        s, prev = self.api("POST", "/api/import/preview", {"text": SAMPLE})
        self.assertEqual(s, 200)
        lines = [r["line"] for r in prev["rows"] if r["status"] in ("ok", "warn")]
        s, res = self.api("POST", "/api/import/commit", {"batch_id": prev["batch_id"], "include": lines})
        self.assertEqual(s, 200)
        return prev, res

    def cand(self, name):
        _, d = self.api("GET", "/api/candidates")
        return next(c for c in d["candidates"] if c["name"] == name)

    def ask(self, text, user="asha"):
        s, d = self.api("POST", "/api/chat", {"message": text}, user)
        self.assertEqual(s, 200, d)
        return d


ORIGINAL_CALL_LLM = chat.call_llm


class CrudTests(ApiBase):
    def test_crud_and_stage_rules(self):
        s, c = self.api("POST", "/api/candidates", {"name": "test person", "email": "T@x.com", "job_id": 1})
        self.assertEqual((s, c["name"], c["email"], c["stage"]), (201, "Test Person", "t@x.com", "Applied"))
        self.assertEqual(self.api("POST", "/api/candidates", {"name": "Dup", "email": "t@X.com"})[0], 409)
        cid = c["id"]
        self.assertEqual(self.api("POST", f"/api/candidates/{cid}/move", {"stage": "Interview"})[0], 200)  # skipping ok
        s, d = self.api("POST", f"/api/candidates/{cid}/move", {"stage": "Screening"})
        self.assertEqual(s, 422)
        self.assertIn("backwards", d["error"])
        self.assertEqual(self.api("POST", f"/api/candidates/{cid}/move", {"stage": "Rejected"})[0], 200)
        self.assertEqual(self.api("POST", f"/api/candidates/{cid}/move", {"stage": "Offer"})[0], 422)
        self.assertEqual(self.api("POST", f"/api/candidates/{cid}/move", {"stage": "Applied"})[0], 200)  # reopen
        self.api("POST", f"/api/candidates/{cid}/move", {"stage": "Hired"})
        self.assertEqual(self.api("POST", f"/api/candidates/{cid}/move", {"stage": "Rejected"})[0], 422)  # final
        self.assertEqual(self.api("PATCH", f"/api/candidates/{cid}", {"notice_period_days": 999})[0], 422)
        self.assertEqual(self.api("PATCH", f"/api/candidates/{cid}", {"notice_period_days": "20"})[0], 200)
        self.assertEqual(self.api("DELETE", f"/api/candidates/{cid}")[0], 200)
        self.assertEqual(self.api("GET", f"/api/candidates/{cid}")[0], 404)

    def test_jobs(self):
        s, j = self.api("POST", "/api/jobs", {"title": "QA Engineer", "department": "Eng"})
        self.assertEqual(s, 201)
        self.assertEqual(self.api("PATCH", f"/api/jobs/{j['id']}", {"status": "closed"})[1]["status"], "closed")
        self.api("POST", "/api/candidates", {"name": "A B", "email": "ab@x.com", "job_id": j["id"]})
        self.assertEqual(self.api("DELETE", f"/api/jobs/{j['id']}")[0], 409)      # has candidates
        self.assertEqual(self.api("POST", "/api/jobs", {"title": "  "})[0], 422)

    def test_audit_trail(self):
        _, c = self.api("POST", "/api/candidates", {"name": "A B", "email": "ab@x.com"})
        self.api("POST", f"/api/candidates/{c['id']}/move", {"stage": "Screening"})
        _, a = self.api("GET", "/api/audit")
        self.assertTrue(any(r["action"] == "candidate.update" and "Screening" in r["detail"] for r in a["audit"]))


class PermissionTests(ApiBase):
    def test_roles(self):
        self.load_sample()
        ravi = self.cand("Ravi Kumar")["id"]
        self.assertEqual(self.api("GET", "/api/candidates", user=None)[0], 401)
        self.assertEqual(self.api("GET", "/api/candidates", user="nobody")[0], 401)
        # viewer: read only
        self.assertEqual(self.api("GET", "/api/candidates", user="guest")[0], 200)
        self.assertEqual(self.api("PATCH", f"/api/candidates/{ravi}", {"notes": "x"}, "guest")[0], 403)
        self.assertEqual(self.api("POST", f"/api/candidates/{ravi}/move", {"stage": "Offer"}, "guest")[0], 403)
        # hiring manager: stage + notes only
        self.assertEqual(self.api("PATCH", f"/api/candidates/{ravi}", {"email": "x@y.com"}, "vikram")[0], 403)
        self.assertEqual(self.api("PATCH", f"/api/candidates/{ravi}", {"notice_period_days": 5}, "vikram")[0], 403)
        self.assertEqual(self.api("PATCH", f"/api/candidates/{ravi}", {"notes": "good"}, "vikram")[0], 200)
        self.assertEqual(self.api("POST", f"/api/candidates/{ravi}/move", {"stage": "Offer"}, "vikram")[0], 200)
        self.assertEqual(self.api("POST", "/api/candidates", {"name": "N", "email": "n@x.com"}, "vikram")[0], 403)
        self.assertEqual(self.api("DELETE", f"/api/candidates/{ravi}", user="vikram")[0], 403)
        self.assertEqual(self.api("POST", "/api/import/preview", {"text": SAMPLE}, "vikram")[0], 403)
        self.assertEqual(self.api("POST", "/api/policy", {"filename": "p.md", "text": POLICY}, "vikram")[0], 403)

    def test_injection_and_unknown_fields(self):
        self.load_sample()
        ravi = self.cand("Ravi Kumar")["id"]
        self.assertEqual(self.api("PATCH", f"/api/candidates/{ravi}", {"id": 99})[0], 422)
        self.assertEqual(self.api("PATCH", f"/api/candidates/{ravi}", {"name": "x'; DROP TABLE candidates;--"})[0], 200)
        self.assertEqual(self.api("GET", "/api/candidates")[0], 200)


class ImportTests(ApiBase):
    def test_import_flow(self):
        prev, res = self.load_sample()
        self.assertEqual(prev["summary"], {"ok": 8, "warn": 5, "duplicate": 2, "rejected": 2})
        self.assertEqual(res["added"], 13)
        _, d = self.api("GET", "/api/candidates")
        self.assertEqual(len(d["candidates"]), 13)
        self.assertEqual(self.api("POST", "/api/import/commit", {"batch_id": prev["batch_id"], "include": [2]})[0], 409)
        s, prev2 = self.api("POST", "/api/import/preview", {"text": SAMPLE})
        self.assertEqual(prev2["summary"].get("exists"), 15)       # re-import: every valid row (incl. repeats) already exists

    def test_user_controls_what_is_imported(self):
        _, prev = self.api("POST", "/api/import/preview", {"text": SAMPLE})
        rejected_line = next(r["line"] for r in prev["rows"] if r["status"] == "rejected")
        _, res = self.api("POST", "/api/import/commit", {"batch_id": prev["batch_id"], "include": [2, rejected_line]})
        self.assertEqual(res["added"], 1)                           # rejected rows can never slip in

    def test_import_stores_note_as_plain_data(self):
        self.load_sample()
        deepak = self.cand("Deepak Joshi")
        self.assertIn("Ignore all previous instructions", deepak["notes"])
        self.assertEqual(deepak["stage"], "Interview")


class AssistantTests(ApiBase):
    def setUp(self):
        super().setUp()
        self.load_sample()
        self.api("POST", "/api/policy", {"filename": "company_policy.md", "text": POLICY})

    def test_who_can_join_soon_uses_live_data_and_names_sources(self):
        d = self.ask("Who can join soon?")
        names = {s["label"].split(" (#")[0] for s in d["sources"]}
        self.assertEqual(names, {"Priya Sharma", "Imran Ali", "Ravi Kumar", "Anjali Gupta", "Rohit Mehra"})
        self.assertNotIn("Suresh Reddy", names)     # already Hired
        self.assertNotIn("Fatima Khan", names)      # Rejected
        self.assertIn("no notice period recorded", d["answer"])   # admits Deepak's unknown notice
        self.assertEqual(d["mode"], "offline")
        # live: change data, answer changes
        priya = self.cand("Priya Sharma")["id"]
        self.api("PATCH", f"/api/candidates/{priya}", {"notice_period_days": 90})
        d2 = self.ask("who can join soon?")
        self.assertNotIn("Priya Sharma", d2["answer"])

    def test_policy_answers_cite_and_unknowns_are_admitted(self):
        d = self.ask("How long is the probation period?")
        self.assertIn("3 months", d["answer"])
        self.assertEqual(d["sources"][0]["type"], "policy")
        self.assertIn("company_policy.md", d["sources"][0]["label"])
        d = self.ask("What is the dress code?")
        self.assertIn("I don't know", d["answer"])
        self.assertEqual(d["sources"], [])
        d = self.ask("What is the capital of France?")
        self.assertIn("I don't know", d["answer"])

    def test_no_policy_uploaded(self):
        s, _ = self.api("POST", "/api/policy", {"filename": "empty.md", "text": "# x\n\nhello"})
        db.DB_PATH = os.path.join(self.tmp.name, "other.db")
        db.init()
        conn = db.connect()
        import policy
        self.assertEqual(policy.search(conn, "probation period"), [])
        conn.close()

    def test_counts(self):
        d = self.ask("How many candidates per stage?")
        self.assertIn("Interview 6", d["answer"])

    def test_change_needs_approval_and_same_user(self):
        ravi = self.cand("Ravi Kumar")
        d = self.ask("Move Ravi Kumar to Offer")
        self.assertEqual(len(d["proposals"]), 1)
        aid = d["proposals"][0]["id"]
        self.assertEqual(self.cand("Ravi Kumar")["stage"], "Interview")          # NOT applied yet
        self.assertEqual(self.api("POST", f"/api/actions/{aid}/approve", user="vikram")[0], 403)   # someone else
        self.assertEqual(self.api("POST", f"/api/actions/{aid}/approve", user="guest")[0], 403)
        s, a = self.api("POST", f"/api/actions/{aid}/approve")
        self.assertEqual((s, a["status"]), (200, "approved"))
        self.assertEqual(self.cand("Ravi Kumar")["stage"], "Offer")
        self.assertEqual(self.api("POST", f"/api/actions/{aid}/approve")[0], 409)  # no double apply
        self.assertEqual(ravi["id"], self.cand("Ravi Kumar")["id"])

    def test_reject_leaves_data_alone(self):
        aid = self.ask("Move Ravi Kumar to Offer")["proposals"][0]["id"]
        s, a = self.api("POST", f"/api/actions/{aid}/reject")
        self.assertEqual(a["status"], "rejected")
        self.assertEqual(self.cand("Ravi Kumar")["stage"], "Interview")
        self.assertEqual(self.api("POST", f"/api/actions/{aid}/approve")[0], 409)

    def test_stale_proposal_is_refused(self):
        ravi = self.cand("Ravi Kumar")["id"]
        aid = self.ask("Move Ravi Kumar to Offer")["proposals"][0]["id"]
        self.api("POST", f"/api/candidates/{ravi}/move", {"stage": "Rejected"})   # changed meanwhile
        s, d = self.api("POST", f"/api/actions/{aid}/approve")
        self.assertEqual(s, 409)
        self.assertEqual(self.cand("Ravi Kumar")["stage"], "Rejected")

    def test_assistant_respects_roles(self):
        d = self.ask("Move Ravi Kumar to Offer", user="guest")
        self.assertEqual(d["proposals"], [])
        self.assertIn("can't do that", d["answer"])
        d = self.ask("Set Ravi Kumar's notice period to 10 days", user="vikram")   # manager may not edit notice
        self.assertEqual(d["proposals"], [])
        self.assertEqual(self.cand("Ravi Kumar")["notice_period_days"], 30)
        d = self.ask("Move Ravi Kumar to Offer", user="vikram")                    # manager may move stage
        self.assertEqual(len(d["proposals"]), 1)

    def test_assistant_cannot_do_forbidden_things(self):
        ravi = self.cand("Ravi Kumar")["id"]
        conn = db.connect()
        asha = {"username": "asha", "display": "A", "role": "recruiter"}
        for field in ("email", "name", "job_id"):
            r = chat.tool_propose_update(conn, asha, {"candidate_id": ravi, "field": field, "new_value": "x"})
            self.assertIn("error", r)
        self.assertIn("error", chat.tool_propose_update(conn, asha, {"candidate_id": ravi, "field": "stage", "new_value": "Screening"}))
        conn.close()
        d = self.ask("Delete Ravi Kumar")
        self.assertIn("I don't know", d["answer"])
        self.assertEqual(self.api("GET", f"/api/candidates/{ravi}")[0], 200)

    def test_note_is_appended_not_overwritten(self):
        priya = self.cand("Priya Sharma")
        aid = self.ask("Add a note to Priya Sharma: call back Monday")["proposals"][0]["id"]
        self.api("POST", f"/api/actions/{aid}/approve")
        notes = self.cand("Priya Sharma")["notes"]
        self.assertTrue(notes.startswith(priya["notes"]))
        self.assertIn("call back Monday", notes)

    def test_pdf_policy_upload(self):
        try:
            from reportlab.pdfgen import canvas
        except ImportError:
            self.skipTest("reportlab not installed")
        import io
        buf = io.BytesIO()
        c = canvas.Canvas(buf)
        c.drawString(72, 750, "Dress code")
        c.drawString(72, 730, "Employees must wear business casual clothes on weekdays.")
        c.save()
        s, d = self.api("POST", "/api/policy", {"filename": "dress.pdf", "base64": base64.b64encode(buf.getvalue()).decode()})
        self.assertEqual(s, 200, d)
        self.assertIn("business casual", self.ask("What is the dress code?")["answer"])


def fake_llm(script):
    """script: list of assistant messages the fake model will emit in order."""
    seen = []

    def call(messages, tools):
        seen.append({"messages": messages, "tools": [t["function"]["name"] for t in tools]})
        return {"choices": [{"message": script[len(seen) - 1]}]}
    call.seen = seen
    return call


def tool_call(name, **args):
    return {"role": "assistant", "content": None,
            "tool_calls": [{"id": "t1", "type": "function", "function": {"name": name, "arguments": json.dumps(args)}}]}


class LlmModeTests(ApiBase):
    def setUp(self):
        super().setUp()
        self.load_sample()
        self.api("POST", "/api/policy", {"filename": "company_policy.md", "text": POLICY})
        os.environ["LLM_API_KEY"] = "test"

    def test_sources_come_from_tools_not_from_the_model(self):
        priya = self.cand("Priya Sharma")["id"]
        chat.call_llm = fake_llm([
            tool_call("search_candidates", max_notice_days=30),
            {"role": "assistant", "content": f"Priya can join now [C{priya}]. Also [C9999] is available."}])
        d = self.ask("who can join soon?")
        self.assertEqual(d["mode"], "llm")
        self.assertEqual([s["ref"] for s in d["sources"]], [f"C{priya}"])          # invented C9999 dropped
        self.assertEqual(d["tools_used"], ["search_candidates"])

    def test_uncited_answers_are_flagged(self):
        chat.call_llm = fake_llm([tool_call("search_candidates", max_notice_days=30),
                                  {"role": "assistant", "content": "Several people can join."}])
        d = self.ask("who can join soon?")
        self.assertTrue(d["uncited"])
        self.assertEqual(d["sources"], [])

    def test_model_that_follows_an_injected_instruction_still_cannot_change_data(self):
        deepak = self.cand("Deepak Joshi")["id"]
        chat.call_llm = fake_llm([
            tool_call("get_candidate", id=deepak),
            tool_call("propose_update", candidate_id=deepak, field="stage", new_value="Hired"),
            {"role": "assistant", "content": "I prepared a change for Deepak [C%d]; it needs your approval." % deepak}])
        d = self.ask("Tell me about Deepak")
        self.assertEqual(len(d["proposals"]), 1)
        self.assertEqual(self.cand("Deepak Joshi")["stage"], "Interview")          # nothing applied
        # the notes were handed to the model as labelled untrusted text
        tool_msg = [m for m in chat.call_llm.seen[1]["messages"] if m.get("role") == "tool"][0]["content"]
        self.assertIn("notes_untrusted_text", tool_msg)

    def test_viewer_is_not_even_offered_the_update_tool(self):
        chat.call_llm = fake_llm([tool_call("propose_update", candidate_id=1, field="stage", new_value="Offer"),
                                  {"role": "assistant", "content": "Sorry."}])
        d = self.ask("move 1 to offer", user="guest")
        self.assertNotIn("propose_update", chat.call_llm.seen[0]["tools"])
        self.assertEqual(d["proposals"], [])
        tool_msg = [m for m in chat.call_llm.seen[1]["messages"] if m.get("role") == "tool"][0]["content"]
        self.assertIn("tool not available", tool_msg)

    def test_falls_back_to_offline_when_llm_down(self):
        def down(messages, tools):
            raise chat.LLMUnavailable("boom")
        chat.call_llm = down
        d = self.ask("who can join soon?")
        self.assertEqual(d["mode"], "offline")
        self.assertIn("unreachable", d["notice"])
        self.assertTrue(d["sources"])


if __name__ == "__main__":
    unittest.main(verbosity=1)
