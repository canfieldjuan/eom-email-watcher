"""Offline fixture controller. Only loopback requests cross the two app boundaries."""

import base64
import os
import subprocess
import sys
import tempfile
from datetime import datetime, timedelta
from hashlib import sha256
from multiprocessing import get_context
from pathlib import Path
from types import SimpleNamespace
from uuid import UUID, uuid4

import httpx
import pytest
import v1e_wire as wire
from connect_automate import connect
from connect_automate.lead_intake import SourceTrustSnapshot
from connect_automate.lead_intake import custody_protocol as cp
from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PrivateKey, Ed25519PublicKey
from test_automate_runtime import PACK_ID
from test_automation_rules import MAILBOX_IDENTITY_KEY, exact_sender_admission
from test_config import write_config
from test_lead_capture_reservation import SENDER, selected_message
from test_lead_custody_protocol import route as synthetic_route
from test_lead_form import BODY, FIXTURE, FixtureResolver, signing, wire_message
from test_lead_raw_capture import _body, _Response, capture
from test_lead_signed_delivery import canonical, prepare_request
from test_lead_source_auth import NOW, trust_data
from test_lead_source_store import private_root
from test_lead_source_store import store as source_store
from v1e_authority import grant_id
from v1e_channel import Channel
from v1e_fixture import provision, worker
from v1e_sender import Sender

from eom_email_watcher import engine_api
from eom_email_watcher.automation.lead_capture import LeadCaptureTarget
from eom_email_watcher.automation.lead_form import verify_lead_form
from eom_email_watcher.config import add_sender, load_config
from eom_email_watcher.db import Store

PIN = "5cb940ae2e6f751e97b9640ca19e393da7265f8d"


def pinned():
    root = Path(os.environ["EW_V1E_RECEIVER"]).resolve()
    assert (
        subprocess.check_output(["git", "-C", str(root), "rev-parse", "HEAD"], text=True).strip()
        == PIN
    )
    assert Path(connect.__file__).resolve().is_relative_to(root / "src")
    assert Path(wire.__file__).resolve().is_relative_to(root / "tests")
    assert Path(engine_api.__file__).resolve().is_relative_to(Path.cwd() / "src")


def private(path):
    path.mkdir(mode=0o700)
    return private_root.__wrapped__(path)


def digest(value):
    return sha256(str(value).encode()).hexdigest()


def seed(tmp, patch):
    pinned()
    home = private(tmp / "ew")
    patch.setenv("STATE_DIRECTORY", str(home / "config-state"))
    config = home / "lead-config.toml"
    write_config(config, include_sender=False)
    add_sender(config, SENDER)
    trust = trust_data()
    grant = trust["key_grants"][0]
    policy = trust["retention_policies"][0]
    route = synthetic_route() | dict(pack_id=PACK_ID, provider_instance_id=str(uuid4()))
    target = LeadCaptureTarget(
        host_id=UUID(trust["host_id"]),
        organization_id=UUID(trust["organization_id"]),
        namespace_id=UUID(grant["namespace_id"]),
        policy_id=UUID(policy["policy_id"]),
        policy_version=policy["policy_version"],
        proof_reference=uuid4(),
        enrolled_machine_id=uuid4(),
        route_digest=sha256(canonical(route)).hexdigest(),
    )
    store, args = selected_message(home, target)
    return SimpleNamespace(
        tmp=tmp, store=store, args=args, config=config, route=route, key=UUID(grant["key_id"])
    )


