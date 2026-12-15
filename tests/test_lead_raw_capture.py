"""Offline wire fixtures for the V1d Gmail RAW capture boundary."""

import asyncio
import base64
import gzip
import io
import json
import socket
import ssl
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from socketserver import BaseRequestHandler, ThreadingTCPServer
from threading import BoundedSemaphore, Event, Thread
from types import SimpleNamespace

import httpx
import pytest
from confinement_reachability_fixture import localhost_certificate
from google.auth import _exponential_backoff
from google.auth.exceptions import TransportError
from google.oauth2.credentials import Credentials

from eom_email_watcher import gmail
from eom_email_watcher.mailbox import INBOX_LOCATION, MailboxMessageOutsideScope

SOURCE_ID = "synthetic-provider-message"
IDENTITY = "a" * 64
URI = "https://gmail.googleapis.com/gmail/v1/users/me/messages/synthetic-provider-message"
SCOPE = frozenset({INBOX_LOCATION})
RAW = b"From: forms@example.test\r\nX-Trace: first\r\nX-Trace: second\r\n\r\nWm/Dqw==\r\n"
MAX_SOURCE_BYTES = 2_097_152


class _RequestBuilder:
    def __init__(self, uri=URI):
        self.uri = uri
        self.calls = []

    def users(self):
        return self

    def messages(self):
        return self

    def get(self, **kwargs):
        self.calls.append(kwargs)
        return SimpleNamespace(uri=self.uri)


class _Wire(io.BytesIO):
    def __init__(self, body):
        super().__init__(body)
        self.requests = []

    def read1(self, size, *, decode_content):
        assert decode_content is False
        self.requests.append(size)
        return super().read1(size)


class _Response:
    def __init__(self, body, *, headers=None, status=200):
        self.raw = _Wire(body)
        self.headers = headers or {}
        self.status_code = status
        self.closed = False

    async def __aenter__(self):
        return self

    async def __aexit__(self, *args):
        self.closed = True

    async def aiter_raw(self, chunk_size):
        while chunk := self.raw.read1(chunk_size, decode_content=False):
            yield chunk


@pytest.fixture
def capture(monkeypatch):
    request = _RequestBuilder()
    credentials = Credentials(token="synthetic-token")
    gateway = gmail.GmailGateway(request, IDENTITY, credentials)
    calls = []

    def read(response, *, message_id=SOURCE_ID, **changes):
        class Session:
            async def __aenter__(self):
                return self

            async def __aexit__(self, *args):
                pass

            def stream(self, method, uri, **kwargs):
                calls.append((method, uri, kwargs))
                if isinstance(response, Exception):
                    raise response
                return response

        monkeypatch.setattr(gmail, "_new_gmail_raw_client", Session)
        request.uri = URI.removesuffix(SOURCE_ID) + message_id
        return gateway.lead_raw_message(
            message_id,
            **(
                {"mailbox_identity_key": IDENTITY, "scope": SCOPE, "remaining_timeout": lambda: 5.0}
                | changes
            ),
        )

    return read, request.calls, calls


def _body(message_bytes=RAW, **changes):
    token = base64.urlsafe_b64encode(message_bytes).decode("ascii")
    return json.dumps({"id": SOURCE_ID, "labelIds": ["INBOX"], "raw": token} | changes).encode()


@pytest.mark.parametrize("encoding", ["identity", "gzip"])
def test_raw_capture_preserves_exact_bytes_and_provider_scope(capture, encoding):
    read, requests, calls = capture
    body = _body()
    wire = gzip.compress(body) if encoding == "gzip" else body
    response = _Response(wire, headers={"Content-Encoding": encoding})
    result = read(response)

    assert result.raw == RAW
    assert result.message_id == SOURCE_ID
    assert result.label_ids == frozenset({"INBOX"})
    assert "X-Trace" not in repr(result)
    assert requests == [
        {"userId": "me", "id": SOURCE_ID, "format": "raw", "fields": "id,labelIds,raw"}
    ]
    (method, uri, options), = calls
    assert (method, uri) == ("GET", URI)
    assert options["headers"]["authorization"] == "Bearer synthetic-token"
    assert options["headers"]["accept-encoding"] == "gzip, deflate, identity"
    assert options["follow_redirects"] is False
    assert response.closed and max(response.raw.requests) <= 65_536


