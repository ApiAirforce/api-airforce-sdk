"""Synthetic SSE tests for the review client's stream completion and malformed events.

Runs the workflows' own inline stream reader against a loopback server; no relay,
model or network outside this host is contacted.
"""

import ast
import contextlib
import http.server
import io
import json
import re
import sys
import textwrap
import threading
import time
import unittest
import urllib.request
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]
WORKFLOWS = tuple(p for p in (ROOT / ".github" / "workflows" / "review.yml",
                              ROOT / ".github" / "workflows" / "review-push.yml") if p.exists())
REPORT = {"verdict": "lgtm", "findings": []}
PAYLOAD = {"model": "synthetic-model", "reasoning_effort": "high", "messages": [], "stream": True}


def stream_namespace(path, base):
    """Exec every top-level def/class of the embedded script that holds the stream reader."""
    source = path.read_text(encoding="utf-8")
    for match in re.finditer(r"python3 - <<'PYEOF'\r?\n(.*?)\r?\n\s+PYEOF", source, re.S):
        body = textwrap.dedent(match.group(1))
        if re.search(r"^def (_stream_call|_stroemen)\(payload\):", body, re.M):
            break
    else:
        raise AssertionError(f"stream reader not found in {path}")
    nodes = [n for n in ast.parse(body, filename=str(path)).body
             if isinstance(n, (ast.FunctionDef, ast.ClassDef))]
    ns = {"json": json, "re": re, "sys": sys, "time": time, "urllib": urllib,
          "BASE": base, "KEY": "synthetic-key"}
    for node in nodes:
        # Definitions whose defaults or decorators need runtime state the
        # stream reader does not use are skipped; the reader's own helpers load.
        with contextlib.suppress(Exception):
            exec(compile(ast.Module([node], type_ignores=[]), str(path), "exec"), ns)
    if "_stream_call" in ns:
        return ns["_stream_call"], ns["_StreamUnusable"]
    return ns["_stroemen"], ns["_StromUnbrauchbar"]


class LoopbackRelay:
    """Answers each POST with one canned text/event-stream body."""

    def __init__(self, events):
        body = "".join(f"data: {e}\n\n" for e in events).encode()
        self.requests = []
        relay = self

        class Handler(http.server.BaseHTTPRequestHandler):
            def do_POST(self):
                relay.requests.append(self.rfile.read(int(self.headers.get("Content-Length") or 0)))
                self.send_response(200)
                self.send_header("Content-Type", "text/event-stream")
                self.send_header("Content-Length", str(len(body)))
                self.end_headers()
                self.wfile.write(body)

            def log_message(self, *args):
                pass

        self.server = http.server.ThreadingHTTPServer(("127.0.0.1", 0), Handler)
        self.base = f"http://127.0.0.1:{self.server.server_address[1]}"

    def __enter__(self):
        threading.Thread(target=self.server.serve_forever, daemon=True).start()
        return self

    def __exit__(self, *exc):
        self.server.shutdown()
        self.server.server_close()


class ReviewerStreamCompletionTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.opener = urllib.request._opener
        urllib.request.install_opener(urllib.request.build_opener(urllib.request.ProxyHandler({})))

    @classmethod
    def tearDownClass(cls):
        urllib.request._opener = cls.opener

    def run_stream(self, path, events):
        with LoopbackRelay(events) as relay:
            stream, unusable = stream_namespace(path, relay.base)
            with contextlib.redirect_stderr(io.StringIO()):
                try:
                    return stream(dict(PAYLOAD)), None, relay
                except unusable as exc:
                    return None, exc, relay

    def test_workflows_present(self):
        self.assertTrue(WORKFLOWS)

    def test_complete_stream_with_done_succeeds(self):
        chunk = {"choices": [{"delta": {"content": json.dumps(REPORT)}, "finish_reason": "stop"}],
                 "usage": {"total_tokens": 42}}
        for path in WORKFLOWS:
            with self.subTest(workflow=path.name):
                result, exc, relay = self.run_stream(path, [json.dumps(chunk), "[DONE]"])
                self.assertIsNone(exc)
                self.assertEqual(json.dumps(REPORT), result["choices"][0]["message"]["content"])
                self.assertEqual({"total_tokens": 42}, result["usage"])
                self.assertEqual(1, len(relay.requests))

    def test_finish_reason_stop_without_done_succeeds(self):
        text = json.dumps(REPORT)
        one = {"choices": [{"delta": {"content": text[:15]}}]}
        two = {"choices": [{"delta": {"content": text[15:]}, "finish_reason": "stop"}],
               "usage": {"total_tokens": 55}}
        for path in WORKFLOWS:
            with self.subTest(workflow=path.name):
                result, exc, relay = self.run_stream(path, [json.dumps(one), json.dumps(two)])
                self.assertIsNone(exc)
                self.assertEqual(text, result["choices"][0]["message"]["content"])
                self.assertEqual({"total_tokens": 55}, result["usage"])
                self.assertEqual(1, len(relay.requests))

    def test_truncated_stream_without_finish_reason_fails_closed(self):
        partial = {"choices": [{"delta": {"content": '{"verdict": "lgtm"'}}]}
        for path in WORKFLOWS:
            with self.subTest(workflow=path.name):
                _, exc, _ = self.run_stream(path, [json.dumps(partial)])
                self.assertIsNotNone(exc)
                self.assertIn("[DONE]", str(exc))

    def test_non_stop_finish_reason_fails_closed_even_with_later_stop_or_done(self):
        length = {"choices": [{"delta": {"content": json.dumps(REPORT)}, "finish_reason": "length"}]}
        stop = {"choices": [{"delta": {}, "finish_reason": "stop"}]}
        cases = (("length_only", [json.dumps(length)]),
                 ("length_then_done", [json.dumps(length), "[DONE]"]),
                 ("length_then_stop_and_done", [json.dumps(length), json.dumps(stop), "[DONE]"]))
        for path in WORKFLOWS:
            for label, events in cases:
                with self.subTest(workflow=path.name, case=label):
                    _, exc, _ = self.run_stream(path, events)
                    self.assertIsNotNone(exc)
                    self.assertIn("length", str(exc))

    def test_all_malformed_stream_reports_broken_count_and_raw_sample(self):
        raw = ["not-json-first-event", "{truncated-json-second"]
        for path in WORKFLOWS:
            with self.subTest(workflow=path.name):
                _, exc, _ = self.run_stream(path, raw)
                self.assertIsNotNone(exc)
                message = str(exc)
                self.assertRegex(message, r"^2 (unlesbare Ereignisse|unreadable events)")
                self.assertIn("not-json-first-event", message)
                self.assertIn("{truncated-json-second", message)

    def test_mixed_valid_and_malformed_stream_fails_closed_with_sample(self):
        valid = {"choices": [{"delta": {"content": json.dumps(REPORT)}, "finish_reason": "stop"}]}
        for path in WORKFLOWS:
            with self.subTest(workflow=path.name):
                _, exc, _ = self.run_stream(path, [json.dumps(valid), "broken-mid-stream", "[DONE]"])
                self.assertIsNotNone(exc)
                self.assertRegex(str(exc), r"^1 (unlesbare Ereignisse|unreadable events)")
                self.assertIn("broken-mid-stream", str(exc))


if __name__ == "__main__":
    unittest.main()