def enroll(queue, *, second=False):
    store, args = queue.store, queue.args
    if second:
        args = args | dict(message_id="second-local")
        assert store.add_message(
            message_id=args["message_id"],
            provider="gmail",
            account_id="gmail-default",
            provider_message_id="second-physical",
            mailbox_identity_key=MAILBOX_IDENTITY_KEY,
            thread_id=None,
            sender=SENDER,
            sender_name=None,
            subject="Synthetic second",
            received_at=NOW.isoformat(),
            admission=exact_sender_admission(SENDER, None, MAILBOX_IDENTITY_KEY),
        )
    fire_id = store.admit_lead_body(**args, now=NOW + timedelta(seconds=int(second)))
    intent, started = store.lead_capture_intent(fire_id)
    assert not started
    description = prepare_request(intent, queue.route)
    source, caller, receiver = (Ed25519PrivateKey.generate() for _ in range(3))
    root = private(queue.tmp / ("ca-" + fire_id))
    case = provision(
        root,
        description,
        source.public_key().public_bytes_raw(),
        caller.public_key().public_bytes_raw(),
        receiver,
    )
    owner = source_store(root)
    snapshot = owner.read_authority().model_dump()
    snapshot["generation"] += 1
    snapshot["key_grants"][0]["mailboxes"] = [["gmail", "gmail-default", MAILBOX_IDENTITY_KEY]]
    assert owner.publish_authority(
        SourceTrustSnapshot.model_validate(snapshot), expected_generation=1
    )
    scope = case["scope"]
    sender = SimpleNamespace(
        db=store.path,
        config=queue.config,
        route=queue.route,
        key_id=queue.key,
        registration=private(queue.tmp / ("registration-" + fire_id)),
        grant=grant_id(scope),
        until=scope["until"],
        caller=caller.private_bytes_raw(),
        public=receiver.public_key().public_bytes_raw(),
        source=source.private_bytes_raw(),
        fire_id=fire_id,
    )
    return SimpleNamespace(sender=sender, case=case)


def network_audit(event, args):
    # Installed only in disposable children. Refusals cannot be swallowed by
    # the transport or a provider fallback, including during crash tests.
    if event in {"socket.connect", "socket.bind", "socket.sendto"}:
        address = args[1]
        if not isinstance(address, tuple) or address[0] != "127.0.0.1":
            os._exit(86)
    if (
        event in {"socket.getaddrinfo", "socket.gethostbyname", "socket.gethostbyaddr"}
        and args[0] != "127.0.0.1"
    ):
        os._exit(86)


def pump(settings, port, now, body, fault, pipe):
    pinned()
    sys.addaudithook(network_audit)
    temp = settings.db.parent / "temp"
    temp.mkdir(mode=0o700, exist_ok=True)
    tempfile.tempdir = str(temp)
    for key in ("TEMP", "TMP", "TMPDIR"):
        os.environ[key] = str(temp)
    instant = now

    class Clock(datetime):
        @classmethod
        def now(cls, tz=None):
            return instant

    class Interrupted(Sender):
        def prepare(self, *args):
            result = super().prepare(*args)
            if fault == "after_prepare":
                os._exit(85)
            return result

        def observe(self, *args):
            nonlocal instant
            result = super().observe(*args)
            if fault == "expiry_wait":
                instant = result.expires_at
            return result

        def capture(self, *args):
            if fault == "after_claim":
                os._exit(85)
            return super().capture(*args)

        def freeze(self, job, req):
            super().freeze(job, req)
            if fault == "before_reference" and req.operation == "upload":
                os._exit(85)

        def resume(self, *args):
            receipt = super().resume(*args)
            if fault == "before_completion":
                pipe.send(digest(receipt.lead_id))
                os._exit(82)
            return receipt

        def exchange(self, req, *args, **kwargs):
            if fault == "before_post" and req.operation == "upload":
                os._exit(83)
            return super().exchange(req, *args, **kwargs)

    runtime = SimpleNamespace(store=Store(settings.db), config=load_config(settings.config))
    runtime.store.initialize()
    fires = runtime.store.automation_fires_in_states(
        ("pending_dispatch", "entitlement_paused"), limit=1, include_lead_body=True
    )
    if not fires:
        engine_api._dispatch_automation_fires(runtime, limit=1, lead_capture=object())
        pipe.send("idle")
        return
    (fire,) = fires
    assert fire.fire_id == settings.fire_id
    _, started = runtime.store.lead_capture_intent(fire.fire_id)
    channel = Channel(
        port,
        settings.grant,
        Ed25519PrivateKey.from_private_bytes(settings.caller),
        Ed25519PublicKey.from_public_bytes(settings.public),
        settings.until,
    )
    with (
        pytest.MonkeyPatch.context() as patch,
        httpx.Client(transport=channel, trust_env=False) as client,
    ):
        patch.setattr(engine_api, "datetime", Clock)
        if fault == "late":
            import v1e_sender

            observe = v1e_sender.observation

            def expire_after_validation(update, req, lookup):
                answer = observe(update, req, lookup)
                if req.operation == "resume":
                    assert answer.outcome.status == "completed"
                    patch.setattr(
                        engine_api, "time", SimpleNamespace(monotonic=lambda: float("inf"))
                    )
                return answer

            patch.setattr(v1e_sender, "observation", expire_after_validation)

        read, requests, streams = capture.__wrapped__(patch)

        def read_form(intent, remaining):
            assert not started and body is not None
            sign, public = signing.__wrapped__()
            raw = sign(wire_message(encoded=base64.b64encode(body)))
            mid = intent.physical_message_id
            message = read(
                _Response(_body(raw, id=mid)), message_id=mid, remaining_timeout=remaining
            )
            form = verify_lead_form(
                message,
                message_id=mid,
                expected_sender=intent.rule.sender,
                signing_domain=FIXTURE["signing_domain"],
                signing_selector=FIXTURE["signing_selector"],
                resolve_txt=FixtureResolver(public),
                remaining_timeout=remaining,
            )
            assert form.body == body
            return form

        discovery_fault = fault == "discovery_error"

        def discover():
            nonlocal discovery_fault

            if discovery_fault:
                discovery_fault = False
                raise connect.ConnectError("DISCOVERY_FAILED", "synthetic discovery failure")

            from http.client import HTTPException

            from cryptography.exceptions import InvalidSignature
            from v1e_sender import select

            from eom_email_watcher.automation.lead_capture import LeadCaptureUnavailable

            try:
                catalog = connect.discover_capabilities_for_reconciliation(
                    settings.registration,
                    client=client,
                    provider_instance_id=settings.route["provider_instance_id"],
                )
            except (InvalidSignature, HTTPException, ValueError, httpx.TransportError):
                raise LeadCaptureUnavailable("unverified discovery") from None
            cap = select(catalog.items, settings.route, port)
            return connect.ConnectV2Client(cap, client=client)

        adapter = Interrupted(
            runtime.store,
            fire,
            settings.route,
            discover,
            channel,
            read_form,
            None if started else Ed25519PrivateKey.from_private_bytes(settings.source),
            settings.key_id,
            lambda: now,
        )
        engine_api._dispatch_automation_fires(runtime, limit=1, lead_capture=adapter)
        assert len(requests) == len(streams)
        pipe.send((adapter.calls, len(requests), adapter.conflict))