def test_raw_capture_refuses_copies_outside_the_selected_mailbox(capture):
    read, requests, calls = capture
    with pytest.raises(MailboxMessageOutsideScope):
        read(_Response(_body()), mailbox_identity_key="b" * 64)
    assert requests == calls == []


def test_raw_capture_refuses_copies_outside_the_selected_folder(capture):
    read, _, _ = capture
    response = _Response(_body(labelIds=["SENT"]))
    with pytest.raises(MailboxMessageOutsideScope):
        read(response)
    assert response.closed


def test_raw_capture_refuses_an_empty_scope_before_fetch(capture):
    read, requests, calls = capture
    with pytest.raises(MailboxMessageOutsideScope):
        read(_Response(_body()), scope=frozenset())
    assert requests == calls == []


def test_raw_capture_requires_authenticated_transport():
    request = _RequestBuilder()
    gateway = gmail.GmailGateway(request, IDENTITY)
    with pytest.raises(gmail.GmailAuthorizationRejected):
        gateway.lead_raw_message(
            SOURCE_ID,
            mailbox_identity_key=IDENTITY,
            scope=SCOPE,
            remaining_timeout=lambda: 5.0,
        )
    assert not request.calls


@pytest.mark.parametrize(
    "changes",
    [
        {"id": "different-source"},
        {"labelIds": [True]},
        {"labelIds": ["INBOX", ""]},
        {"raw": False},
        {"raw": ""},
        {"raw": "/w=="},
        {"raw": "Z"},
        {"raw": "Zh=="},
        {"raw": "Zm8=="},
    ],
    ids=[
        "id",
        "non-string-label",
        "invalid-label",
        "bool-raw",
        "empty-raw",
        "wrong-alphabet",
        "truncated-raw",
        "noncanonical-pad-bits",
        "wrong-padding",
    ],
)
def test_raw_capture_refuses_malformed_evidence_without_echoing_it(capture, changes):
    read, _, _ = capture
    response = _Response(_body(**changes))
    with pytest.raises(gmail.GmailRawMessageInvalid, match="^Invalid Gmail raw message response$"):
        read(response)
    assert response.closed


@pytest.mark.parametrize(
    "body",
    [
        b"{}",
        b"[]",
        b'{"raw":"\xff"}',
        b'{"id":"different",' + _body()[1:],
        _body()[:-1] + b',"unused":NaN}',
        b"[" * 2_000 + b"]" * 2_000,
    ],
    ids=["missing", "non-object", "non-utf8", "duplicate-id", "nan", "deep"],
)
def test_raw_capture_refuses_invalid_json(capture, body):
    read, _, _ = capture
    with pytest.raises(gmail.GmailRawMessageInvalid):
        read(_Response(body))


@pytest.mark.parametrize("token", ["_w==", "_w"])
def test_raw_capture_accepts_both_canonical_base64url_forms(capture, token):
    read, _, _ = capture
    assert read(_Response(_body(raw=token))).raw == b"\xff"


@pytest.mark.parametrize("size", [1, MAX_SOURCE_BYTES - 1, MAX_SOURCE_BYTES])
def test_raw_capture_accepts_decoded_limits(capture, size):
    read, _, _ = capture
    raw = b"x" * size
    assert read(_Response(_body(raw))).raw == raw


@pytest.mark.parametrize("excess", [1, 2])
def test_raw_capture_refuses_excess_source_before_base64_decode(capture, monkeypatch, excess):
    read, _, _ = capture
    response = _Response(_body(b"x" * (MAX_SOURCE_BYTES + excess)))

    def forbidden(*args, **kwargs):
        pytest.fail("oversize source reached the base64 decoder")

    monkeypatch.setattr(gmail.base64, "b64decode", forbidden)
    with pytest.raises(gmail.GmailRawMessageInvalid):
        read(response)


