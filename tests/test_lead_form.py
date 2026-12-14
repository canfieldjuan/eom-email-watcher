"""Offline sender verification. The cross-platform oracle carries only public fixture data."""

import base64
import hashlib
import json
import os
from pathlib import Path
from types import SimpleNamespace
from uuid import uuid4

import dkim
import pytest
from cryptography.hazmat.primitives.asymmetric import rsa
from cryptography.hazmat.primitives.serialization import (
    Encoding,
    NoEncryption,
    PrivateFormat,
    PublicFormat,
)
from test_lead_capture_reservation import queue_body
from test_lead_raw_capture import SOURCE_ID, _body, _Response
from test_lead_raw_capture import capture as capture

from eom_email_watcher import engine_api
from eom_email_watcher.automation import lead_form
from eom_email_watcher.automation.lead_form import (
    _HEADER_LIMIT,
    _MAX_FORM_BASE64,
    _SIGNATURE_LIMIT,
    _TXT_LIMIT,
    MAX_LEAD_FORM_CHARS,
    LeadFormRefusal,
    LeadFormRefused,
    verify_lead_form,
)
from eom_email_watcher.gmail import MAX_LEAD_RAW_BYTES, GmailRawMessage

FIXTURE = json.loads(
    Path(__file__)
    .with_name("fixtures")
    .joinpath("lead_form_signed.json")
    .read_text(encoding="ascii")
)
RAW = base64.b64decode(FIXTURE["message_base64"], validate=True)
BODY = base64.b64decode(FIXTURE["form_base64"], validate=True)
QUERY = b"form._domainkey.example.test."
PUBLIC_TXT = FIXTURE["public_txt"].encode("ascii")
CRLF = b"\r\n"
HEADERS = {
    b"From": b"forms@example.test",
    b"MIME-Version": b"1.0",
    b"Content-Type": b"text/plain; charset=utf-8",
    b"Content-Transfer-Encoding": b"base64",
}
SIGNABLE = frozenset(name.lower() for name in HEADERS) | {b"content-disposition"}


def scoped(raw):
    return GmailRawMessage(SOURCE_ID, frozenset({"INBOX"}), raw)


class FixtureResolver:
    def __init__(self, txt=PUBLIC_TXT):
        self.txt = txt
        self.calls = []

    def __call__(self, query, timeout):
        self.calls.append((query, timeout))
        return self.txt if query == QUERY and timeout > 0 else None


def verify(raw=RAW, *, resolver=None, **changes):
    return verify_lead_form(
        scoped(raw),
        **(
            {
                "message_id": SOURCE_ID,
                "expected_sender": FIXTURE["sender"],
                "signing_domain": FIXTURE["signing_domain"],
                "signing_selector": FIXTURE["signing_selector"],
                "resolve_txt": resolver if resolver is not None else FixtureResolver(),
                "remaining_timeout": lambda: 5.0,
            }
            | changes
        ),
    )


def refused(reason, raw=RAW, **options):
    with pytest.raises(LeadFormRefused) as error:
        verify(raw, **options)
    assert error.value.reason == reason
    assert str(error.value) == f"lead form refused ({reason.value})"


@pytest.fixture(scope="module")
def signing():
    key = rsa.generate_private_key(public_exponent=65537, key_size=2048)
    private = key.private_bytes(Encoding.PEM, PrivateFormat.TraditionalOpenSSL, NoEncryption())
    public = key.public_key().public_bytes(Encoding.DER, PublicFormat.SubjectPublicKeyInfo)

    def sign(
        wire,
        *,
        unsigned=(),
        domain=b"example.test",
        selector=b"form",
        algorithm=b"rsa-sha256",
        length=False,
    ):
        headers, _ = dkim.rfc822_parse(wire)
        names = dict.fromkeys(name.lower() for name, _ in headers if name.lower() in SIGNABLE)
        try:
            signature = dkim.sign(
                wire,
                selector,
                domain,
                private,
                signature_algorithm=algorithm,
                canonicalize=(b"relaxed", b"relaxed"),
                include_headers=[name for name in names if name not in unsigned],
                length=length,
            )
        except dkim.DKIMException:
            pytest.fail("temporary fixture signing refused", pytrace=False)
        return signature + wire

    return sign, b"v=DKIM1; k=rsa; p=" + base64.b64encode(public)


