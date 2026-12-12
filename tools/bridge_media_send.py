#!/usr/bin/env python3
# bridge_media_send.py -- WeChat bridge outbound media sender.
# (tools/ copy in the optimized fork; originally a local glue script.)
#
# The ONLY way Muse / the duty worker sends files or images to the owner.
# Wraps ilink.py send-*/proactive-* (POSITIONAL args, no --context-token
# option) with owner check, size/format routing, 5-minute dedup, and
# auto fallback from send-* to proactive-*.
#
#   send-image <to> <ctx> <path> [--key <id>]
#   send-file  <to> <ctx> <path> [--key <id>]
#   proactive-image <to> <path>
#   proactive-file  <to> <path>
# Outbound voice is silently dropped by the channel: never offered here.
#
# Pure Python 3 stdlib. owner.json is read read-only. Writes only:
#   state/sent_outbound.jsonl (5-minute dedup records).
#
# Usage: bridge_media_send.py --path <abs path> [--mode auto|reply|proactive]
#        [--as-file] [--context-token <token>] [--force] [--key <id>]
# Output: one JSON receipt on stdout (always valid JSON).
import argparse
import hashlib
import json
import os
import subprocess
import sys
import time

DATA_DIR = os.environ.get("ILINK_DATA_DIR") or os.path.expanduser(
    "~/wechat-ilink-data"
)
OWNER_FILE = os.path.join(DATA_DIR, "owner.json")
ILINK_PY = os.path.join(DATA_DIR, "ilink.py")
STATE_DIR = os.path.join(DATA_DIR, "state")
SENT_FILE = os.path.join(STATE_DIR, "sent_outbound.jsonl")
SENT_KEEP = 500
SENT_TRIM_AT = 600

IMAGE_EXTS = {".jpg", ".jpeg", ".png", ".gif"}
IMAGE_AUTO_MAX_BYTES = 10 * 1024 * 1024
HARD_MAX_BYTES = 100 * 1024 * 1024
DEDUP_WINDOW_SEC = 300
SEND_TIMEOUT_SEC = 120
OK_TOKENS = ("SEND_OK", "SEND_ALREADY_SENT", "PROACTIVE_OK")


def _ilink_python():
    """Python to run ilink.py with. Media up/download needs the
    `cryptography` package, which lives in the project's venv, not in
    system python3 (/usr/bin/python3 has no cryptography). Prefer the
    venv python; fall back to the current interpreter."""
    # Discovery order: $ILINK_PY, <repo>/.venv, ~/wechat-ilink-data/.venv,
    # then the current interpreter. Media AES needs cryptography,
    # which typically lives only in the project venv.
    candidates = [os.environ.get("ILINK_PY", "")]
    here = os.path.dirname(os.path.abspath(__file__))
    for base in (os.path.dirname(here), here, DATA_DIR):
        candidates.append(os.path.join(base, ".venv", "bin", "python"))
    for venv_py in candidates:
        if venv_py and os.path.isfile(venv_py) and os.access(venv_py, os.X_OK):
            return venv_py
    return sys.executable


ILINK_PYTHON = _ilink_python()


def load_owner_id():
    try:
        with open(OWNER_FILE, "r", encoding="utf-8") as f:
            d = json.load(f)
    except Exception:
        return ""
    v = d.get("owner_id")
    return v if isinstance(v, str) else ""


def file_sha256(path):
    h = hashlib.sha256()
    with open(path, "rb") as f:
        for chunk in iter(lambda: f.read(65536), b""):
            h.update(chunk)
    return h.hexdigest()


def _read_sent():
    try:
        with open(SENT_FILE, "r", encoding="utf-8") as f:
            rows = []
            for line in f:
                try:
                    rows.append(json.loads(line))
                except Exception:
                    continue
            return rows
    except FileNotFoundError:
        return []
    except Exception:
        return []


def is_recently_sent(sha256, to, kind, now):
    for row in _read_sent()[-200:]:
        if (row.get("sha256") == sha256 and row.get("to") == to
                and row.get("kind") == kind
                and now - int(row.get("ts", 0)) <= DEDUP_WINDOW_SEC):
            return True
    return False