def test_raw_capture_rejects_declared_oversize_before_read(capture):
    read, _, _ = capture
    response = _Response(
        _body(),
        headers={
            "Content-Length": str(gmail._MAX_LEAD_RAW_JSON_BYTES + 1),
        },
    )
    with pytest.raises(gmail.GmailRawMessageInvalid):
        read(response)
    assert response.closed and not response.raw.requests


def test_raw_capture_rejects_declared_wire_oversize_before_read(capture):
    read, _, _ = capture
    response = _Response(
        gzip.compress(_body()),
        headers={
            "Content-Encoding": "gzip",
            "Content-Length": str(gmail._MAX_LEAD_RAW_WIRE_BYTES + 1),
        },
    )
    with pytest.raises(gmail.GmailRawMessageInvalid):
        read(response)
    assert response.closed and not response.raw.requests


def test_raw_capture_stops_on_oversize_compressed_input_before_json(capture, monkeypatch):
    read, _, _ = capture
    ordinary = gzip.compress(_body())
    # RFC 1952 FNAME consumes compressed input without producing decoded output.
    header = ordinary[:3] + b"\x08" + ordinary[4:10]
    name = b"x" * (gmail._MAX_LEAD_RAW_WIRE_BYTES - len(ordinary))
    wire = header + name + b"\0" + ordinary[10:]
    response = _Response(wire, headers={"Content-Encoding": "gzip"})

    def forbidden(*args, **kwargs):
        pytest.fail("oversize wire input reached the JSON decoder")

    monkeypatch.setattr(gmail, "_decode_lead_raw_message", forbidden)
    with pytest.raises(gmail.GmailRawMessageInvalid):
        read(response)
    assert response.raw.tell() == gmail._MAX_LEAD_RAW_WIRE_BYTES + 1


@pytest.mark.parametrize("encoding", ["identity", "gzip"])
def test_raw_capture_bounds_json_before_parse(capture, monkeypatch, encoding):
    read, _, _ = capture
    body = _body()
    overlarge = body + b" " * (gmail._MAX_LEAD_RAW_JSON_BYTES + 1 - len(body))
    wire = gzip.compress(overlarge) if encoding == "gzip" else overlarge
    response = _Response(wire, headers={"Content-Encoding": encoding})

    def forbidden(*args, **kwargs):
        pytest.fail("oversize JSON reached the decoder")

    monkeypatch.setattr(gmail, "_decode_lead_raw_message", forbidden)
    with pytest.raises(gmail.GmailRawMessageInvalid):
        read(response)
    assert response.closed


def test_raw_capture_accepts_json_at_the_transport_limit(capture):
    read, _, _ = capture
    body = _body()
    bounded = body + b" " * (gmail._MAX_LEAD_RAW_JSON_BYTES - len(body))
    response = _Response(bounded, headers={"Content-Length": str(len(bounded))})
    assert read(response).raw == RAW


def test_raw_capture_rejects_trailing_compressed_data_and_truncation(capture):
    read, _, _ = capture
    wire = gzip.compress(_body())
    for incomplete in (wire + b"tail", wire[:-4]):
        with pytest.raises(gmail.GmailRawMessageInvalid):
            read(_Response(incomplete, headers={"Content-Encoding": "gzip"}))


def test_raw_capture_refuses_a_mismatched_content_length(capture):
    read, _, _ = capture
    response = _Response(_body(), headers={"Content-Length": str(len(_body()) + 1)})
    with pytest.raises(gmail.GmailRawMessageInvalid):
        read(response)


def test_raw_capture_rejects_an_unrepresentable_content_length(capture):
    read, _, _ = capture
    response = _Response(_body(), headers={"Content-Length": "9" * 5_000})
    with pytest.raises(gmail.GmailRawMessageInvalid):
        read(response)
    assert response.closed and not response.raw.requests