def wire_message(*, fields=None, extra=(), encoded=None):
    values = HEADERS if fields is None else fields
    lines = [name + b": " + value for name, value in (*values.items(), *extra)]
    return (
        CRLF.join(lines)
        + CRLF * 2
        + (base64.b64encode(BODY) if encoded is None else encoded)
        + CRLF
    )


def test_fixed_signed_wire_has_exact_form_bytes():
    resolver = FixtureResolver()
    result = verify(resolver=resolver)
    assert result.body == BODY
    assert hashlib.sha256(RAW).hexdigest() == result.raw_sha256 == FIXTURE["raw_sha256"]
    assert hashlib.sha256(BODY).hexdigest() == result.body_sha256 == FIXTURE["decoded_sha256"]
    assert (result.signing_domain, result.signing_selector, result.part_id) == (
        FIXTURE["signing_domain"],
        FIXTURE["signing_selector"],
        "1",
    )
    assert resolver.calls == [(QUERY, 5.0)]
    assert repr(result).find("Caf") == -1
    print(f"V1d signed RAW sha256={result.raw_sha256}")
    print(f"V1d exact decoded form sha256={result.body_sha256} bytes={len(result.body)}")


def test_canonicalized_whitespace_and_bounce_preserve_exact_body():
    header, _, wire = RAW.partition(CRLF * 2)
    header = header.replace(b"example-bounce-1", b"example-bounce-2")
    changed = header + CRLF * 2 + wire.replace(CRLF, b" \t" + CRLF)
    assert changed != RAW
    verified = verify(changed)
    assert verified.body == BODY and verified.body_sha256 == FIXTURE["decoded_sha256"]
    assert verified.raw_sha256 != FIXTURE["raw_sha256"]


def test_matching_signature_is_verified_by_its_index(signing):
    sign, _ = signing
    # Preserve all headers in order. An unrelated first signature has a different key name.
    two = sign(RAW, domain=b"other.test", selector=b"unrelated")
    proof = FixtureResolver()
    assert verify(two, resolver=proof).body == BODY
    assert proof.calls == [(QUERY, 5.0)]


def test_two_matching_signatures_refuse_as_ambiguous():
    header, _, _ = RAW.partition(b"From:")
    resolver = FixtureResolver()
    refused(LeadFormRefusal.SIGNATURE, header + RAW, resolver=resolver)
    assert resolver.calls == []


@pytest.mark.parametrize(
    "changes,reason",
    [
        ({"message_id": "other"}, LeadFormRefusal.SOURCE),
        ({"expected_sender": "other@example.test"}, LeadFormRefusal.SENDER),
        ({"signing_domain": "other.test"}, LeadFormRefusal.SIGNATURE),
        ({"signing_selector": "other"}, LeadFormRefusal.SIGNATURE),
    ],
)
def test_scope_and_signer_must_match_before_lookup(changes, reason):
    resolver = FixtureResolver()
    refused(reason, resolver=resolver, **changes)
    assert resolver.calls == []


@pytest.mark.parametrize("txt", [None, b"v=DKIM1; p=", b"invalid"])
def test_required_fixture_key_refuses_if_missing_or_invalid(txt):
    lookup = FixtureResolver(txt)
    refused(LeadFormRefusal.SIGNATURE, resolver=lookup)
    assert lookup.calls == [(QUERY, 5.0)]


