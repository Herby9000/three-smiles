#!/usr/bin/env python3
"""Temporary loopback OAuth handoff for an operator using a mobile browser.

This helper is intentionally standalone from the Three Smiles server. It binds only
127.0.0.1 and expects an operator-managed ephemeral HTTPS tunnel to forward to it.
"""

from __future__ import annotations

import argparse
from dataclasses import dataclass
from html import escape
import hmac
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
import json
import os
from pathlib import Path
import secrets
import socket
import stat
import tempfile
import threading
import time
from typing import Callable, Protocol
from urllib.parse import parse_qs, urlsplit

GMAIL_READONLY = "https://www.googleapis.com/auth/gmail.readonly"
GMAIL_PROFILE_URL = "https://gmail.googleapis.com/gmail/v1/users/me/profile"
GMAIL_MESSAGES_URL = "https://gmail.googleapis.com/gmail/v1/users/me/messages"
MAX_POST_BYTES = 16 * 1024
MAX_CALLBACK_BYTES = 12 * 1024
LIFETIME_SECONDS = 10 * 60

SECURITY_HEADERS = {
    "Cache-Control": "no-store, max-age=0",
    "Pragma": "no-cache",
    "Referrer-Policy": "no-referrer",
    "Content-Security-Policy": (
        "default-src 'none'; style-src 'unsafe-inline'; base-uri 'none'; "
        "form-action 'self'; frame-ancestors 'none'"
    ),
    "X-Content-Type-Options": "nosniff",
    "X-Frame-Options": "DENY",
}


class HandoffError(Exception):
    """A deliberately detail-free error safe to convert to a generic page."""


class OAuthFlow(Protocol):
    redirect_uri: str
    credentials: object

    def authorization_url(self, **kwargs: str) -> tuple[str, str]: ...

    def fetch_token(self, *, authorization_response: str) -> None: ...


class ApiSession(Protocol):
    def get(self, url: str, **kwargs: object) -> object: ...


@dataclass
class HandoffSession:
    flow: OAuthFlow
    expected_email: str
    output_path: Path
    public_port: int
    redirect_port: int
    capability: str
    csrf_nonce: str
    now: Callable[[], float]
    expires_at: float
    authorized_session_factory: Callable[[object], ApiSession]
    callback_nonce: str | None = None
    authorization_url: str | None = None
    state: str | None = None
    consumed: bool = False

    @property
    def capability_path(self) -> str:
        return f"/start/{self.capability}"

    @property
    def callback_path(self) -> str:
        return f"/oauth2/callback/{self.callback_nonce or self.capability}"

    @property
    def redirect_uri(self) -> str:
        return f"http://127.0.0.1:{self.redirect_port}{self.callback_path}"

    def prepare_authorization(self) -> None:
        self.flow.redirect_uri = self.redirect_uri
        authorization_url, state = self.flow.authorization_url(
            access_type="offline",
            prompt="consent",
            include_granted_scopes="false",
        )
        self.authorization_url = authorization_url
        self.state = state

    def consume(self) -> None:
        if self.consumed:
            raise HandoffError()
        self.consumed = True

    def submit(self, csrf_nonce: str, callback_url: str) -> None:
        self.consume()
        if self.now() >= self.expires_at:
            raise HandoffError()
        if not hmac.compare_digest(csrf_nonce, self.csrf_nonce):
            raise HandoffError()
        self._validate_callback(callback_url)

        try:
            self.flow.fetch_token(authorization_response=callback_url)
            credentials = self.flow.credentials
            granted_scopes = getattr(credentials, "granted_scopes", None)
            if set(granted_scopes or ()) != {GMAIL_READONLY}:
                raise HandoffError()

            api = self.authorized_session_factory(credentials)
            profile = api.get(GMAIL_PROFILE_URL, timeout=15)
            if getattr(profile, "status_code", 0) != 200:
                raise HandoffError()
            profile_data = profile.json()
            profile_email = profile_data.get("emailAddress") if isinstance(profile_data, dict) else None
            if not isinstance(profile_email, str) or not hmac.compare_digest(profile_email, self.expected_email):
                raise HandoffError()

            bounded = api.get(
                GMAIL_MESSAGES_URL,
                params={
                    "maxResults": 1,
                    "includeSpamTrash": "false",
                    "fields": "resultSizeEstimate,messages(id,threadId),nextPageToken",
                },
                timeout=15,
            )
            if getattr(bounded, "status_code", 0) != 200:
                raise HandoffError()
            bounded.json()
            self._atomic_private_write(credentials.to_json())
        except HandoffError:
            raise
        except Exception as error:
            raise HandoffError() from error

    def _validate_callback(self, callback_url: str) -> None:
        if not callback_url or len(callback_url.encode("utf-8")) > MAX_CALLBACK_BYTES:
            raise HandoffError()
        try:
            parsed = urlsplit(callback_url)
            port = parsed.port
        except (TypeError, ValueError):
            raise HandoffError() from None
        if (
            parsed.scheme != "http"
            or parsed.hostname != "127.0.0.1"
            or parsed.username is not None
            or parsed.password is not None
            or port != self.redirect_port
            or parsed.path != self.callback_path
            or parsed.fragment
        ):
            raise HandoffError()
        try:
            query = parse_qs(parsed.query, keep_blank_values=True, strict_parsing=True)
        except ValueError:
            raise HandoffError() from None
        if any(len(values) != 1 for values in query.values()):
            raise HandoffError()
        codes = query.get("code", [])
        states = query.get("state", [])
        if len(codes) != 1 or not codes[0] or len(states) != 1 or self.state is None:
            raise HandoffError()
        if len(codes[0]) > 4096 or not hmac.compare_digest(states[0], self.state):
            raise HandoffError()

    def _atomic_private_write(self, serialized: str) -> None:
        output = self.output_path.expanduser().resolve(strict=False)
        parent = output.parent
        if not parent.is_dir():
            raise HandoffError()
        fd = -1
        temporary = ""
        try:
            fd, temporary = tempfile.mkstemp(prefix=f".{output.name}.", dir=parent)
            os.fchmod(fd, stat.S_IRUSR | stat.S_IWUSR)
            with os.fdopen(fd, "w", encoding="utf-8") as stream:
                fd = -1
                stream.write(serialized)
                stream.write("\n")
                stream.flush()
                os.fsync(stream.fileno())
            os.replace(temporary, output)
            temporary = ""
            os.chmod(output, stat.S_IRUSR | stat.S_IWUSR)
            directory_fd = os.open(parent, os.O_RDONLY)
            try:
                os.fsync(directory_fd)
            finally:
                os.close(directory_fd)
        finally:
            if fd >= 0:
                os.close(fd)
            if temporary:
                try:
                    os.unlink(temporary)
                except FileNotFoundError:
                    pass