@pytest.mark.parametrize(
    "headers",
    [
        {"Content-Length": "unknown"},
        {"Content-Length": -1},
        {"Content-Length": True},
        {"Content-Encoding": "br"},
        {"Content-Encoding": True},
    ],
)
def test_raw_capture_refuses_invalid_transport_headers(capture, headers):
    read, _, _ = capture
    response = _Response(_body(), headers=headers)
    with pytest.raises(gmail.GmailRawMessageInvalid):
        read(response)
    assert response.closed and not response.raw.requests


@pytest.mark.parametrize(
    ("status", "error"),
    [
        (302, gmail.GmailError),
        (401, gmail.GmailAuthorizationRejected),
        (404, gmail.MessageUnavailable),
        (410, gmail.MessageUnavailable),
        (500, gmail.GmailError),
    ],
)
def test_raw_capture_never_reads_unsuccessful_responses(capture, status, error):
    read, _, _ = capture
    response = _Response(_body(), status=status)
    with pytest.raises(error) as caught:
        read(response)
    assert type(caught.value) is error
    assert response.closed and not response.raw.requests


@pytest.mark.parametrize(
    ("status", "error"),
    [(302, gmail.GmailError), (401, gmail.GmailAuthorizationRejected)],
)
def test_raw_capture_does_not_buffer_or_retry_an_error_body(monkeypatch, status, error):
    outgoing = _RequestBuilder()
    credentials = Credentials(token="synthetic-token")
    gateway = gmail.GmailGateway(outgoing, IDENTITY, credentials)
    calls = []

    class UnreadableBody(httpx.AsyncByteStream):
        async def __aiter__(self):
            pytest.fail("the HTTP adapter read the rejected body")
            yield b""

    def reject(request):
        calls.append(str(request.url))
        return httpx.Response(
            status, headers={"Location": "https://gmail.googleapis.com/redirect"},
            stream=UnreadableBody(),
        )

    def unexpected_refresh(*args, **kwargs):
        pytest.fail("google-auth retried authentication after the RAW response")

    monkeypatch.setattr(gmail, "_new_gmail_raw_client", lambda: httpx.AsyncClient(
        transport=httpx.MockTransport(reject),
    ))
    monkeypatch.setattr(credentials, "refresh", unexpected_refresh)

    with pytest.raises(error) as caught:
        gateway.lead_raw_message(
            SOURCE_ID,
            mailbox_identity_key=IDENTITY,
            scope=SCOPE,
            remaining_timeout=lambda: 5.0,
        )
    assert type(caught.value) is error
    assert calls == [URI]


@pytest.mark.parametrize("error", [OSError, httpx.RemoteProtocolError])
def test_raw_capture_masks_incomplete_wire_reads(capture, monkeypatch, error):
    read, _, _ = capture
    response = _Response(_body())

    def lost(*args, **kwargs):
        raise error("private wire error")

    monkeypatch.setattr(response.raw, "read1", lost)
    with pytest.raises(gmail.GmailError, match="^Gmail raw message fetch timed out or failed$"):
        read(response)
    assert response.closed


def test_raw_capture_masks_transport_failure(capture):
    read, _, _ = capture
    with pytest.raises(gmail.GmailError, match="^Gmail raw message fetch timed out or failed$"):
        read(TransportError("private transport error"))


@pytest.mark.parametrize("failure_check", [1, 2, 3, 4])
def test_raw_capture_rechecks_deadline_across_reads(capture, failure_check):
    read, _, calls = capture
    response = _Response(_body())
    checks = 0

    class BudgetElapsed(RuntimeError):
        pass

    def remaining_timeout():
        nonlocal checks
        checks += 1
        if checks == failure_check:
            raise BudgetElapsed
        return 5.0

    with pytest.raises(BudgetElapsed):
        read(response, remaining_timeout=remaining_timeout)
    assert checks == failure_check
    assert len(calls) == int(failure_check > 1)
    assert response.closed == (failure_check > 1)
    assert len(response.raw.requests) == max(failure_check - 2, 0)