def test_rotated_key_refuses_original_signature(signing):
    _, public = signing
    refused(LeadFormRefusal.SIGNATURE, resolver=FixtureResolver(public))


@pytest.mark.parametrize(
    "txt", [b"x" * (_TXT_LIMIT + 1), "not bytes"], ids=["oversize", "nonbytes"]
)
def test_resolver_refuses_oversize_or_nonbytes_record(txt):
    refused(LeadFormRefusal.RESOLVER, resolver=FixtureResolver(txt))


def test_resolver_accepts_response_size_boundary():
    padded = PUBLIC_TXT.ljust(_TXT_LIMIT)
    assert verify(resolver=FixtureResolver(padded)).body == BODY


def test_deadline_is_rechecked_after_txt_lookup(monkeypatch):
    seconds = 5.0

    def expire(name, timeout):
        nonlocal seconds
        assert (name, timeout) == (QUERY, 5.0)
        seconds = 0
        return PUBLIC_TXT

    def fail_key_parse(*_args, **_kwargs):
        pytest.fail("an expired resolver reply reached key parsing")

    monkeypatch.setattr(dkim, "evaluate_pk", fail_key_parse)
    refused(LeadFormRefusal.DEADLINE, resolver=expire, remaining_timeout=lambda: seconds)


def test_fixture_resolver_timeout_is_a_typed_refusal():
    def timeout(_name, _remaining):
        raise TimeoutError

    refused(LeadFormRefusal.DEADLINE, resolver=timeout)


def test_resolver_cannot_be_called_for_another_name(monkeypatch):
    def unexpected_lookup(_verifier, *, idx, dnsfunc):
        assert idx == 0
        dnsfunc(b"other._domainkey.example.test.", timeout=5)
        return False

    monkeypatch.setattr(dkim.DKIM, "verify", unexpected_lookup)
    resolver = FixtureResolver()
    refused(LeadFormRefusal.RESOLVER, resolver=resolver)
    assert resolver.calls == []


def test_parser_disagreement_refuses_before_lookup(monkeypatch):
    init = dkim.DKIM.__init__

    def different_header_inventory(verifier, *args, **kwargs):
        init(verifier, *args, **kwargs)
        verifier.headers.append((b"x-fixture-trace", b"more"))

    monkeypatch.setattr(dkim.DKIM, "__init__", different_header_inventory)
    resolver = FixtureResolver()
    refused(LeadFormRefusal.MIME, resolver=resolver)
    assert resolver.calls == []


@pytest.mark.parametrize("line_end", [b"\r", b"\n"], ids=["bare-cr", "bare-lf"])
@pytest.mark.parametrize("section", ["header", "body"])
def test_unpaired_wire_line_end_refuses_before_parsing(monkeypatch, line_end, section):
    headers, separator, body = RAW.partition(CRLF * 2)
    if section == "header":
        headers = headers.replace(CRLF, line_end, 1)
    else:
        body = body.removesuffix(CRLF) + line_end

    def fail_parse(*_args, **_kwargs):
        pytest.fail("an unpaired line ending reached a message parser")

    monkeypatch.setattr(lead_form, "_mime_selection", fail_parse)
    monkeypatch.setattr(dkim, "DKIM", fail_parse)
    resolver = FixtureResolver()
    refused(LeadFormRefusal.MIME, headers + separator + body, resolver=resolver)
    assert resolver.calls == []


@pytest.mark.parametrize("seconds", [0, False, "", float("inf")])
def test_invalid_budget_refuses_before_lookup(seconds, monkeypatch):
    def fail_parse(*_args):
        pytest.fail("an expired budget reached MIME parsing")

    monkeypatch.setattr(lead_form, "_mime_selection", fail_parse)
    resolver = FixtureResolver()
    refused(LeadFormRefusal.DEADLINE, resolver=resolver, remaining_timeout=lambda: seconds)
    assert resolver.calls == []


