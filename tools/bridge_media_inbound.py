#!/usr/bin/env python3
# bridge_media_inbound.py -- WeChat bridge inbound media glue.
# (tools/ copy in the optimized fork; originally a local glue script.)
#
# Consumes ONE poll event (a non-text message) and lands its media in
# media/inbox/YYYY-MM-DD/ with a worker-readable summary.
#
# IMPORTANT: ilink.py poll already downloads inbound media
# (download_media_item runs inside poll); the event JSON carries
# media_path (local absolute path). This script NEVER re-downloads and
# never calls a download subcommand (none exists). If media_path is
# missing/empty/not a file, it reports download_failed and does nothing.
#
# Pure Python 3 stdlib. owner.json is read read-only. Writes only:
#   media/inbox/... (copies) and state/seen_inbound.jsonl (dedup).
#
# Usage: bridge_media_inbound.py [--event-json '<json>']   (or stdin)
# Output: one JSON object on stdout (always valid JSON).
import argparse
import hashlib
import json
import mimetypes
import os
import re
import shutil
import sys
import time

DATA_DIR = os.environ.get("ILINK_DATA_DIR") or os.path.expanduser(
    "~/wechat-ilink-data"
)
OWNER_FILE = os.path.join(DATA_DIR, "owner.json")
INBOX_DIR = os.path.join(DATA_DIR, "media", "inbox")
STATE_DIR = os.path.join(DATA_DIR, "state")
SEEN_FILE = os.path.join(STATE_DIR, "seen_inbound.jsonl")
SEEN_KEEP = 2000
SEEN_TRIM_AT = 2500

LIMITS_MB = {
    "image": int(os.environ.get("ILINK_MAX_IMAGE_MB", "20")),
    "file": int(os.environ.get("ILINK_MAX_FILE_MB", "50")),
    "voice": int(os.environ.get("ILINK_MAX_VOICE_MB", "15")),
    "video": int(os.environ.get("ILINK_MAX_VIDEO_MB", "50")),
}
TEXT_EXTS = {
    ".txt", ".md", ".csv", ".tsv", ".json", ".jsonl", ".yaml", ".yml",
    ".xml", ".html", ".htm", ".log", ".ini", ".conf", ".env", ".py",
    ".js", ".ts", ".sh", ".bash", ".sql", ".php", ".css", ".go", ".rs",
}
TEXT_PREVIEW_MAX_BYTES = 2 * 1024 * 1024
TEXT_PREVIEW_CHARS = 4000


def _human(n):
    for unit in ("B", "KB", "MB", "GB"):
        if n < 1024 or unit == "GB":
            return f"{n:.0f}{unit}" if unit == "B" else f"{n:.1f}{unit}"
        n /= 1024.0
    return f"{n:.1f}GB"


def load_owner_ids():
    """Read owner.json read-only. Returns a set of owner id strings."""
    try:
        with open(OWNER_FILE, "r", encoding="utf-8") as f:
            d = json.load(f)
    except Exception:
        return set()
    ids = set()
    for key in ("owner_id", "owner_ids"):
        v = d.get(key)
        if isinstance(v, str) and v:
            ids.add(v)
        elif isinstance(v, list):
            ids.update(str(x) for x in v if x)
    return ids


def sanitize_filename(name):
    """Strip path separators, control chars and traversal tricks."""
    name = (name or "file").strip()
    name = re.sub(r'[\\/:*?"<>|]', "_", name)
    name = "".join(c if ord(c) >= 32 and ord(c) != 127 else "_" for c in name)
    name = name.replace("..", "_")
    name = name.strip(" .")
    if not name or name in (".", ".."):
        name = "file"
    if len(name) > 100:
        stem, dot, ext = name.rpartition(".")
        if dot and len(ext) <= 10 and stem:
            name = stem[: 100 - len(ext) - 1] + "." + ext
        else:
            name = name[:100]
    return name


def dedup_key(ev):
    mid = ev.get("message_id")
    if mid is not None and str(mid) != "":
        return "msg:" + str(mid)
    raw = "|".join(
        [
            str(ev.get("from_user_id", "")),
            str(ev.get("create_time", "")),
            str(ev.get("media_id", "")),
        ]
    ).encode("utf-8")
    return "sha:" + hashlib.sha256(raw).hexdigest()


def _read_seen():
    try:
        with open(SEEN_FILE, "r", encoding="utf-8") as f:
            keys = []
            for line in f:
                try:
                    keys.append(json.loads(line).get("key"))
                except Exception:
                    continue
            return keys
    except FileNotFoundError:
        return []
    except Exception:
        return []


def is_seen(key):
    return key in set(_read_seen())


def mark_seen(key):
    os.makedirs(STATE_DIR, exist_ok=True)
    keys = _read_seen()
    keys.append(key)
    if len(keys) > SEEN_TRIM_AT:
        keys = keys[-SEEN_KEEP:]
        tmp = SEEN_FILE + ".tmp.%d" % os.getpid()
        with open(tmp, "w", encoding="utf-8") as f:
            for k in keys:
                f.write(json.dumps({"key": k, "ts": int(time.time())},
                                   ensure_ascii=False) + "\n")
        os.replace(tmp, SEEN_FILE)
    else:
        with open(SEEN_FILE, "a", encoding="utf-8") as f:
            f.write(json.dumps({"key": key, "ts": int(time.time())},
                               ensure_ascii=False) + "\n")