def test_raw_capture_keeps_google_auth_refresh(monkeypatch):
    credentials = Credentials(
        token=None, refresh_token="synthetic-refresh", token_uri="https://token.example.test/",
        client_id="synthetic-id", client_secret="synthetic-secret",
    )
    gateway = gmail.GmailGateway(_RequestBuilder(), IDENTITY, credentials)
    calls = []

    def respond(request):
        calls.append((request.method, str(request.url)))
        if request.method == "POST":
            return httpx.Response(200, json={"access_token": "renewed-token", "expires_in": 3600})
        assert request.headers["Authorization"] == "Bearer renewed-token"
        return httpx.Response(200, stream=FixtureBody())

    class FixtureBody(httpx.AsyncByteStream):
        async def __aiter__(self):
            yield _body()

    monkeypatch.setattr(gmail, "_new_gmail_raw_client", lambda: httpx.AsyncClient(
        transport=httpx.MockTransport(respond),
    ))
    result = gateway.lead_raw_message(
        SOURCE_ID, mailbox_identity_key=IDENTITY, scope=SCOPE, remaining_timeout=lambda: 5.0,
    )
    assert result.raw == RAW
    assert calls == [("POST", "https://token.example.test/"), ("GET", URI)]


@pytest.mark.parametrize(
    ("status", "code", "error"),
    [
        (503, "unavailable", gmail.GmailError),
        (400, "temporarily_unavailable", gmail.GmailError),
        (400, "invalid_grant", gmail.GmailAuthorizationRejected),
    ],
    ids=["retryable-status", "retryable-oauth-code", "permanent"],
)
def test_raw_capture_does_not_wait_for_google_auth_backoff(monkeypatch, status, code, error):
    credentials = Credentials(
        token=None, refresh_token="synthetic-refresh", token_uri="https://token.example.test/",
        client_id="synthetic-id", client_secret="synthetic-secret",
    )
    gateway = gmail.GmailGateway(_RequestBuilder(), IDENTITY, credentials)
    calls = []

    def reject(request):
        calls.append((request.method, str(request.url)))
        return httpx.Response(status, json={"error": code})

    def unexpected_sleep(_seconds):
        pytest.fail("credential backoff waited outside the capture deadline")

    monkeypatch.setattr(_exponential_backoff, "time", SimpleNamespace(sleep=unexpected_sleep))
    monkeypatch.setattr(gmail, "_new_gmail_raw_client", lambda: httpx.AsyncClient(
        transport=httpx.MockTransport(reject),
    ))
    with pytest.raises(error) as caught:
        gateway.lead_raw_message(
            SOURCE_ID, mailbox_identity_key=IDENTITY, scope=SCOPE, remaining_timeout=lambda: 0.5,
        )
    assert type(caught.value) is error
    assert calls == [("POST", "https://token.example.test/")]


@pytest.mark.parametrize("phase", ["refresh", "raw"])
def test_raw_capture_does_not_wait_for_stalled_dns(monkeypatch, phase):
    started, finished, release = Event(), Event(), Event()
    slots = BoundedSemaphore(1)
    host = f"{phase}.example.test"
    uri = f"https://{host}/"
    credentials = Credentials(
        token=None if phase == "refresh" else "synthetic-token",
        refresh_token="synthetic-refresh", token_uri=uri,
        client_id="synthetic-id", client_secret="synthetic-secret",
    )
    gateway = gmail.GmailGateway(_RequestBuilder(uri), IDENTITY, credentials)

    def held_lookup(name, *_args, **_kwargs):
        assert name in {host, host.encode()}
        started.set()
        release.wait(2)
        finished.set()
        raise socket.gaierror("synthetic lookup refusal")

    monkeypatch.setenv("NO_PROXY", "*")
    monkeypatch.setattr(socket, "getaddrinfo", held_lookup)
    monkeypatch.setattr(gmail, "_RAW_DNS_SLOTS", slots)
    try:
        with pytest.raises(
            gmail.GmailError, match="^Gmail raw message fetch timed out or failed$"
        ):
            gateway.lead_raw_message(
                SOURCE_ID, mailbox_identity_key=IDENTITY, scope=SCOPE,
                remaining_timeout=lambda: 0.5,
            )
        assert started.is_set()
        assert not finished.is_set(), "capture waited for the cancelled DNS worker"
        assert not slots.acquire(blocking=False), "a cancelled capture freed a running DNS slot"
    finally:
        release.set()
        if started.is_set():
            assert finished.wait(2)