def test_signature_budget_expiry_refuses_before_decode(monkeypatch):
    verify_original = dkim.DKIM.verify
    expired = False

    def expire_after_verify(*args, **kwargs):
        nonlocal expired
        valid = verify_original(*args, **kwargs)
        expired = True
        return valid

    def fail_decode(_body):
        pytest.fail("an expired budget reached transfer decoding")

    monkeypatch.setattr(dkim.DKIM, "verify", expire_after_verify)
    monkeypatch.setattr(lead_form, "_decode_body", fail_decode)
    refused(LeadFormRefusal.DEADLINE, remaining_timeout=lambda: 0 if expired else 5)


def test_decoder_budget_expiry_refuses_verified_form(monkeypatch):
    decode = lead_form._decode_body
    expired = False

    def expire_after_decode(wire):
        nonlocal expired
        body = decode(wire)
        expired = True
        return body

    monkeypatch.setattr(lead_form, "_decode_body", expire_after_decode)
    refused(LeadFormRefusal.DEADLINE, remaining_timeout=lambda: 0 if expired else 5)


@pytest.mark.parametrize(
    "unsigned",
    [b"mime-version", b"content-type", b"content-transfer-encoding", b"content-disposition"],
)
def test_valid_signature_without_interpreted_header_coverage_refuses(signing, unsigned):
    sign, public = signing
    raw = sign(wire_message(extra=((b"Content-Disposition", b"inline"),)), unsigned=(unsigned,))
    refused(LeadFormRefusal.COVERAGE, raw, resolver=FixtureResolver(public))


def test_signed_inline_disposition_is_accepted(signing):
    sign, public = signing
    addressed = wire_message(extra=((b"Content-Disposition", b"inline"),))
    assert verify(sign(addressed), resolver=FixtureResolver(public)).body == BODY


@pytest.mark.parametrize("charset", [b"UTF-8", b"Utf-8"])
def test_signed_utf8_charset_is_case_insensitive(signing, charset):
    sign, public = signing
    fields = HEADERS | {b"Content-Type": b"text/plain; charset=" + charset}
    assert verify(sign(wire_message(fields=fields)), resolver=FixtureResolver(public)).body == BODY


def test_body_length_signature_refuses_even_with_valid_body(signing):
    sign, public = signing
    refused(
        LeadFormRefusal.COVERAGE,
        sign(wire_message(), length=True),
        resolver=FixtureResolver(public),
    )


def test_legacy_hash_signature_is_ineligible(signing):
    sign, public = signing
    refused(
        LeadFormRefusal.SIGNATURE,
        sign(wire_message(), algorithm=b"rsa-sha1"),
        resolver=FixtureResolver(public),
    )


def test_altered_body_refuses_and_copied_authentication_header_cannot_grant_authority():
    headers, _, body = RAW.partition(CRLF * 2)
    altered = headers + CRLF + b"Authentication-Results: fixture.test; dkim=pass" + CRLF * 2
    refused(LeadFormRefusal.SIGNATURE, altered + b"A" + body[1:])
    refused(
        LeadFormRefusal.SIGNATURE,
        b"Authentication-Results: fixture.test; dkim=pass" + CRLF + wire_message(),
    )


@pytest.mark.parametrize("name", [*HEADERS, b"Content-Disposition"])
def test_duplicate_interpreting_fields_are_refused(signing, name):
    sign, public = signing
    value = HEADERS.get(name, b"inline")
    fields = HEADERS if name in HEADERS else HEADERS | {name: value}
    refused(
        LeadFormRefusal.MIME,
        sign(wire_message(fields=fields, extra=((name, value),))),
        resolver=FixtureResolver(public),
    )


@pytest.mark.parametrize("name", HEADERS)
def test_required_mime_fields_cannot_be_omitted(name):
    raw = wire_message(fields={key: value for key, value in HEADERS.items() if key != name})
    refused(LeadFormRefusal.MIME, raw)


