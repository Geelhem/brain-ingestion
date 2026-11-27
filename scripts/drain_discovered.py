"""Bounded discovery-drain batches with a stable TMPDIR and authoritative DB snapshots."""
from __future__ import annotations

import argparse
import json
import os
import sqlite3
import subprocess
import sys
import time
from datetime import datetime, timezone
from pathlib import Path

REPO = Path(__file__).resolve().parent.parent
DB = REPO / ".ingest-state" / "manifest.db"
LOG = REPO / "logs" / "gs568_reextract.log"
STABLE_TMPDIR = REPO / ".tmp-ocr"
PY = REPO / ".venv" / "bin" / "python"
CFG = "ingest.config.yaml"
SRE_AGENT_ID = "5cfb0485-db99-42ee-bf22-4ff9c4cf908b"
STATUSES = ("discovered", "extracted", "extraction_failed", "failed",
            "quarantined", "anonymised", "deduped")


def ts() -> str:
    return datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


def snapshot() -> dict:
    con = sqlite3.connect(f"file:{DB}?mode=ro", uri=True)
    out: dict = {}
    for label, where in (("overall", ""), ("pdf", " WHERE lower(path) LIKE '%.pdf'")):
        rows = con.execute(
            f"SELECT status, COUNT(*) FROM files{where} GROUP BY status"
        ).fetchall()
        out[label] = {k: v for k, v in rows}
        for s in STATUSES:
            out[label].setdefault(s, 0)
    out["quick_check"] = con.execute("PRAGMA quick_check").fetchone()[0]
    nxt = con.execute(
        "SELECT path FROM files WHERE status='discovered' "
        "AND lower(path) LIKE '%.pdf' ORDER BY path LIMIT 1"
    ).fetchone()
    out["next_discovered_pdf"] = nxt[0] if nxt else None
    con.close()
    return out


def bad_text(text: str) -> str | None:
    t = (text or "").strip()
    if not t:
        return "empty"
    words = len(t.split())
    if words < 80:
        return f"too-few-words:{words}"
    low = t[:400].lower()
    if low.startswith(("<!doctype", "<html", "<head", "<body", "<?xml")):
        return "html-head"
    if low.startswith(("{", "[")):
        return "json-or-array-head"
    if low.count("<") > 5 and low.count(">") > 5:
        return "html-tag-density"
    return None


def verify_new(since: float, sample: int = 5) -> dict:
    con = sqlite3.connect(f"file:{DB}?mode=ro", uri=True)
    rows = con.execute(
        "SELECT path, updated_at FROM files WHERE status='extracted' "
        "AND lower(path) LIKE '%.pdf' AND updated_at >= ? ORDER BY updated_at DESC LIMIT ?",
        (since, sample),
    ).fetchall()
    checked, bad, no_chunks = [], [], []
    for path, _u in rows:
        parts = con.execute(
            "SELECT text FROM chunks WHERE file_path=? ORDER BY seq", (path,)
        ).fetchall()
        if not parts:
            no_chunks.append(path)
            continue
        reason = bad_text("\n\n".join(p[0] for p in parts))
        checked.append(path)
        if reason:
            bad.append((path, reason))
    con.close()
    return {"sampled": len(rows), "checked": len(checked),
            "no_chunks": no_chunks, "bad": bad, "ok": len(checked) - len(bad)}


def append_log(text: str) -> None:
    LOG.parent.mkdir(parents=True, exist_ok=True)
    with LOG.open("a", encoding="utf-8") as f:
        f.write(text)
        if not text.endswith("\n"):
            f.write("\n")