def test_raw_capture_dns_refuses_saturation_and_can_retry(monkeypatch):
    slots = BoundedSemaphore(1)
    monkeypatch.setattr(gmail, "_RAW_DNS_SLOTS", slots)
    addresses = [(socket.AF_INET, socket.SOCK_STREAM, 6, "", ("127.0.0.1", 443))]
    calls = []

    def lookup(host, port):
        calls.append((host, port))
        return addresses

    monkeypatch.setattr(socket, "getaddrinfo", lookup)

    async def resolve():
        return await asyncio.get_running_loop().getaddrinfo("fixture.example.test", 443)

    with slots, pytest.raises(OSError, match="capture DNS is busy"):
        asyncio.run(resolve(), loop_factory=gmail._gmail_raw_event_loop)
    assert not calls
    assert asyncio.run(resolve(), loop_factory=gmail._gmail_raw_event_loop) == addresses
    assert calls == [("fixture.example.test", 443)]


def test_raw_capture_dns_releases_slot_when_the_thread_cannot_start(monkeypatch):
    slots = BoundedSemaphore(1)
    monkeypatch.setattr(gmail, "_RAW_DNS_SLOTS", slots)

    def fail():
        raise RuntimeError("synthetic thread capacity")

    async def resolve():
        return await asyncio.get_running_loop().getaddrinfo("fixture.example.test", 443)

    monkeypatch.setattr(gmail, "Thread", lambda **_kwargs: SimpleNamespace(start=fail))
    with pytest.raises(OSError, match="capture DNS could not start"):
        asyncio.run(resolve(), loop_factory=gmail._gmail_raw_event_loop)
    assert slots.acquire(blocking=False)
    slots.release()


@pytest.mark.parametrize("loop_closed", [False, True], ids=["live-loop", "closed-loop"])
def test_raw_capture_discards_late_dns_results(monkeypatch, loop_closed):
    slots = BoundedSemaphore(1)
    errors = []
    workers = []

    def defer_worker(*, target, **_kwargs):
        return SimpleNamespace(start=lambda: workers.append(target))

    monkeypatch.setattr(gmail, "_RAW_DNS_SLOTS", slots)
    monkeypatch.setattr(gmail, "Thread", defer_worker)
    monkeypatch.setattr(socket, "getaddrinfo", lambda *_a, **_k: [])

    async def cancel_lookup():
        loop = asyncio.get_running_loop()
        loop.set_exception_handler(lambda _loop, error: errors.append(error))
        task = loop.create_task(loop.getaddrinfo("fixture.example.test", 443))
        await asyncio.sleep(0)
        task.cancel()
        with pytest.raises(asyncio.CancelledError):
            await task
        if not loop_closed:
            workers.pop()()
            await asyncio.sleep(0)

    asyncio.run(cancel_lookup(), loop_factory=gmail._gmail_raw_event_loop)
    if loop_closed:
        workers.pop()()
    assert not errors
    assert slots.acquire(blocking=False)
    slots.release()