@pytest.mark.parametrize(
    "name,value",
    [
        (b"MIME-Version", b"2.0"),
        (b"Content-Type", b"text/html; charset=utf-8"),
        (b"Content-Type", b"multipart/mixed; boundary=fixture"),
        (b"Content-Type", b"text/plain; charset=us-ascii"),
        (b"Content-Type", b"text/plain; charset=utf-8; name=form.txt"),
        (b"Content-Type", b"text/plain; charset=utf-8; charset=us-ascii"),
        (b"Content-Transfer-Encoding", b"quoted-printable"),
        (b"Content-Disposition", b"attachment"),
        (b"Content-Disposition", b"inline; filename=form.txt"),
    ],
)
def test_unexpected_mime_and_attachments_are_refused(signing, name, value):
    sign, public = signing
    raw = sign(wire_message(fields=HEADERS | {name: value}))
    refused(LeadFormRefusal.MIME, raw, resolver=FixtureResolver(public))


@pytest.mark.parametrize(
    "address", [b"forms@example.test, extra@example.test", b"Group: forms@example.test;"]
)
def test_from_must_be_one_mailbox(signing, address):
    sign, public = signing
    raw = sign(wire_message(fields=HEADERS | {b"From": address}))
    refused(LeadFormRefusal.SENDER, raw, resolver=FixtureResolver(public))


@pytest.mark.parametrize("encoded", [b"", b"YQ=", b"YR==", b"_w==", b"/w=="])
def test_authenticated_form_requires_strict_canonical_base64_utf8(signing, encoded):
    sign, public = signing
    refused(
        LeadFormRefusal.MIME, sign(wire_message(encoded=encoded)), resolver=FixtureResolver(public)
    )


def test_v1c_form_character_bound_has_valid_max_and_refuses_next(signing):
    sign, public = signing
    body = "🧪".encode() * MAX_LEAD_FORM_CHARS
    raw = sign(wire_message(encoded=base64.b64encode(body)))
    assert verify(raw, resolver=FixtureResolver(public)).body == body
    over = sign(wire_message(encoded=base64.b64encode(b"a" * (MAX_LEAD_FORM_CHARS + 1))))
    refused(LeadFormRefusal.MIME, over, resolver=FixtureResolver(public))
    over_wire = sign(wire_message(encoded=base64.b64encode(body + "🧪".encode())))
    refused(LeadFormRefusal.MIME, over_wire, resolver=FixtureResolver(public))