def _page(title: str, content: str) -> bytes:
    return (
        "<!doctype html><html lang=en><meta charset=utf-8>"
        f"<meta name=viewport content=\"width=device-width,initial-scale=1\"><title>{escape(title)}</title>"
        "<style>body{font:16px system-ui;max-width:42rem;margin:3rem auto;padding:0 1rem}"
        "input{box-sizing:border-box;width:100%;padding:.7rem;margin:.5rem 0 1rem}"
        "button,a{font:inherit}button{padding:.7rem 1rem}</style>"
        f"<main><h1>{escape(title)}</h1>{content}</main></html>"
    ).encode("utf-8")


def _form_page(session: HandoffSession) -> bytes:
    authorization_url = escape(session.authorization_url or "", quote=True)
    action = escape(session.capability_path, quote=True)
    csrf = escape(session.csrf_nonce, quote=True)
    return _page(
        "Temporary authorization",
        "<p>Open the provider authorization page. After the loopback page fails to load, "
        "copy its complete address and submit it below.</p>"
        f'<p><a href="{authorization_url}" rel="noreferrer noopener">Open authorization page</a></p>'
        f'<form method="post" action="{action}" autocomplete="off">'
        f'<input type="hidden" name="csrf" value="{csrf}">'
        '<label>Failed loopback address<input name="redirect_url" type="url" required spellcheck="false"></label>'
        "<button type=submit>Complete authorization</button></form>",
    )