def test_raw_capture_refuses_network_after_auth_uses_capture_budget(monkeypatch):
    credentials = Credentials(token="synthetic-token")
    gateway = gmail.GmailGateway(_RequestBuilder(), IDENTITY, credentials)
    times = iter((20.0, 21.0))
    monkeypatch.setattr(gmail, "monotonic", lambda: next(times))

    def forbid_client():
        pytest.fail("capture opened a client after its original deadline")

    monkeypatch.setattr(gmail, "_new_gmail_raw_client", forbid_client)
    with pytest.raises(gmail.GmailError, match="^Gmail raw message fetch timed out or failed$"):
        gateway.lead_raw_message(
            SOURCE_ID, mailbox_identity_key=IDENTITY, scope=SCOPE, remaining_timeout=lambda: 1.0,
        )


@pytest.fixture
def loopback_tls(tmp_path, monkeypatch):
    cert, key = localhost_certificate(tmp_path)
    server_tls = ssl.SSLContext(ssl.PROTOCOL_TLS_SERVER)
    server_tls.load_cert_chain(cert, key)
    monkeypatch.setenv("NO_PROXY", "localhost,127.0.0.1")
    monkeypatch.setenv("REQUESTS_CA_BUNDLE", str(cert))
    resolve = socket.getaddrinfo

    def resolve_loopback(host, *args, **kwargs):
        assert host in {"localhost", b"localhost"}
        return resolve("127.0.0.1", *args, **kwargs)

    monkeypatch.setattr(socket, "getaddrinfo", resolve_loopback)
    return server_tls


@pytest.mark.parametrize("framing", ["content-length", "close-delimited"])
@pytest.mark.parametrize("slow", [False, True], ids=["complete", "slow"])
def test_raw_capture_bounds_a_blocking_tls_body_read(loopback_tls, framing, slow):
    release_tail = Event()
    tail_started = Event()
    body = _body()

    class Handler(BaseHTTPRequestHandler):
        protocol_version = "HTTP/1.1"

        def log_message(self, *_args):
            pass

        def do_GET(self):
            self.send_response(200)
            if framing == "content-length":
                self.send_header("Content-Length", str(len(body)))
            else:
                self.send_header("Connection", "close")
            self.end_headers()
            self.wfile.write(body[:1])
            # The wait has a fallback so the pre-fix reader returns and fails the test.
            if slow and release_tail.wait(2):
                return
            tail_started.set()
            self.wfile.write(body[1:])


    with ThreadingHTTPServer(("127.0.0.1", 0), Handler) as server:
        server.socket = loopback_tls.wrap_socket(server.socket, server_side=True)
        worker = Thread(target=server.serve_forever, kwargs={"poll_interval": 0.02}, daemon=True)
        worker.start()
        gateway = gmail.GmailGateway(
            _RequestBuilder(f"https://localhost:{server.server_port}/raw"),
            IDENTITY,
            Credentials(token="synthetic-token"),
        )

        def capture_local():
            return gateway.lead_raw_message(
                SOURCE_ID,
                mailbox_identity_key=IDENTITY,
                scope=SCOPE,
                remaining_timeout=lambda: 0.7,
            )

        try:
            if slow:
                with pytest.raises(
                    gmail.GmailError, match="^Gmail raw message fetch timed out or failed$"
                ):
                    capture_local()
                assert not tail_started.is_set(), "the RAW read waited for the withheld TLS tail"
            else:
                assert capture_local().raw == RAW
                assert tail_started.is_set()
        finally:
            release_tail.set()
            server.shutdown()
            worker.join()