def run(pair, *, crash=None, fault=None, body=BODY, prior=None, purge=False):
    ctx = get_context("spawn")
    s = SimpleNamespace(**vars(pair.sender))
    if body is None:
        s.source = None
    directory = s.registration / "local-connect/v2/providers"
    if os.name == "nt":
        from connect_automate.connect_windows import ensure_private_directory

        ensure_private_directory(directory, root=s.registration)
    else:
        directory.mkdir(mode=0o700, parents=True, exist_ok=True)
    reg = directory / "receiver.json"
    parent, child = ctx.Pipe()
    result, out = ctx.Pipe(duplex=False)
    receiver = ctx.Process(target=serve, args=(pair.case, reg, child, crash, prior, purge, fault))
    processes = [receiver]
    try:
        receiver.start()
        child.close()
        assert parent.poll(20)
        port = parent.recv()
        sender = ctx.Process(
            target=pump, args=(s, port, pair.case.get("now", NOW), body, fault, out)
        )
        sender.start()
        processes.append(sender)
        out.close()
        sender.join(30)
        expected_exit = {
            "before_completion": 82,
            "before_post": 83,
            "after_prepare": 85,
            "after_claim": 85,
            "before_reference": 85,
        }.get(fault, 0)
        assert sender.exitcode == expected_exit
        trace = None if expected_exit in (83, 85) else result.recv()
        report = None
        if crash is None:
            parent.send("stop")
            assert parent.poll(15)
            report = parent.recv()
        receiver.join(10)
        assert receiver.exitcode == (81 if crash else 0)
        markers = [
            BODY,
            b"lead@example.test",
            base64.b64encode(BODY),
            s.caller,
            pair.sender.source,
            pair.case["signer"],
            b"synthetic-token",
            b"DKIM-Signature:",
            b"lead.source.admission",
            b"PRIVATE KEY",
            b"Bearer ",
        ]
        markers += [
            base64.b64encode(key) for key in (s.caller, pair.sender.source, pair.case["signer"])
        ]
        for path in s.db.parent.rglob("*"):
            if path.is_file():
                data = path.read_bytes()
                if any(marker in data for marker in markers):
                    pytest.fail("sender stored synthetic content or key material", pytrace=False)
        print(
            "V1e workers",
            sender.pid,
            sender.exitcode,
            receiver.pid,
            receiver.exitcode,
            "requests",
            trace[0] if isinstance(trace, tuple) else "interrupted-or-idle",
        )
        return trace, report
    finally:
        for proc in processes:
            if proc.is_alive():
                proc.terminate()
                proc.join(5)
        for pipe in (parent, child, result, out):
            pipe.close()
        reg.unlink(missing_ok=True)


