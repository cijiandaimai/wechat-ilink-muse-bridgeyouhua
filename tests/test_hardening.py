#!/usr/bin/env python3
"""Offline tests for the 2026-12-12 hardening fork.

Covers: failure classification, context_token freshness, media
throttle + upload backoff, long-text segmentation, delivery
tri-state, QR realtime metadata, structured audit fields.
All network is mocked; nothing touches a real WeChat account.

Run: python3 -m unittest tests.test_hardening -v
"""
import contextlib
import io
import json
import os
import sys
import tempfile
import time
import unittest
import urllib.error
from unittest import mock

sys.path.insert(0, os.path.join(os.path.dirname(os.path.abspath(__file__)), ".."))
DATA_DIR = tempfile.mkdtemp(prefix="ilink-test-hardening-")
os.environ["ILINK_DATA_DIR"] = DATA_DIR
import ilink  # noqa: E402


def http_error(step, status):
    return ilink.IlinkHTTPError(step, status, "boom", "body-snippet")


class ClassifyTest(unittest.TestCase):
    def test_cdn_5xx(self):
        self.assertEqual(
            ilink.classify_send_failure(exc=http_error("cdn_upload", 500)),
            "cdn_5xx")

    def test_api_5xx_is_app_error(self):
        self.assertEqual(
            ilink.classify_send_failure(
                exc=http_error("ilink/bot/sendmessage", 503)),
            "app_error")

    def test_prepare_failed_data(self):
        self.assertEqual(
            ilink.classify_send_failure(
                data={"code": 0, "ret": -2, "errmsg": "prepare failed"}),
            "prepare_failed")

    def test_token_expired(self):
        self.assertEqual(
            ilink.classify_send_failure(data={"code": -14}),
            "token_expired")

    def test_network(self):
        self.assertEqual(
            ilink.classify_send_failure(
                exc=urllib.error.URLError("down")),
            "network")

    def test_crypto_missing(self):
        self.assertEqual(
            ilink.classify_send_failure(
                exc=ilink.CryptographyMissing("x")),
            "crypto_missing")

    def test_audit_fields(self):
        f = ilink._failure_audit_fields(exc=http_error("cdn_upload", 500))
        self.assertEqual(f, {"failure_class": "cdn_5xx",
                             "step": "cdn_upload", "status": 500})


class ContextFreshnessTest(unittest.TestCase):
    def contacts(self, age):
        return {"u1": {"context_token": "ctx",
                       "updated_at": int(time.time()) - age}}

    def test_fresh_aging_stale_missing(self):
        self.assertEqual(
            ilink.context_token_state("u1", self.contacts(60)), "fresh")
        self.assertEqual(
            ilink.context_token_state("u1", self.contacts(700)), "aging")
        self.assertEqual(
            ilink.context_token_state("u1", self.contacts(900)), "stale")
        self.assertEqual(ilink.context_token_state("nobody", {}), "missing")

    def test_proactive_stale_skips_ctx_attempt(self):
        contacts = self.contacts(3600)
        calls = []

        def fake_raw(to, ctx, text, token, client_id=None):
            calls.append(ctx)
            return {"code": 0, "message_id": "m1"}

        with mock.patch.object(ilink, "load_session",
                               return_value={"bot_token": "t"}), \
             mock.patch.object(ilink, "load_contacts",
                               return_value=contacts), \
             mock.patch.object(ilink, "_send_raw", fake_raw), \
             mock.patch.object(ilink, "_quote_cache_upsert"), \
             mock.patch.object(ilink, "_record_delivery_pending"), \
             mock.patch.object(ilink, "_clear_token_stale"):
            out = io.StringIO()
            with contextlib.redirect_stdout(out):
                rc = ilink.cmd_proactive("u1", "hello")
        self.assertEqual(rc, 0)
        self.assertEqual(calls, [None])  # tokenless only, no doomed ctx try
        self.assertIn("CTX_STALE", out.getvalue())
        self.assertIn("PROACTIVE_OK", out.getvalue())