@pytest.mark.parametrize("slow", [False, True], ids=["complete", "trickled"])
def test_raw_capture_bounds_trickled_tls_headers(loopback_tls, slow):
    started = Event()
    headers_finished = Event()
    released = Event()
    body = _body()

    class Handler(BaseHTTPRequestHandler):
        def log_message(self, *_args):
            pass

        def do_GET(self):
            started.set()
            try:
                self.wfile.write(b"HTTP/1.1 200 OK\r\n")
                for index in range(5):
                    if slow and released.wait(0.12):
                        return
                    self.wfile.write(f"X-Fixture-{index}: part\r\n".encode())
                headers_finished.set()
                self.wfile.write(f"Content-Length: {len(body)}\r\n\r\n".encode() + body)
            except OSError:
                pass

    with ThreadingHTTPServer(("127.0.0.1", 0), Handler) as server:
        server.socket = loopback_tls.wrap_socket(server.socket, server_side=True)
        worker = Thread(target=server.serve_forever, kwargs={"poll_interval": 0.02}, daemon=True)
        worker.start()
        gateway = gmail.GmailGateway(
            _RequestBuilder(f"https://localhost:{server.server_port}/raw"),
            IDENTITY,
            Credentials(token="synthetic-token"),
        )

        def capture_local():
            return gateway.lead_raw_message(
                SOURCE_ID,
                mailbox_identity_key=IDENTITY,
                scope=SCOPE,
                remaining_timeout=lambda: 0.35,
            )

        try:
            if slow:
                with pytest.raises(
                    gmail.GmailError, match="^Gmail raw message fetch timed out or failed$"
                ):
                    capture_local()
                assert started.is_set()
                assert not headers_finished.is_set(), "capture waited past the header deadline"
            else:
                assert capture_local().raw == RAW
        finally:
            released.set()
            server.shutdown()
            worker.join()


def test_raw_capture_bounds_a_stalled_tls_handshake(loopback_tls):
    client_hello = Event()
    peer_resumed = Event()
    released = Event()

    class Handler(BaseRequestHandler):
        def handle(self):
            if self.request.recv(4096):
                client_hello.set()
            if not released.wait(2):
                peer_resumed.set()

    with ThreadingTCPServer(("127.0.0.1", 0), Handler) as server:
        worker = Thread(target=server.serve_forever, kwargs={"poll_interval": 0.02}, daemon=True)
        worker.start()
        gateway = gmail.GmailGateway(
            _RequestBuilder(f"https://localhost:{server.server_address[1]}/raw"),
            IDENTITY,
            Credentials(token="synthetic-token"),
        )
        try:
            with pytest.raises(
                gmail.GmailError, match="^Gmail raw message fetch timed out or failed$"
            ):
                gateway.lead_raw_message(
                    SOURCE_ID, mailbox_identity_key=IDENTITY, scope=SCOPE,
                    remaining_timeout=lambda: 0.35,
                )
            assert client_hello.is_set()
            assert not peer_resumed.is_set()
        finally:
            released.set()
            server.shutdown()
            worker.join()


def test_raw_capture_keeps_one_deadline_between_headers_and_body(loopback_tls):
    started_body = Event()
    tail_started = Event()
    released = Event()
    body = _body()

    class Handler(BaseHTTPRequestHandler):
        def log_message(self, *_args):
            pass

        def do_GET(self):
            try:
                if released.wait(0.55):
                    return
                self.send_response(200)
                self.send_header("Content-Length", str(len(body)))
                self.end_headers()
                self.wfile.write(body[:1])
                started_body.set()
                if released.wait(0.55):
                    return
                tail_started.set()
                self.wfile.write(body[1:])
            except OSError:
                pass

    with ThreadingHTTPServer(("127.0.0.1", 0), Handler) as server:
        server.socket = loopback_tls.wrap_socket(server.socket, server_side=True)
        worker = Thread(target=server.serve_forever, kwargs={"poll_interval": 0.02}, daemon=True)
        worker.start()
        gateway = gmail.GmailGateway(
            _RequestBuilder(f"https://localhost:{server.server_port}/raw"),
            IDENTITY,
            Credentials(token="synthetic-token"),
        )
        try:
            with pytest.raises(
                gmail.GmailError, match="^Gmail raw message fetch timed out or failed$"
            ):
                gateway.lead_raw_message(
                    SOURCE_ID, mailbox_identity_key=IDENTITY, scope=SCOPE,
                    remaining_timeout=lambda: 0.9,
                )
            assert started_body.is_set()
            assert not tail_started.is_set()
        finally:
            released.set()
            server.shutdown()
            worker.join()