def run_batch(limit: int, timeout: int = 3600) -> dict:
    STABLE_TMPDIR.mkdir(parents=True, exist_ok=True)
    env = os.environ.copy()
    stable = str(STABLE_TMPDIR.resolve())
    env["TMPDIR"] = stable
    env["TEMP"] = stable
    env["TMP"] = stable

    before = snapshot()
    started = time.time()
    batch_start_ts = started
    cmd = [str(PY), "-m", "mfl_brain", "crawl", "--config", CFG,
           "--no-walk", "--order", "path", "--ext", "pdf",
           "--limit", str(limit)]
    timed_out = False
    try:
        proc = subprocess.run(cmd, cwd=str(REPO), env=env, capture_output=True,
                              text=True, timeout=timeout)
        stdout, stderr, rc = proc.stdout, proc.stderr, proc.returncode
    except subprocess.TimeoutExpired as exc:
        timed_out = True
        stdout = exc.stdout or ""
        stderr = exc.stderr or ""
        if isinstance(stdout, bytes):
            stdout = stdout.decode("utf-8", "replace")
        if isinstance(stderr, bytes):
            stderr = stderr.decode("utf-8", "replace")
        stderr += f"\n[drain] batch exceeded {timeout}s budget; terminated"
        rc = -1
    elapsed = time.time() - started
    after = snapshot()
    check = verify_new(batch_start_ts)

    entry = {
        "event": "gs576_batch", "at": ts(), "limit": limit,
        "elapsed_s": round(elapsed, 1), "rc": rc, "timed_out": timed_out,
        "command": " ".join(cmd), "tmpdir": stable,
        "before": before, "after": after, "text_check": check,
        "crawl_stdout": stdout.strip()[-2000:],
        "crawl_stderr": stderr.strip()[-2000:],
    }
    append_log("=== GS576 BATCH " + entry["at"] + " ===\n"
               + json.dumps(entry, ensure_ascii=False, sort_keys=True) + "\n")
    return entry


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--limit", type=int, default=50)
    ap.add_argument("--batches", type=int, default=1)
    ap.add_argument("--max-limit", type=int, default=50)
    ap.add_argument("--verify-only", action="store_true",
                    help="snapshot counts and verify recently extracted text, no crawl")
    ap.add_argument("--verify-window-s", type=int, default=86400)
    ap.add_argument("--batch-timeout", type=int, default=3600,
                    help="max seconds per crawl batch before it is terminated")
    args = ap.parse_args()
    if args.limit < 1 or args.limit > args.max_limit:
        print(f"limit must be 1..{args.max_limit}", file=sys.stderr)
        return 2

    if args.verify_only:
        before = snapshot()
        check = verify_new(time.time() - args.verify_window_s, sample=20)
        entry = {"event": "gs576_verify", "at": ts(), "snapshot": before,
                 "text_check": check, "window_s": args.verify_window_s}
        append_log("=== GS576 VERIFY " + entry["at"] + " ===\n"
                   + json.dumps(entry, ensure_ascii=False, sort_keys=True) + "\n")
        print(json.dumps(entry, ensure_ascii=False))
        return 0

    for i in range(args.batches):
        e = run_batch(args.limit, timeout=args.batch_timeout)
        b, a = e["before"], e["after"]
        print(json.dumps({
            "batch": i + 1, "at": e["at"], "rc": e["rc"],
            "elapsed_s": e["elapsed_s"],
            "discovered_pdf": [b["pdf"]["discovered"], a["pdf"]["discovered"]],
            "extracted_pdf": [b["pdf"]["extracted"], a["pdf"]["extracted"]],
            "extraction_failed_pdf": [b["pdf"]["extraction_failed"], a["pdf"]["extraction_failed"]],
            "extraction_failed_overall": [b["overall"]["extraction_failed"], a["overall"]["extraction_failed"]],
            "failed_pdf": [b["pdf"]["failed"], a["pdf"]["failed"]],
            "quarantined_overall": [b["overall"]["quarantined"], a["overall"]["quarantined"]],
            "quick_check": a["quick_check"],
            "text_check": e["text_check"],
            "stdout": e["crawl_stdout"],
        }, ensure_ascii=False))
        sys.stdout.flush()
    return 0


if __name__ == "__main__":
    sys.exit(main())