class ThrottleBackoffTest(unittest.TestCase):
    def test_throttle_waits(self):
        with tempfile.TemporaryDirectory() as d:
            path = os.path.join(d, "throttle.json")
            with open(path, "w") as f:
                json.dump({"last_media_send_at": 1000.0}, f)
            slept = []
            with mock.patch.object(ilink, "MEDIA_THROTTLE_FILE", path), \
                 mock.patch.object(ilink, "MEDIA_MIN_INTERVAL_SECONDS", 3.0):
                waited = ilink._media_throttle_wait(
                    now=1001.0, sleep=slept.append)
            self.assertEqual(slept, [2.0])
            self.assertEqual(waited, 2.0)

    def test_upload_backoff_retries_cdn_5xx_then_ok(self):
        attempts = {"n": 0}

        def flaky(to, data, media_type, token):
            attempts["n"] += 1
            if attempts["n"] < 3:
                raise http_error("cdn_upload", 500)
            return {"media": {}, "md5": "x", "rawsize": 1, "cipher_size": 2}

        slept = []
        with mock.patch.object(ilink, "_upload_media", flaky), \
             mock.patch.object(ilink, "_media_throttle_wait",
                               return_value=0):
            up = ilink._upload_media_with_backoff(
                "u1", b"x", 2, "t", sleep=slept.append)
        self.assertEqual(attempts["n"], 3)
        self.assertEqual(slept, [5, 15])
        self.assertEqual(up["md5"], "x")

    def test_upload_no_retry_on_app_error(self):
        def bad(to, data, media_type, token):
            raise http_error("ilink/bot/getuploadurl", 400)

        with mock.patch.object(ilink, "_upload_media", bad), \
             mock.patch.object(ilink, "_media_throttle_wait",
                               return_value=0):
            with self.assertRaises(ilink.IlinkHTTPError):
                ilink._upload_media_with_backoff(
                    "u1", b"x", 2, "t", sleep=lambda s: None)


class SegmentTest(unittest.TestCase):
    def test_short_text_single_segment(self):
        self.assertEqual(ilink.segment_text("hello", 1500), ["hello"])

    def test_long_text_segments_bounded(self):
        text = "第一段内容。" * 200 + "\n\n" + "第二段内容。" * 200
        segs = ilink.segment_text(text, 1500)
        self.assertGreater(len(segs), 1)
        self.assertTrue(all(len(s) <= 1500 for s in segs))
        self.assertIn("第一段", segs[0])

    def test_segmented_stops_at_failure(self):
        sent = []

        def send_one(seg, key):
            sent.append(key)
            return 0 if len(sent) < 2 else 1

        with mock.patch.object(ilink, "SEGMENT_MAX_CHARS", 10), \
             mock.patch.object(ilink, "SEGMENT_INTERVAL_SECONDS", 0):
            out = io.StringIO()
            with contextlib.redirect_stdout(out):
                rc, done, total = ilink._send_segmented(
                    send_one, "x" * 35, key="k", sleep=lambda s: None)
        self.assertEqual(rc, 1)
        self.assertEqual(done, 1)
        self.assertEqual(sent, ["k-seg1", "k-seg2"])
        self.assertIn("SEGMENT_FAILED:2/", out.getvalue())


class DeliveryTriStateTest(unittest.TestCase):
    def test_status_states(self):
        now = int(time.time())
        pending = {
            "m-new": {"to": "u1", "client_id": "c1", "at": now,
                      "kind": "text"},
            "m-old": {"to": "u1", "client_id": "c2", "at": now - 3600,
                      "kind": "media"},
        }
        with mock.patch.object(ilink, "_load_delivery_pending",
                               return_value=pending), \
             mock.patch.object(ilink, "SEND_AUDIT_FILE",
                               os.path.join(DATA_DIR, "nope.jsonl")):
            out = io.StringIO()
            with contextlib.redirect_stdout(out):
                rc = ilink.cmd_delivery_status()
        self.assertEqual(rc, 0)
        rows = {r["message_id"]: r["state"]
                for r in json.loads(out.getvalue())["delivery"]}
        self.assertEqual(rows["m-new"], "server_ok_pending_echo")
        self.assertEqual(rows["m-old"], "unknown_no_echo")


class QrRealtimeTest(unittest.TestCase):
    def test_qr_metadata_and_timestamped_file(self):
        import base64
        data = {"qrcode": "abc123",
                "qrcode_img_content": "data:image/png;base64,"
                + base64.b64encode(b"\x89PNG").decode()}
        out = io.StringIO()
        with contextlib.redirect_stdout(out):
            ilink._print_qrcode(data)
        text = out.getvalue()
        self.assertIn("QR_CODE:abc123", text)
        self.assertIn("QR_FETCHED_AT:", text)
        self.assertIn("QR_VALID_HINT_SEC:120", text)
        self.assertRegex(text, r"QR_IMAGE:.*qrcode-\d+\.png")


class AuditStructuredTest(unittest.TestCase):
    def test_audit_carries_failure_fields(self):
        path = os.path.join(DATA_DIR, "audit-test.jsonl")
        with mock.patch.object(ilink, "SEND_AUDIT_FILE", path):
            ilink._audit_send("media", "u1", "c1", "exception",
                              error="x", failure_class="cdn_5xx",
                              step="cdn_upload", status=500)
        with open(path) as f:
            entry = json.loads(f.readline())
        self.assertEqual(entry["failure_class"], "cdn_5xx")
        self.assertEqual(entry["step"], "cdn_upload")
        self.assertEqual(entry["status"], 500)


if __name__ == "__main__":
    unittest.main()