def record_sent(sha256, to, kind, path, size):
    os.makedirs(STATE_DIR, exist_ok=True)
    rows = _read_sent()
    rows.append({"sha256": sha256, "to": to, "kind": kind,
                 "ts": int(time.time()), "file": path,
                 "size_bytes": size})
    if len(rows) > SENT_TRIM_AT:
        rows = rows[-SENT_KEEP:]
        tmp = SENT_FILE + ".tmp.%d" % os.getpid()
        with open(tmp, "w", encoding="utf-8") as f:
            for r in rows:
                f.write(json.dumps(r, ensure_ascii=False) + "\n")
        os.replace(tmp, SENT_FILE)
    else:
        with open(SENT_FILE, "a", encoding="utf-8") as f:
            f.write(json.dumps(rows[-1], ensure_ascii=False) + "\n")


def run_ilink(argv):
    """Run one ilink.py send/proactive command. Returns (ok, output)."""
    env = dict(os.environ)
    env["ILINK_DATA_DIR"] = DATA_DIR
    env["ILINK_AUTO_UPDATE"] = "0"
    try:
        p = subprocess.run(argv, capture_output=True, text=True,
                           timeout=SEND_TIMEOUT_SEC, env=env)
    except subprocess.TimeoutExpired:
        return False, "timeout after %ds" % SEND_TIMEOUT_SEC
    except Exception as e:
        return False, "spawn failed: %s" % e
    out = (p.stdout or "") + (p.stderr or "")
    if p.returncode == 0 and any(t in out for t in OK_TOKENS):
        return True, out.strip()
    return False, out.strip()[:300] or ("exit %d" % p.returncode)


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--path", required=True)
    ap.add_argument("--mode", default="auto",
                    choices=("auto", "reply", "proactive"))
    ap.add_argument("--as-file", action="store_true")
    ap.add_argument("--context-token", default="")
    ap.add_argument("--force", action="store_true")
    ap.add_argument("--key", default="")
    args = ap.parse_args()

    def fail(error, attempted=None):
        out = {"ok": False, "error": error}
        if attempted:
            out["attempted"] = attempted
        print(json.dumps(out, ensure_ascii=False))
        return 1

    to = load_owner_id()
    if not to:
        return fail("no_bound_owner")
    path = args.path
    if not os.path.isabs(path):
        return fail("path_must_be_absolute")
    if not os.path.isfile(path):
        return fail("file_not_found")
    size = os.path.getsize(path)
    if size == 0:
        return fail("empty_file")
    if size > HARD_MAX_BYTES:
        return fail("file_too_large")
    ext = os.path.splitext(path)[1].lower()
    if args.as_file:
        kind = "file"
    elif ext in IMAGE_EXTS and size <= IMAGE_AUTO_MAX_BYTES:
        kind = "image"
    else:
        kind = "file"
    sha = file_sha256(path)
    now = int(time.time())
    if not args.force and is_recently_sent(sha, to, kind, now):
        print(json.dumps(
            {"ok": True, "skipped": True,
             "reason": "duplicate_within_5min", "kind": kind,
             "file": path, "size_bytes": size,
             "sha256": sha[:12]}, ensure_ascii=False))
        return 0

    attempted = []
    if args.mode == "proactive":
        plan = [("proactive-" + kind, False)]
    elif args.mode == "reply":
        if not args.context_token:
            return fail("missing_context_token")
        plan = [("send-" + kind, True)]
    else:  # auto
        plan = []
        if args.context_token:
            plan.append(("send-" + kind, True))
        plan.append(("proactive-" + kind, False))

    last_err = ""
    for cmd_name, needs_ctx in plan:
        argv = [ILINK_PYTHON, ILINK_PY, cmd_name, to]
        if needs_ctx:
            argv.append(args.context_token)
        argv.append(path)
        if needs_ctx and args.key:
            argv += ["--key", args.key]
        attempted.append(cmd_name)
        ok, out = run_ilink(argv)
        if ok:
            record_sent(sha, to, kind, path, size)
            print(json.dumps(
                {"ok": True, "command_used": cmd_name, "kind": kind,
                 "file": path, "size_bytes": size, "sha256": sha[:12],
                 "already_sent": "SEND_ALREADY_SENT" in out},
                ensure_ascii=False))
            return 0
        last_err = out
    return fail(last_err or "send_failed", attempted=attempted)


if __name__ == "__main__":
    sys.exit(main())