def try_text_preview(path, size):
    ext = os.path.splitext(path)[1].lower()
    if ext not in TEXT_EXTS or size > TEXT_PREVIEW_MAX_BYTES:
        return ""
    try:
        with open(path, "r", encoding="utf-8", errors="replace") as f:
            return f.read(TEXT_PREVIEW_CHARS)
    except Exception:
        return ""


def process_event(ev):
    kind = (ev.get("kind") or "text").strip().lower()
    if kind == "text":
        return {"action": "passthrough_text", "kind": "text",
                "worker_summary": ""}
    sender = str(ev.get("from_user_id", ""))
    owners = load_owner_ids()
    if not owners or sender not in owners:
        return {"action": "ignore", "reason": "non_owner", "kind": kind,
                "worker_summary": ""}
    key = dedup_key(ev)
    if is_seen(key):
        return {"action": "duplicate", "reason": "already_seen",
                "kind": kind, "dedup_key": key, "worker_summary": ""}
    media_path = ev.get("media_path") or ""
    if not media_path or not os.path.isfile(media_path):
        return {"action": "download_failed",
                "reason": "no_media_path",
                "kind": kind, "dedup_key": key,
                "worker_summary": (
                    "[微信入站媒体] 主人发来一个%s，但本地没有拿到文件"
                    "（media_path 缺失），请告诉主人这次没收到文件，"
                    "让他重发一次。" % kind)}
    size = os.path.getsize(media_path)
    limit = LIMITS_MB.get(kind, 50) * 1024 * 1024
    if size > limit:
        mark_seen(key)
        return {"action": "skipped_too_large",
                "reason": "over_limit",
                "kind": kind, "size_bytes": size,
                "limit_bytes": limit, "dedup_key": key,
                "worker_summary": (
                    "[微信入站媒体] 主人发来一个%s（%s），超过 %s 上限，"
                    "没有自动下载。请如实告诉主人，并问他要不要手动处理。"
                    % (kind, _human(size), _human(limit)))}
    file_name = sanitize_filename(
        ev.get("file_name") or os.path.basename(media_path))
    now = time.localtime()
    day = time.strftime("%Y-%m-%d", now)
    stamp = time.strftime("%H%M%S", now)
    mid = str(ev.get("message_id") or "")
    tag = mid[:8] if mid else key.split(":")[-1][:8]
    dest_dir = os.path.join(INBOX_DIR, day)
    os.makedirs(dest_dir, exist_ok=True)
    dest = os.path.join(dest_dir, "%s_%s_%s" % (stamp, tag, file_name))
    if os.path.abspath(media_path) != os.path.abspath(dest):
        part = dest + ".part"
        shutil.copy2(media_path, part)
        os.replace(part, dest)
    mime = mimetypes.guess_type(dest)[0] or "application/octet-stream"
    preview = try_text_preview(dest, size) if kind == "file" else ""
    transcript = ev.get("text") or "" if kind == "voice" else ""
    mark_seen(key)
    base = {
        "action": "notify_worker", "kind": kind, "file_name": file_name,
        "size_bytes": size, "mime": mime, "local_path": dest,
        "text_preview": preview, "transcript": transcript,
        "voice_duration_ms": ev.get("voice_duration_ms"),
        "dedup_key": key,
    }
    if kind == "image":
        base["worker_summary"] = (
            "[微信入站媒体] 主人发来一张图片：%s（%s），已保存到 %s。"
            "请用视觉工具直接看图，结合上下文回复，不要只回“收到图片”。"
            % (file_name, _human(size), dest))
    elif kind == "file":
        extra = ("内容预览：\n%s" % preview) if preview else (
            "没有自动生成内容预览，需要完整分析时直接读本地路径。")
        base["worker_summary"] = (
            "[微信入站媒体] 主人发来一个文件：%s（%s），已保存到 %s。%s"
            "只读、只分析，不要执行或解压它。"
            % (file_name, _human(size), dest, extra))
    elif kind == "voice":
        if transcript:
            base["worker_summary"] = (
                "[微信入站媒体] 主人发来一段语音（%s），已保存到 %s。"
                "转写结果：%s。请按转写内容回复。"
                % (_human(size), dest, transcript))
        else:
            base["worker_summary"] = (
                "[微信入站媒体] 主人发来一段语音（%s），已保存到 %s。"
                "没有转写文本，请告诉主人语音已存档，让他用文字补充关键要求。"
                % (_human(size), dest))
    elif kind == "video":
        base["worker_summary"] = (
            "[微信入站媒体] 主人发来一个视频：%s（%s），已保存到 %s。"
            "先确认已归档，只有主人明确要求看画面内容时再抽帧分析。"
            % (file_name, _human(size), dest))
    else:
        base["worker_summary"] = (
            "[微信入站媒体] 主人发来一个%s：%s（%s），已保存到 %s。"
            % (kind, file_name, _human(size), dest))
    return base


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--event-json", default=None)
    args = ap.parse_args()
    try:
        raw = args.event_json if args.event_json is not None \
            else sys.stdin.read()
        ev = json.loads(raw)
        if not isinstance(ev, dict):
            raise ValueError("event must be a JSON object")
    except Exception as e:
        print(json.dumps({"action": "error", "reason": "bad_event_json",
                          "error": str(e)}, ensure_ascii=False))
        return 1
    try:
        out = process_event(ev)
    except Exception as e:
        out = {"action": "error", "reason": "internal_error",
               "error": str(e)}
    print(json.dumps(out, ensure_ascii=False))
    return 0


if __name__ == "__main__":
    sys.exit(main())