def create_server(session: HandoffSession, *, port: int) -> ThreadingHTTPServer:
    class Handler(BaseHTTPRequestHandler):
        server_version = "TemporaryHandoff"
        sys_version = ""

        def log_message(self, format: str, *args: object) -> None:
            return

        def _send(self, status: int, body: bytes) -> None:
            self.send_response(status)
            for name, value in SECURITY_HEADERS.items():
                self.send_header(name, value)
            self.send_header("Content-Type", "text/html; charset=utf-8")
            self.send_header("Content-Length", str(len(body)))
            self.send_header("Connection", "close")
            self.end_headers()
            self.wfile.write(body)

        def do_GET(self) -> None:
            if self.path == session.capability_path and not session.consumed and session.now() < session.expires_at:
                self._send(200, _form_page(session))
            else:
                self._send(404, _page("Unavailable", "<p>This page is unavailable.</p>"))

        def do_POST(self) -> None:
            if self.path != session.capability_path or session.consumed:
                self._send(404, _page("Unavailable", "<p>This page is unavailable.</p>"))
                return
            status = 400
            title = "Unable to complete"
            message = "<p>Authorization could not be completed. Close this page.</p>"
            try:
                content_type = self.headers.get("Content-Type", "").split(";", 1)[0].strip().lower()
                raw_length = self.headers.get("Content-Length")
                if content_type != "application/x-www-form-urlencoded" or raw_length is None:
                    session.consume()
                    raise HandoffError()
                try:
                    length = int(raw_length)
                except ValueError:
                    session.consume()
                    raise HandoffError() from None
                if length < 0 or length > MAX_POST_BYTES:
                    session.consume()
                    raise HandoffError()
                body = self.rfile.read(length)
                if len(body) != length:
                    session.consume()
                    raise HandoffError()
                try:
                    fields = parse_qs(body.decode("utf-8"), keep_blank_values=True, strict_parsing=True)
                except (UnicodeDecodeError, ValueError):
                    session.consume()
                    raise HandoffError() from None
                if set(fields) != {"csrf", "redirect_url"} or any(len(values) != 1 for values in fields.values()):
                    session.consume()
                    raise HandoffError()
                session.submit(fields["csrf"][0], fields["redirect_url"][0])
                status = 200
                title = "Authorization complete"
                message = "<p>Authorization is complete. Close this page.</p>"
            except HandoffError:
                pass
            finally:
                self._send(status, _page(title, message))
                threading.Thread(target=self.server.shutdown, daemon=True).start()

    server = ThreadingHTTPServer(("127.0.0.1", port), Handler)
    server.daemon_threads = True
    return server


def _random_unused_loopback_port() -> int:
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as listener:
        listener.bind(("127.0.0.1", 0))
        return int(listener.getsockname()[1])


def _installed_client_file(path: Path) -> None:
    try:
        payload = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, UnicodeDecodeError, json.JSONDecodeError) as error:
        raise HandoffError() from error
    installed = payload.get("installed") if isinstance(payload, dict) else None
    if not isinstance(installed, dict) or not installed.get("client_id") or not installed.get("client_secret"):
        raise HandoffError()


def _arguments() -> argparse.Namespace:
    parser = argparse.ArgumentParser(description="Run one temporary mobile OAuth loopback handoff.")
    parser.add_argument("--client-secrets", required=True, type=Path, help="existing Google installed-client JSON")
    parser.add_argument("--expected-email", required=True, help="exact Gmail profile email to accept")
    parser.add_argument("--output", required=True, type=Path, help="authorized-user token destination")
    parser.add_argument("--port", required=True, type=int, choices=range(1, 65536), metavar="PORT", help="loopback port targeted by the operator's HTTPS tunnel")
    return parser.parse_args()


def main() -> int:
    args = _arguments()
    try:
        _installed_client_file(args.client_secrets)
        from google_auth_oauthlib.flow import Flow
        from google.auth.transport.requests import AuthorizedSession

        flow = Flow.from_client_secrets_file(
            str(args.client_secrets),
            scopes=[GMAIL_READONLY],
            autogenerate_code_verifier=True,
        )
        now = time.monotonic
        started = now()
        session = HandoffSession(
            flow=flow,
            expected_email=args.expected_email,
            output_path=args.output,
            public_port=args.port,
            redirect_port=_random_unused_loopback_port(),
            capability=secrets.token_urlsafe(32),
            callback_nonce=secrets.token_urlsafe(24),
            csrf_nonce=secrets.token_urlsafe(32),
            now=now,
            expires_at=started + LIFETIME_SECONDS,
            authorized_session_factory=AuthorizedSession,
        )
        session.prepare_authorization()
        server = create_server(session, port=args.port)
    except Exception:
        return 1

    timer = threading.Timer(LIFETIME_SECONDS, server.shutdown)
    timer.daemon = True
    timer.start()
    try:
        print(session.capability_path, flush=True)
        server.serve_forever()
    finally:
        timer.cancel()
        server.server_close()
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
