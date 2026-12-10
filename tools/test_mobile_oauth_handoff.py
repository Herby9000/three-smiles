#!/usr/bin/env python3
"""Offline tests for the temporary mobile OAuth handoff helper."""

import io
import json
import os
from pathlib import Path
import stat
import sys
import tempfile
import threading
import unittest
from urllib.error import HTTPError
from urllib.parse import urlencode
from urllib.request import Request, urlopen

sys.path.insert(0, str(Path(__file__).resolve().parent))
import mobile_oauth_handoff as handoff

tempfile.tempdir = str(Path(__file__).resolve().parent)


class FakeCredentials:
    granted_scopes = [handoff.GMAIL_READONLY]

    def to_json(self):
        return json.dumps({"type": "authorized_user", "refresh_token": "not-a-live-token"})


class FakeFlow:
    def __init__(self):
        self.redirect_uri = None
        self.credentials = FakeCredentials()
        self.fetches = []

    def authorization_url(self, **kwargs):
        self.authorization_options = kwargs
        return "https://accounts.google.test/auth?opaque=provider-value", "expected-state"

    def fetch_token(self, *, authorization_response):
        self.fetches.append(authorization_response)


class FakeResponse:
    def __init__(self, payload, status_code=200):
        self._payload = payload
        self.status_code = status_code

    def json(self):
        return self._payload


class FakeAuthorizedSession:
    def __init__(self, email="operator@example.test"):
        self.email = email
        self.calls = []

    def get(self, url, **kwargs):
        self.calls.append((url, kwargs))
        if url.endswith("/profile"):
            return FakeResponse({"emailAddress": self.email})
        return FakeResponse({"messages": [{"id": "bounded-message"}], "resultSizeEstimate": 1})


class SessionTests(unittest.TestCase):
    def make_session(self, directory, **overrides):
        flow = overrides.pop("flow", FakeFlow())
        api = overrides.pop("api", FakeAuthorizedSession())
        expires_at = overrides.pop("expires_at", 1_600.0)
        session = handoff.HandoffSession(
            flow=flow,
            expected_email="operator@example.test",
            output_path=Path(directory) / "token.json",
            public_port=8765,
            redirect_port=49123,
            capability="capability-value",
            csrf_nonce="csrf-value",
            now=lambda: 1_000.0,
            expires_at=expires_at,
            authorized_session_factory=lambda credentials: api,
            **overrides,
        )
        session.prepare_authorization()
        return session, flow, api

    def test_prepares_exact_scope_pkce_flow_and_random_loopback_redirect(self):
        with tempfile.TemporaryDirectory() as directory:
            session, flow, _ = self.make_session(directory)
            self.assertEqual(flow.redirect_uri, "http://127.0.0.1:49123/oauth2/callback/capability-value")
            self.assertEqual(session.state, "expected-state")
            self.assertEqual(flow.authorization_options, {
                "access_type": "offline",
                "prompt": "consent",
                "include_granted_scopes": "false",
            })

    def test_accepts_one_exact_callback_and_writes_private_token_atomically(self):
        with tempfile.TemporaryDirectory() as directory:
            output = Path(directory) / "token.json"
            output.write_text("old", encoding="utf-8")
            os.chmod(output, 0o644)
            session, flow, api = self.make_session(directory)
            callback = (
                "http://127.0.0.1:49123/oauth2/callback/capability-value"
                "?state=expected-state&code=one-code&scope=ignored-provider-metadata"
            )
            session.submit("csrf-value", callback)

            self.assertTrue(session.consumed)
            self.assertEqual(flow.fetches, [callback])
            self.assertEqual(json.loads(output.read_text(encoding="utf-8"))["type"], "authorized_user")
            self.assertEqual(stat.S_IMODE(output.stat().st_mode), 0o600)
            self.assertEqual(len(api.calls), 2)
            self.assertEqual(api.calls[0][0], handoff.GMAIL_PROFILE_URL)
            self.assertEqual(api.calls[1][0], handoff.GMAIL_MESSAGES_URL)
            self.assertEqual(api.calls[1][1]["params"]["maxResults"], 1)
            self.assertNotIn("q", api.calls[1][1]["params"])
            self.assertEqual(list(Path(directory).glob(".token.json.*")), [])

            with self.assertRaises(handoff.HandoffError):
                session.submit("csrf-value", callback)

    def test_rejects_bad_csrf_url_shape_duplicates_expiry_scope_and_identity(self):
        base = "http://127.0.0.1:49123/oauth2/callback/capability-value"
        cases = [
            ("wrong-csrf", f"{base}?state=expected-state&code=x", {}),
            ("csrf-value", f"https://127.0.0.1:49123/oauth2/callback/capability-value?state=expected-state&code=x", {}),
            ("csrf-value", f"{base}?state=expected-state&state=expected-state&code=x", {}),
            ("csrf-value", f"{base}?state=expected-state&code=x&code=y", {}),
            ("csrf-value", f"{base}?state=wrong&code=x", {}),
            ("csrf-value", f"{base}?state=expected-state&code=x#fragment", {}),
            ("csrf-value", f"{base}?state=expected-state&code=x", {"expires_at": 999.0}),
        ]
        for csrf, callback, options in cases:
            with self.subTest(callback=callback, options=options), tempfile.TemporaryDirectory() as directory:
                session, flow, api = self.make_session(directory, **options)
                with self.assertRaises(handoff.HandoffError):
                    session.submit(csrf, callback)
                self.assertTrue(session.consumed)
                self.assertEqual(flow.fetches, [])
                self.assertEqual(api.calls, [])
                self.assertFalse((Path(directory) / "token.json").exists())

        with tempfile.TemporaryDirectory() as directory:
            flow = FakeFlow()
            flow.credentials.granted_scopes = [handoff.GMAIL_READONLY, "https://www.googleapis.com/auth/gmail.send"]
            session, _, _ = self.make_session(directory, flow=flow)
            with self.assertRaises(handoff.HandoffError):
                session.submit("csrf-value", f"{base}?state=expected-state&code=x")
            self.assertFalse((Path(directory) / "token.json").exists())

        with tempfile.TemporaryDirectory() as directory:
            session, _, _ = self.make_session(directory, api=FakeAuthorizedSession("other@example.test"))
            with self.assertRaises(handoff.HandoffError):
                session.submit("csrf-value", f"{base}?state=expected-state&code=x")
            self.assertFalse((Path(directory) / "token.json").exists())