def test_oversize_base64_refuses_before_decoder_allocation(monkeypatch):
    def fail_decode(*_args, **_kwargs):
        pytest.fail("oversize encoded body reached the decoder")

    monkeypatch.setattr(lead_form, "base64", SimpleNamespace(b64decode=fail_decode))
    with pytest.raises(LeadFormRefused, match="mime"):
        lead_form._decode_body(b"AAAA" * (_MAX_FORM_BASE64 // 4 + 1))


def test_large_signed_raw_refuses_only_past_the_cap():
    padding_lines = (MAX_LEAD_RAW_BYTES - len(RAW)) // 2
    at_limit = RAW + CRLF * padding_lines
    assert MAX_LEAD_RAW_BYTES - len(at_limit) in (0, 1)
    assert verify(at_limit).body == BODY
    refused(LeadFormRefusal.SOURCE, at_limit + CRLF)


def test_bounded_raw_headers_and_signature_refuse_before_lookup():
    resolver = FixtureResolver()
    refused(LeadFormRefusal.SOURCE, b"", resolver=resolver)
    refused(LeadFormRefusal.SOURCE, b"x" * (MAX_LEAD_RAW_BYTES + 1), resolver=resolver)
    refused(LeadFormRefusal.MIME, b"From: forms@example.test", resolver=resolver)
    refused(LeadFormRefusal.MIME, b"X: " + b"x" * _HEADER_LIMIT + CRLF + RAW, resolver=resolver)
    refused(
        LeadFormRefusal.SIGNATURE,
        b"DKIM-Signature: " + b"x" * _SIGNATURE_LIMIT + CRLF + RAW,
        resolver=resolver,
    )
    assert resolver.calls == []


def test_oversize_signature_refuses_before_tag_parsing(monkeypatch):
    def fail_parse(_value):
        pytest.fail("an oversize signature reached tag parsing")

    monkeypatch.setattr(lead_form, "parse_tag_value", fail_parse)
    prefix = b"DKIM-Signature: " + b"x" * _SIGNATURE_LIMIT + CRLF
    refused(LeadFormRefusal.SIGNATURE, prefix + RAW)


def test_mime_header_defect_refuses_at_structured_parser():
    head, _, body = RAW.partition(CRLF * 2)
    refused(LeadFormRefusal.MIME, head + CRLF + b"Broken header" + CRLF * 2 + body)


@pytest.mark.integration
def test_reserved_raw_produces_exact_v1c_form(tmp_path, capture, monkeypatch):
    if os.environ.get("EW_V1D_RECEIVER_PROOF") != "1":
        pytest.skip("requires the pinned V1c receiver checkout in PYTHONPATH")

    from connect_automate.lead_intake.form import parse_synthetic_form
    from connect_automate.lead_intake.source import MAX_BODY_CHARS, FormSnapshot

    assert MAX_LEAD_FORM_CHARS == MAX_BODY_CHARS
    # The reservation tests already exercise the real pinned receiver. This joins
    # the same real sender queue and RAW gateway to the V1c form model and parser.
    from test_lead_capture_reservation import RecordingAdapter

    monkeypatch.setenv("STATE_DIRECTORY", str(tmp_path / "config-state"))
    runtime, fire_id = queue_body(tmp_path)

    class VerifyAfterRaw(RecordingAdapter):
        def capture(self, intent, remaining):
            assert runtime.store.lead_capture_intent(fire_id) == (intent, True)
            message = self.read(_Response(_body(RAW)), remaining_timeout=remaining)
            self.captured.append(
                verify_lead_form(
                    message,
                    message_id=intent.physical_message_id,
                    expected_sender=intent.rule.sender,
                    signing_domain=FIXTURE["signing_domain"],
                    signing_selector=FIXTURE["signing_selector"],
                    resolve_txt=FixtureResolver(),
                    remaining_timeout=remaining,
                )
            )

    adapter = VerifyAfterRaw(runtime, fire_id, capture)
    engine_api._dispatch_automation_fires(runtime, limit=1, lead_capture=adapter)
    assert len(adapter.captured) == 1
    result = adapter.captured[0]
    assert result.body == BODY
    assert result.raw_sha256 == FIXTURE["raw_sha256"]
    assert result.body_sha256 == FIXTURE["decoded_sha256"]
    now = adapter.prepared[0].created_at
    snapshot = FormSnapshot.model_validate(
        {
            "snapshot_id": str(uuid4()),
            "representation": "exact-mime-part",
            "template_id": "synthetic-form-v1",
            "captured_at": now.strftime("%Y-%m-%dT%H:%M:%SZ"),
            "part": {
                "part_id": result.part_id,
                "media_type": "text/plain",
                "charset": "utf-8",
                "content_base64": base64.b64encode(result.body).decode("ascii"),
                "sha256": result.body_sha256,
                "source_owner_evidence": {
                    "raw_message_sha256": result.raw_sha256,
                    "signing_domain": result.signing_domain,
                    "signing_selector": result.signing_selector,
                },
            },
            "attachments": {"count": 0, "processing": "not_processed"},
        }
    )
    parsed = parse_synthetic_form(snapshot)
    assert parsed.name == "Zoë Example" and parsed.email == "lead@example.test"
    assert parsed.message.encode("utf-8") == BODY.split(b"Message: ", 1)[1]
