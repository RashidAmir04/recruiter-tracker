"""Policy document: split into chunks, keyword search (BM25), return source info.

Deliberately simple and dependency-free. If nothing matches well enough, search returns
an empty list, and the chatbot must say the policy doesn't cover it.
"""
import base64
import io
import math
import re

import services

STOP = set("""a an the and or of to in on for with is are was were be been it its this that these those at by from as
what which who whom how when where why do does did can could should would may might will shall i we you they he she
our your their my me us about into than then so if any there here have has had not no policy company please tell""".split())


def _stem(t):
    return re.sub(r"(ing|ed|es|s)$", "", t) if len(t) > 4 else t


def tokens(text):
    return [_stem(t) for t in re.findall(r"[a-z0-9]+", text.lower()) if t not in STOP and len(t) > 1]


def chunk(text):
    """Split into (section heading, passage) pairs. Short passages are merged with the next."""
    out, section, buf = [], None, []

    def flush():
        body = "\n".join(buf).strip()
        if body:
            out.append([section, body])
        buf.clear()

    for line in text.replace("\r", "").split("\n"):
        m = re.match(r"^\s{0,3}#{1,6}\s+(.*)$", line)
        if m:
            flush()
            section = m.group(1).strip()
        elif not line.strip():
            if sum(len(b) for b in buf) > 250:
                flush()
        else:
            buf.append(line.strip())
    flush()
    return [(s, t[:1500]) for s, t in out]


def extract_text(filename, text=None, b64=None):
    if text is not None:
        return text
    if b64 is None:
        raise services.Invalid("send the file as text or base64")
    raw = base64.b64decode(b64)
    if filename.lower().endswith(".pdf"):
        try:
            from pypdf import PdfReader
        except ImportError:
            raise services.Invalid("PDF support needs 'pip install pypdf'; or upload a .txt/.md version")
        return "\n\n".join((p.extract_text() or "") for p in PdfReader(io.BytesIO(raw)).pages)
    return raw.decode("utf-8", "replace")


def upload(conn, user, filename, text):
    services.require(user, "policy.upload", "upload policy documents")
    filename = (filename or "policy.txt").strip()[:120]
    chunks = chunk(text)
    if not chunks:
        raise services.Invalid("no readable text found in that file")
    conn.execute("DELETE FROM policy_chunks WHERE doc=?", (filename,))
    conn.executemany("INSERT INTO policy_chunks(doc, section, text) VALUES (?,?,?)",
                     [(filename, s, t) for s, t in chunks])
    services.audit(conn, user["username"], "policy.upload", "policy", None, {"doc": filename, "chunks": len(chunks)})
    return {"doc": filename, "chunks": len(chunks)}


def list_docs(conn):
    return [dict(r) for r in conn.execute(
        "SELECT doc, COUNT(*) AS chunks FROM policy_chunks GROUP BY doc ORDER BY doc")]


def search(conn, query, k=3):
    q_terms = set(tokens(query))
    rows = conn.execute("SELECT * FROM policy_chunks").fetchall()
    if not q_terms or not rows:
        return []
    docs = [(r, tokens((r["section"] or "") + " " + r["text"])) for r in rows]
    n = len(docs)
    avg = sum(len(t) for _, t in docs) / n or 1
    df = {t: sum(1 for _, toks in docs if t in toks) for t in q_terms}
    scored = []
    for r, toks in docs:
        matched = {t for t in q_terms if t in toks}
        if not matched:
            continue
        # need at least half of the distinct query words to appear, otherwise it is a weak match
        if len(matched) / len(q_terms) < 0.5:
            continue
        score = 0.0
        for t in matched:
            tf = toks.count(t)
            idf = math.log(1 + (n - df[t] + 0.5) / (df[t] + 0.5))
            score += idf * tf * 2.5 / (tf + 1.5 * (0.25 + 0.75 * len(toks) / avg))
        scored.append((score, r))
    scored.sort(key=lambda x: -x[0])
    return [{"ref": f"P{r['id']}", "doc": r["doc"], "section": r["section"], "text": r["text"],
             "score": round(s, 2)} for s, r in scored[:k]]