class HttpTests(unittest.TestCase):
    def start_server(self, directory):
        session = handoff.HandoffSession(
            flow=FakeFlow(),
            expected_email="operator@example.test",
            output_path=Path(directory) / "token.json",
            public_port=0,
            redirect_port=49123,
            capability="http-capability",
            csrf_nonce="http-csrf",
            now=lambda: 1_000.0,
            expires_at=1_600.0,
            authorized_session_factory=lambda credentials: FakeAuthorizedSession(),
        )
        session.prepare_authorization()
        server = handoff.create_server(session, port=0)
        thread = threading.Thread(target=server.serve_forever, daemon=True)
        thread.start()
        return session, server, thread, f"http://127.0.0.1:{server.server_port}"

    def test_capability_get_has_private_form_generic_headers_and_no_external_assets(self):
        with tempfile.TemporaryDirectory() as directory:
            _, server, thread, base = self.start_server(directory)
            try:
                with urlopen(f"{base}/start/http-capability") as response:
                    body = response.read().decode()
                    self.assertIn("no-store", response.headers["Cache-Control"])
                    self.assertEqual(response.headers["Referrer-Policy"], "no-referrer")
                    self.assertIn("frame-ancestors 'none'", response.headers["Content-Security-Policy"])
                    self.assertEqual(response.headers["X-Frame-Options"], "DENY")
                self.assertIn("https://accounts.google.test/auth?opaque=provider-value", body)
                self.assertIn('name="csrf" value="http-csrf"', body)
                self.assertNotIn("<script", body)
                self.assertNotIn("src=", body)

                with self.assertRaises(HTTPError) as error:
                    urlopen(f"{base}/start/not-the-capability")
                self.assertEqual(error.exception.code, 404)
                self.assertNotIn("not-the-capability", error.exception.read().decode())
            finally:
                server.shutdown()
                server.server_close()
                thread.join(timeout=2)

    def test_post_is_bounded_consumed_once_and_pages_do_not_leak_submitted_values(self):
        with tempfile.TemporaryDirectory() as directory:
            session, server, thread, base = self.start_server(directory)
            callback = (
                "http://127.0.0.1:49123/oauth2/callback/http-capability"
                "?state=expected-state&code=secret-code"
            )
            body = urlencode({"csrf": "http-csrf", "redirect_url": callback}).encode()
            request = Request(
                f"{base}/start/http-capability",
                data=body,
                headers={"Content-Type": "application/x-www-form-urlencoded"},
                method="POST",
            )
            with urlopen(request) as response:
                page = response.read().decode()
            self.assertEqual(response.status, 200)
            self.assertNotIn("secret-code", page)
            self.assertNotIn("expected-state", page)
            thread.join(timeout=2)
            self.assertTrue(session.consumed)
            self.assertFalse(thread.is_alive())
            server.server_close()

        with tempfile.TemporaryDirectory() as directory:
            _, server, thread, base = self.start_server(directory)
            oversized = b"x" * (handoff.MAX_POST_BYTES + 1)
            request = Request(
                f"{base}/start/http-capability",
                data=oversized,
                headers={"Content-Type": "application/x-www-form-urlencoded"},
                method="POST",
            )
            with self.assertRaises(HTTPError) as error:
                urlopen(request)
            page = error.exception.read().decode()
            self.assertEqual(error.exception.code, 400)
            self.assertNotIn("x" * 100, page)
            thread.join(timeout=2)
            self.assertFalse(thread.is_alive())
            server.server_close()

    def test_http_server_suppresses_request_logging(self):
        with tempfile.TemporaryDirectory() as directory:
            _, server, thread, base = self.start_server(directory)
            captured = io.StringIO()
            old_stderr = sys.stderr
            try:
                sys.stderr = captured
                with self.assertRaises(HTTPError):
                    urlopen(f"{base}/missing?code=must-not-log")
            finally:
                sys.stderr = old_stderr
                server.shutdown()
                server.server_close()
                thread.join(timeout=2)
            self.assertEqual(captured.getvalue(), "")


if __name__ == "__main__":
    unittest.main()
