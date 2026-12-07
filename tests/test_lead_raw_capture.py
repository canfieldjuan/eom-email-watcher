"""Offline wire fixtures for the V1d Gmail RAW capture boundary."""

import base64
import gzip
import io
import json
import socket
import ssl
from contextlib import nullcontext
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from threading import Event, Thread
from types import SimpleNamespace

import pytest
from confinement_reachability_fixture import localhost_certificate
from google.auth.exceptions import TransportError
from google.oauth2.credentials import Credentials
from requests import Response
from requests.adapters import HTTPAdapter
from urllib3.exceptions import ProtocolError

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

    def __enter__(self):
        return self

    def __exit__(self, *args):
        self.closed = True


@pytest.fixture
def capture(monkeypatch):
    request = _RequestBuilder()
    credentials = object()
    gateway = gmail.GmailGateway(request, IDENTITY, credentials)
    calls = []
    # This in-memory wire never blocks. The loopback TLS cases exercise the
    # installed Requests/urllib3 response and its actual socket binding.
    monkeypatch.setattr(gmail, "_gmail_raw_read_budget", lambda *_: nullcontext(), raising=False)

    def read(response, **changes):
        class Session:
            def __init__(self, actual, *, max_refresh_attempts):
                assert actual is credentials
                assert max_refresh_attempts == 0

            def __enter__(self):
                return self

            def __exit__(self, *args):
                pass

            def get(self, uri, **kwargs):
                calls.append((uri, kwargs))
                if isinstance(response, Exception):
                    raise response
                return response

        monkeypatch.setattr(gmail, "_GmailRawSession", Session)
        return gateway.lead_raw_message(
            SOURCE_ID,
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
    assert calls == [
        (URI, {"stream": True, "allow_redirects": False, "timeout": 5.0, "max_allowed_time": 5.0})
    ]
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

    class UnreadableRedirect:
        def read(self, amount):
            pytest.fail("requests buffered the error body before RAW checks")

        def close(self):
            pass

    def redirect(self, request, **kwargs):
        calls.append(request.url)
        response = Response()
        response.status_code = status
        response.headers["Location"] = "https://gmail.googleapis.com/redirect"
        response.url = request.url
        response.request = request
        response.raw = UnreadableRedirect()
        return response

    def unexpected_refresh(*args, **kwargs):
        pytest.fail("google-auth retried authentication inside the raw stream")

    monkeypatch.setattr(HTTPAdapter, "send", redirect)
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


@pytest.mark.parametrize("error", [OSError, ProtocolError])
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


@pytest.mark.parametrize("failure_check", [1, 2, 3, 4, 5])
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
    assert len(response.raw.requests) == max(failure_check - 3, 0)


def test_raw_budget_sets_read_timeout_before_each_socket_receive(monkeypatch):
    client, peer = socket.socketpair()
    with client, peer, client.makefile("rb") as stream:
        reply = SimpleNamespace(closed=False, _original_response=SimpleNamespace(fp=stream))
        original = stream.raw.readinto
        times = iter((7.0, 9.0, 10.0))
        monkeypatch.setattr(gmail, "monotonic", lambda: next(times), raising=False)
        peer.sendall(b"abc")
        with gmail._gmail_raw_read_budget(reply, 10.0):
            assert stream.read1(1) == b"a"
            assert client.gettimeout() == 3.0
            assert stream.read1(1) == b"b"
            assert client.gettimeout() == 1.0
            with pytest.raises(TimeoutError):
                stream.read1(1)
        assert stream.raw.readinto == original
        assert stream.read1(1) == b"c"


def test_raw_budget_refuses_an_open_response_without_a_socket():
    reply = SimpleNamespace(closed=False, _original_response=None)
    with pytest.raises(gmail._GmailResponseReadUnavailable), gmail._gmail_raw_read_budget(reply, 1):
        pytest.fail("an unbounded open response reached the RAW reader")


def test_raw_budget_covers_multiple_receives_in_one_buffered_read(monkeypatch):
    client, peer = socket.socketpair()
    with client, peer, client.makefile("rb") as stream:
        client.settimeout(0.5)
        reply = SimpleNamespace(closed=False, _original_response=SimpleNamespace(fp=stream))
        times = iter((9.0, 10.0))
        monkeypatch.setattr(gmail, "monotonic", lambda: next(times))
        peer.sendall(b"partial line")
        with (
            gmail._gmail_raw_read_budget(reply, 10.0),
            pytest.raises(TimeoutError, match="Gmail RAW body deadline expired"),
        ):
            stream.readline()


def test_raw_body_budget_cannot_extend_original_request_limit(capture, monkeypatch):
    read, _, _ = capture
    deadlines = []

    def budget(raw, deadline):
        deadlines.append(deadline)
        return nullcontext()

    monkeypatch.setattr(gmail, "_gmail_raw_read_budget", budget)
    monkeypatch.setattr(gmail, "monotonic", lambda: 20.0)
    remaining = iter((1.0, 5.0, 4.0, 3.0, 2.0))
    assert read(_Response(_body()), remaining_timeout=lambda: next(remaining)).raw == RAW
    assert deadlines == [21.0]


@pytest.mark.parametrize("framing", ["content-length", "close-delimited"])
@pytest.mark.parametrize("slow", [False, True], ids=["complete", "slow"])
def test_raw_capture_bounds_a_blocking_tls_body_read(tmp_path, monkeypatch, framing, slow):
    headers_ready = Event()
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
            headers_ready.set()
            self.end_headers()
            self.wfile.write(body[:1])
            # The wait has a fallback so the pre-fix reader returns and fails the test.
            if slow and release_tail.wait(2):
                return
            tail_started.set()
            self.wfile.write(body[1:])

    cert, key = localhost_certificate(tmp_path)
    server_tls = ssl.SSLContext(ssl.PROTOCOL_TLS_SERVER)
    server_tls.load_cert_chain(cert, key)
    monkeypatch.setenv("NO_PROXY", "localhost,127.0.0.1")
    monkeypatch.setenv("REQUESTS_CA_BUNDLE", str(cert))

    with ThreadingHTTPServer(("127.0.0.1", 0), Handler) as server:
        server.socket = server_tls.wrap_socket(server.socket, server_side=True)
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
                remaining_timeout=lambda: 0.25 if headers_ready.is_set() else 5.0,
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