def prior_input(pair):
    from test_lead_form_source import form_envelope
    from test_lead_source_auth import resign

    value = form_envelope(BODY)
    value["payload"].update(
        source=pair.case["scope"]["intent"]["source"],
        event_id=str(uuid4()),
        watcher_event_id="f" * 64,
    )
    value["payload"]["snapshot"]["part"]["part_id"] = "1"
    return resign(value, Ed25519PrivateKey.from_private_bytes(pair.sender.source))


def serve(case, registration, child, crash, prior, purge, fault):
    from connect_automate.lead_intake.content import SourceContent
    from connect_automate.lead_intake.source import SourceIdentity, parse_untrusted_source
    from test_lead_custody_store import RESERVATION, managed_operation, managed_request
    from v1e_fixture import opened

    pinned()
    sys.addaudithook(network_audit)
    intent = case["scope"]["intent"]
    if prior:
        value = parse_untrusted_source(prior).model_dump(by_alias=True)
        data = managed_request(value).model_dump()
        data["enrolled_machine_id"] = case["scope"]["authority"]["enrolled_machine_id"]
        data["payload"]["route"] = intent["route"]
        data["scope"]["route_digest"] = case["scope"]["authority"]["scope"]["route_digest"]
        winning = cp.parse_untrusted_request(canonical(data))
        upload = managed_operation(
            winning, "upload", wire.capture(prior, value["payload"]["snapshot"]["snapshot_id"])
        )
        with opened(case) as (receiver, _):
            hand = receiver.hand
            hand.custody.register_intent(winning, reservation_expires_at=RESERVATION)
            hand.custody.bind_upload(upload)
            hand.submit(request=upload, raw_source_bytes=prior)
    if purge:
        owner = source_store(case["root"])
        assert SourceContent(owner, clock=lambda: NOW).purge_message(
            SourceIdentity.model_validate(intent["source"]), cutoff=NOW
        )
    if fault == "refused_before_bind":
        from v1e_receiver import Receiver, SourceAuthenticationError

        original_recheck = Receiver.recheck

        def refuse_upload(self, req, owner, db):
            if req.operation == "upload" and owner == "source":
                raise SourceAuthenticationError()
            return original_recheck(self, req, owner, db)

        Receiver.recheck = refuse_upload
    if fault == "refused_after_bind":
        from connect_automate.lead_intake.custody_handoff import _CustodyHandoff
        from v1e_receiver import SourceAuthenticationError

        def refuse_submit(self, *, request, raw_source_bytes):
            raise SourceAuthenticationError()

        _CustodyHandoff.submit = refuse_submit
    if fault in ("uncertain_settle", "lost_settle"):
        from v1e_receiver import Receiver, encode, unresolved

        original_post = Receiver.post

        def uncertain(self, job, req, raw):
            status, answer = original_post(self, job, req, raw)
            if req.operation == "settle":
                if fault == "lost_settle":
                    # The channel returns an unsigned error after the real write.
                    raise ValueError("synthetic settlement reply failure")
                return status, wire.response(job, encode(unresolved(req, "unknown")))
            return status, answer

        Receiver.post = uncertain

    if fault == "malformed":
        from v1e_receiver import Receiver

        post = Receiver.post

        def corrupt_reply(self, job, req, raw):
            status, answer = post(self, job, req, raw)
            if req.operation == "resume":
                # Corrupt only the outbound reply, after the authoritative commit.
                # The real channel signs it and the outer artifact digest is correct.
                return status, wire.response(job, b'{"status":"completed"}')
            return status, answer

        Receiver.post = corrupt_reply
    if crash == "upload_mapped":
        from v1e_receiver import Jobs

        original = Jobs.claim

        def interrupt(self, job, req):
            original(self, job, req)
            if req.operation == "upload":
                os._exit(81)

        Jobs.claim = interrupt
    worker(case, registration, child, crash, None)
