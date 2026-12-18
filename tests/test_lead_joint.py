"""Selected only in the pinned cross-repository CI lane."""

import os
from pathlib import Path

import pytest

pytestmark = pytest.mark.skipif(
    not os.getenv("EW_V1E_RECEIVER"), reason="requires pinned V1e receiver"
)


@pytest.fixture
def joint(monkeypatch):
    monkeypatch.syspath_prepend(str(Path(os.environ["EW_V1E_RECEIVER"]) / "tests"))
    import v1e_joint

    return v1e_joint


def test_delivery(joint, tmp_path, monkeypatch):
    queue = joint.seed(tmp_path, monkeypatch)
    pair = joint.enroll(queue)
    trace, report = joint.run(pair)
    assert trace == (["prepare", "status", "upload", "resume"], 1, False)
    counts, refs = report
    assert counts == (1, 1, 1)
    (ref,) = refs
    assert queue.store.lead_delivery(pair.sender.fire_id)[1] == ref.lead_id
    from hashlib import sha256

    print(
        "V1e delivery",
        joint.PIN,
        len(joint.BODY),
        sha256(joint.BODY).hexdigest(),
        counts,
        "same lead",
    )


@pytest.fixture
def queue(joint, tmp_path, monkeypatch):
    return joint.seed(tmp_path, monkeypatch)


@pytest.mark.parametrize(
    "phase", ["source", "workflow", "after_lead", "purge", "expired", "before_completion"]
)
def test_restart(joint, queue, phase):
    pair = joint.enroll(queue)
    fire = pair.sender.fire_id
    if phase == "before_completion":
        previous, first = joint.run(pair, fault=phase)
        assert previous == joint.digest(first[1][0].lead_id)
    else:
        trace, first = joint.run(
            pair, crash="after_lead" if phase in ("expired", "purge") else phase
        )
        assert first is None
        assert trace == (["prepare", "status", "upload"], 1, False)
    ref, lead = queue.store.lead_delivery(fire)
    assert lead is None
    assert queue.store.automation_fire(fire).state == "pending_dispatch"
    if phase == "expired":
        pair.case["now"] = ref.recovery_deadline
    trace, report = joint.run(pair, body=None, purge=phase == "purge")
    assert trace == (["get", "status", "resume"], 0, False)
    counts, refs = report
    assert counts == (1, 1, 1)
    assert queue.store.lead_delivery(fire) == (ref, refs[0].lead_id)
    assert queue.store.automation_fire(fire).state == "completed"
    if phase == "before_completion":
        assert first == report
        assert joint.run(pair, body=None) == ("idle", report)
    print("V1e restart", phase, "same lead, no recapture", counts)


@pytest.mark.parametrize("phase", ["before_post", "upload_mapped", "bound"])
def test_settlement(joint, queue, phase):
    from datetime import datetime

    from test_lead_custody_store import RESERVATION

    pair = joint.enroll(queue)
    fire = pair.sender.fire_id
    if phase == "before_post":
        joint.run(pair, fault=phase)
    else:
        joint.run(pair, crash=phase)
    ref, lead = queue.store.lead_delivery(fire)
    assert lead is None
    early, report = joint.run(pair, body=None)
    checks = ["get", "status", "status"] if phase == "upload_mapped" else ["get", "status"]
    assert early == (checks, 0, False)
    assert report == ((0, 0, 0), [])
    assert queue.store.automation_fire(fire).state == "pending_dispatch"
    pair.case["now"] = (
        ref.recovery_deadline if phase == "bound" else datetime.fromisoformat(RESERVATION)
    )
    trace, final = joint.run(pair, body=None)
    assert trace == (checks + ["settle"] + checks, 0, False)
    assert final == report
    assert queue.store.automation_fire(fire).reason == "capture_lost"


def test_conflict(joint, queue):
    loser = joint.enroll(queue)
    second = joint.enroll(queue, second=True)
    first = loser.sender.fire_id
    trace, winner = joint.run(loser, body=joint.BODY + b" changed", prior=joint.prior_input(loser))
    assert trace == (["prepare", "status", "upload"], 1, True)
    assert len(winner[1]) == 1
    original = queue.store.lead_delivery(first)
    assert original[1] is None
    assert queue.store.automation_fire(first).state == "pending_dispatch"
    trace, report = joint.run(second)
    assert trace == (["prepare", "status", "upload", "resume"], 1, False)
    assert queue.store.lead_delivery(second.sender.fire_id)[1] == report[1][0].lead_id
    trace, after = joint.run(loser, body=None)
    assert trace == (["get"], 0, True)
    assert after == winner
    assert queue.store.lead_delivery(first) == original
    assert queue.store.automation_fire(first).state == "pending_dispatch"


@pytest.mark.parametrize("fault", ["malformed", "late"])
def test_unusable_ack(joint, queue, fault):
    pair = joint.enroll(queue)
    fire = pair.sender.fire_id
    trace, winner = joint.run(pair, fault=fault)
    assert trace == (["prepare", "status", "upload", "resume"], 1, False)
    ref, lead = queue.store.lead_delivery(fire)
    assert lead is None
    assert queue.store.automation_fire(fire).state == "pending_dispatch"
    frozen = {p.name: p.read_bytes() for p in queue.store.path.parent.glob("*.job")}
    trace, recovered = joint.run(pair, body=None)
    assert trace == (["get", "status", "resume"], 0, False)
    assert recovered == winner
    assert queue.store.lead_delivery(fire) == (ref, winner[1][0].lead_id)
    current = {p.name: p.read_bytes() for p in queue.store.path.parent.glob("*.job")}
    assert frozen.items() <= current.items()
    assert len(current) == len(frozen) + 1  # Only a fresh status.


def test_incomplete_after_purge(joint, queue):
    pair = joint.enroll(queue)
    fire = pair.sender.fire_id
    joint.run(pair, crash="workflow")
    pending = queue.store.lead_delivery(fire)
    trace, report = joint.run(pair, body=None, purge=True)
    assert trace == (["get", "status", "resume"], 0, False)
    assert report == ((1, 1, 0), [])
    assert queue.store.automation_fire(fire).state == "pending_dispatch"
    assert queue.store.lead_delivery(fire) == pending


def output(joint, raw):
    from hashlib import sha256
    from uuid import uuid4

    c = joint.connect
    artifact = c.CapabilityOutput(
        str(uuid4()),
        joint.cp.RESULT_MEDIA_TYPE,
        "receipt.json",
        len(raw),
        sha256(raw).hexdigest(),
        raw,
    )
    return c.CapabilityResult((artifact,))


def test_observations(joint):
    from dataclasses import replace

    import test_lead_custody_protocol as vec
    from v1e_sender import DeliveryConflict, LeadCaptureUnavailable, admit

    cp = joint.cp
    req = cp.parse_untrusted_request(vec.wire(vec.request("upload")))

    def status(value):
        return vec.wire(
            value | dict(schema_version="1.2", observed_at="2026-10-18T12:30:00.000000Z")
        )

    raw = status(vec.known())
    valid = output(joint, raw)
    assert admit(valid, req).capture == req.payload.capture
    item = valid.outputs[0]
    from connect_automate.automate.store import MAX_ACTION_BYTES, InvalidEffect

    with pytest.raises(InvalidEffect):
        admit(replace(valid, outputs=(replace(item, display_name="a" * MAX_ACTION_BYTES),)), req)
    for outputs in [(), (item, item), (replace(item, media_type="application/json"),)]:
        with pytest.raises(LeadCaptureUnavailable):
            admit(replace(valid, outputs=outputs), req)
    for bad in [
        b"",
        vec.wire(vec.known()),
        raw + b" " * cp.MAX_RESULT_BYTES,
        b'{"status":"resolved",' + raw[1:],
    ]:
        with pytest.raises(cp.CustodyInputError):
            admit(output(joint, bad), req)
    for value in [vec.known() | dict(handoff_id=vec.OTHER), vec.known_with_actions("settled")]:
        with pytest.raises(LeadCaptureUnavailable):
            admit(output(joint, status(value)), req)
    with pytest.raises(LeadCaptureUnavailable):
        admit(output(joint, raw + b" "), req)
    for key in ("scope", "payload"):
        data = req.model_dump()
        if key == "scope":
            data[key]["host_id"] = vec.OTHER
        else:
            data[key]["capture"]["snapshot_id"] = vec.OTHER
        with pytest.raises(LeadCaptureUnavailable):
            admit(valid, cp.parse_untrusted_request(vec.wire(data)))
    for code in ("conflict", "refused", "unknown", "not_found"):
        unresolved = vec.unresolved(code) | dict(schema_version="1.2")
        with pytest.raises(LeadCaptureUnavailable) as exc:
            admit(output(joint, vec.wire(unresolved)), req)
        assert isinstance(exc.value, DeliveryConflict) == (code == "conflict")


def test_completion(joint):
    from uuid import UUID

    import test_lead_custody_protocol as vec
    from v1e_sender import LeadCaptureUnavailable, admit, completion

    cp = joint.cp
    req = cp.parse_untrusted_request(vec.wire(vec.request("resume")))
    prior = cp.parse_untrusted_result(vec.wire(vec.known())).source_receipt

    def decode(outcome):
        raw = vec.wire(
            dict(
                kind="lead.form.recovery",
                schema_version="1.0",
                request=req.model_dump(),
                upload_job_id=vec.ID,
                outcome=outcome,
            )
        )
        return admit(output(joint, raw), req)

    data = dict(
        status="completed",
        lead=dict(organization_id=vec.ID, lead_id=vec.OTHER),
        source_receipt=prior.model_dump(),
    )
    answer = decode(data)
    assert completion(answer, UUID(vec.ID), prior).lead_id == UUID(vec.OTHER)
    with pytest.raises(LeadCaptureUnavailable):
        changed = req.model_copy(update=dict(job_id=vec.OTHER))
        admit(output(joint, vec.wire(answer.model_dump())), changed)
    with pytest.raises(LeadCaptureUnavailable):
        completion(answer, UUID(vec.OTHER), prior)
    with pytest.raises(LeadCaptureUnavailable):
        completion(answer, UUID(vec.ID), prior.model_copy(update=dict(admission_id=vec.OTHER)))
    with pytest.raises(LeadCaptureUnavailable):
        completion(
            decode(data | dict(lead=dict(organization_id=vec.OTHER, lead_id=vec.ID))),
            UUID(vec.ID),
            prior,
        )
    incomplete = dict(status="incomplete", reason="source_unavailable", handoff_id=vec.ID)
    assert completion(decode(incomplete), UUID(vec.ID), prior) is None
    with pytest.raises(LeadCaptureUnavailable):
        completion(decode(incomplete | dict(handoff_id=vec.OTHER)), UUID(vec.ID), prior)
    with pytest.raises(cp.CustodyInputError):
        decode(incomplete | dict(lead=data["lead"]))


def test_frozen_metadata(joint, tmp_path):
    from types import SimpleNamespace

    import test_lead_custody_protocol as vec
    from v1e_sender import LeadCaptureUnavailable

    cap = joint.wire.capability(
        joint.wire.manifest(joint.cp.RouteReference.model_validate(vec.route())), 32123, "x" * 43
    )
    req = joint.cp.parse_untrusted_request(vec.wire(vec.request("upload")))
    job, _ = joint.wire.prepare(cap, req, b"fixture")
    sender = joint.Sender(
        SimpleNamespace(path=tmp_path / "db"),
        None,
        None,
        lambda: SimpleNamespace(capability=cap),
        None,
        None,
        None,
        None,
        None,
    )
    sender.freeze(job, req)
    sender.freeze(job, req)
    assert sender.restore(req).request_json == job.request_json
    changed = req.model_copy(update=dict(control_id=vec.OTHER))
    with pytest.raises(LeadCaptureUnavailable):
        sender.freeze(job, changed)
    with pytest.raises(LeadCaptureUnavailable):
        sender.restore(changed)


def test_progress_guards(joint):
    from types import SimpleNamespace as Record

    import test_lead_custody_protocol as vec
    from v1e_sender import LeadCaptureUnavailable, missing, observation, select

    route = vec.route()
    cap = joint.wire.capability(
        joint.wire.manifest(joint.cp.RouteReference.model_validate(route)), 32123, "x" * 43
    )
    assert select([cap], route, 32123) == cap
    for items, port in [([], 32123), ([cap, cap], 32123), ([cap], 32124)]:
        with pytest.raises(LeadCaptureUnavailable):
            select(items, route, port)
    req = joint.cp.parse_untrusted_request(vec.wire(vec.request()))
    result = output(joint, vec.wire(vec.result()))
    for code, lookup, expected in [
        ("JOB_NOT_FOUND", True, True),
        ("JOB_NOT_FOUND", False, False),
        ("PROVIDER_UNAVAILABLE", True, False),
    ]:
        assert missing(Record(code=code), lookup) is expected
    processing = Record(status="processing", result=result)
    assert observation(processing, req, True) is None
    for update, lookup in [(processing, False), (Record(status="failed", result=result), True)]:
        with pytest.raises(LeadCaptureUnavailable):
            observation(update, req, lookup)
    with pytest.raises(LeadCaptureUnavailable):
        joint.Sender.ready(
            None,
            Record(
                capture_phase="expired_unfenced",
                fence_generation=1,
                reservation_expires_at=vec.result()["reservation_expires_at"],
            ),
        )
    recovery = Record(reservation=Record(fence_generation=1))
    for phase, generation in [("upload_possible", 1), ("custodied", 3)]:
        with pytest.raises(LeadCaptureUnavailable):
            joint.Sender.resume(
                None, recovery, Record(phase=phase, fence_generation=generation), None
            )


@pytest.fixture(scope="module", autouse=True)
def size_vectors():
    # Check both wrapped action extremes before starting any workers.
    with pytest.MonkeyPatch.context() as patch:
        patch.syspath_prepend(str(Path(os.environ["EW_V1E_RECEIVER"]) / "tests"))
        from hashlib import sha256

        import test_lead_custody_protocol as vec
        from connect_automate import connect
        from connect_automate.automate.store import (
            MAX_ACTION_BYTES,
            InvalidEffect,
            _canonical_payload,
        )
        from connect_automate.lead_intake import custody_protocol as cp

        for maximal in (False, True):
            vec.test_eight_action_size_fixtures(maximal)
            value = vec.known_with_actions(*(["settled" if maximal else "failed"] * 8))
            value["workflow"].update(
                stage=("\x00" if maximal else "😀") * 80, state_version=9223372036854775807
            )
            value.update(
                schema_version="1.2",
                observed_at="2026-10-18T12:30:00.000000Z",
                state_revision=2147483647,
                fence_generation=2147483647,
                content_state="unavailable",
                unavailable_reason="expired",
            )
            value["capture"]["artifact_size"] = 2097152
            raw = cp.canonical_status_result_v1_2(
                cp.parse_untrusted_status_result_v1_2(vec.wire(value))
            )
            assert len(raw) < cp.MAX_RESULT_BYTES
            out = connect.CapabilityOutput(
                vec.ID, cp.RESULT_MEDIA_TYPE, "\x00" * 255, len(raw), sha256(raw).hexdigest(), raw
            )
            wrapped = _canonical_payload(
                connect.CapabilityResult((out,)).store_dict(), label="result"
            )
            assert len(wrapped.encode()) < MAX_ACTION_BYTES
        with pytest.raises(InvalidEffect):
            _canonical_payload({"body": "a" * MAX_ACTION_BYTES}, label="result")


@pytest.mark.parametrize(("before", "after"), [(1, 2), (2, 0.25), (10, 10)])
def test_dispatch_deadline(joint, tmp_path, monkeypatch, before, after):
    from types import SimpleNamespace

    import test_lead_custody_protocol as vec
    import v1e_sender

    # Inspect the deadline at each boundary, stopping before any socket opens.
    req = joint.cp.parse_untrusted_request(vec.wire(vec.request()))
    cap = joint.wire.capability(joint.wire.manifest(req.payload.route), 32123, "x" * 43)
    monkeypatch.setattr(v1e_sender, "time", SimpleNamespace(time_ns=lambda: 100))
    channel = SimpleNamespace(discovery_deadline=None)
    seen = []

    class Boundary:
        capability = cap

        def submit(self, job, body):
            seen.append(channel.discovery_deadline)
            raise TimeoutError

    def inspect():
        seen.append(channel.discovery_deadline)
        return Boundary()

    sender = joint.Sender(
        SimpleNamespace(path=tmp_path / "db"),
        None,
        None,
        inspect,
        channel,
        None,
        None,
        None,
        None,
    )
    budgets = iter([before, after])
    with pytest.raises(v1e_sender.LeadCaptureUnavailable):
        sender.exchange(req, lambda: next(budgets))
    start = 100 + min(int(before * 1e9), v1e_sender.WINDOW_NS)
    assert seen == [start, min(start, 100 + int(after * 1e9))]


@pytest.mark.parametrize(
    "scenario",
    [
        "refused_before_bind",
        "refused_after_bind",
        "missing_unbound",
        "missing_bound",
        "missing_committed",
    ],
)
def test_lookup_recovery(joint, queue, scenario):
    from datetime import datetime, timedelta

    from test_lead_custody_store import RESERVATION

    pair = joint.enroll(queue)
    fire = pair.sender.fire_id
    if scenario.startswith("refused"):
        trace, report = joint.run(pair, fault=scenario)
        assert trace == (["prepare", "status", "upload"], 1, False)
        assert report == ((0, 0, 0), [])
    elif scenario == "missing_unbound":
        joint.run(pair, fault="before_post")
    else:
        joint.run(pair, crash="bound" if scenario == "missing_bound" else "after_lead")
    ref, lead = queue.store.lead_delivery(fire)
    assert lead is None
    checks = ["get"]
    if scenario.startswith("missing"):
        # Model loss of the directory entry independently of the durable SQLite row.
        path = queue.store.path.parent / (str(ref.job_id) + ".job")
        path.rename(path.with_suffix(".unlinked"))
        checks = []
    checks.append("status")
    if scenario == "missing_committed":
        trace, (counts, refs) = joint.run(pair, body=None)
        assert trace == (checks + ["resume"], 0, False)
        assert counts == (1, 1, 1)
        assert queue.store.lead_delivery(fire) == (ref, refs[0].lead_id)
        return
    if scenario in ("refused_before_bind", "missing_unbound"):
        checks.append("status")
        deadline = datetime.fromisoformat(RESERVATION)
    else:
        deadline = ref.recovery_deadline
    pair.case["now"] = deadline - timedelta(microseconds=1)
    early, _ = joint.run(pair, body=None)
    assert queue.store.automation_fire(fire).state == "pending_dispatch"
    pair.case["now"] = deadline + timedelta(microseconds=1)
    trace, report = joint.run(pair, body=None)
    final = queue.store.automation_fire(fire)
    print("V1e lookup", scenario, early, trace, final.state, final.reason)
    assert early == (checks, 0, False)
    assert trace == (checks + ["settle"] + checks, 0, False)
    assert report == ((0, 0, 0), [])
    assert final.reason == "capture_lost"
    assert queue.store.lead_delivery(fire) == (ref, None)


@pytest.mark.parametrize("cut", ["after_prepare", "after_claim", "before_reference", "expiry_wait"])
def test_capture_cut(joint, queue, cut):
    from datetime import datetime

    from test_lead_custody_store import RESERVATION

    pair = joint.enroll(queue)
    fire = pair.sender.fire_id
    intent, _ = queue.store.lead_capture_intent(fire)
    trace, report = joint.run(pair, fault=cut)
    assert report == ((0, 0, 0), [])
    assert queue.store.lead_delivery(fire) is None
    started = cut in ("after_claim", "before_reference")
    assert queue.store.lead_capture_intent(fire) == (intent, started)
    if cut == "expiry_wait":
        assert trace == (["prepare", "status"], 0, False)
        return
    if started:
        pair.case["now"] = datetime.fromisoformat(RESERVATION)
        trace, after = joint.run(pair, body=None)
        assert trace == (["status", "settle", "status"], 0, False)
        assert queue.store.automation_fire(fire).reason == "capture_lost"
        assert after == report
    else:
        trace, (counts, refs) = joint.run(pair)
        assert trace == (["prepare", "status", "upload", "resume"], 1, False)
        assert counts == (1, 1, 1)
        assert queue.store.lead_delivery(fire)[1] == refs[0].lead_id


@pytest.mark.parametrize("cut", ["uncertain_settle", "lost_settle", "after_source"])
def test_settle_ack(joint, queue, cut):
    pair = joint.enroll(queue)
    fire = pair.sender.fire_id
    joint.run(pair, crash="bound")
    ref, _ = queue.store.lead_delivery(fire)
    pair.case["now"] = ref.recovery_deadline
    if cut == "after_source":
        trace, _ = joint.run(pair, body=None, crash=cut)
        assert trace[0][:3] == ["get", "status", "settle"]
        assert queue.store.automation_fire(fire).state == "pending_dispatch"
        trace, report = joint.run(pair, body=None)
        assert trace == (["get", "status"], 0, False)
    else:
        trace, report = joint.run(pair, body=None, fault=cut)
        assert trace == (["get", "status", "settle", "get", "status"], 0, False)
    assert report == ((0, 0, 0), [])
    assert queue.store.automation_fire(fire).reason == "capture_lost"


@pytest.mark.parametrize("damage", ["stamp", "request"])
@pytest.mark.parametrize("cut", ["after_lead", "bound"])
def test_damaged_metadata(joint, queue, cut, damage):
    from datetime import timedelta

    pair = joint.enroll(queue)
    fire = pair.sender.fire_id
    joint.run(pair, crash=cut)
    ref, lead = queue.store.lead_delivery(fire)
    assert lead is None
    path = queue.store.path.parent / (str(ref.job_id) + ".job")
    stamp, _, request = path.read_bytes().partition(b"\n")
    broken = b"wrong\n" + request if damage == "stamp" else stamp + b"\n{"
    path.write_bytes(broken)
    pair.case["now"] = ref.recovery_deadline + timedelta(seconds=1)
    trace, report = joint.run(pair, body=None)
    again, repeated = joint.run(pair, body=None)
    final = queue.store.automation_fire(fire)
    print("V1e damaged", cut, damage, trace, again, final.state, final.reason)
    if cut == "after_lead":
        assert trace == (["status", "resume"], 0, False)
        assert report[0] == (1, 1, 1)
        assert queue.store.lead_delivery(fire) == (ref, report[1][0].lead_id)
        assert final.state == "completed"
    else:
        assert trace == (["status", "settle", "status"], 0, False)
        assert report == ((0, 0, 0), [])
        assert queue.store.lead_delivery(fire) == (ref, None)
        assert final.reason == "capture_lost"
    assert again == "idle"
    assert repeated == report
    assert path.read_bytes() == broken


def test_discovery_failure_stays_pending(joint, queue):
    pair = joint.enroll(queue)
    fire = pair.sender.fire_id
    joint.run(pair, crash="after_lead")
    ref, _ = queue.store.lead_delivery(fire)
    trace, before = joint.run(pair, body=None, fault="discovery_error")
    assert trace == ([], 0, False)
    assert queue.store.automation_fire(fire).state == "pending_dispatch"
    assert queue.store.lead_delivery(fire) == (ref, None)
    trace, after = joint.run(pair, body=None)
    assert trace == (["get", "status", "resume"], 0, False)
    assert before == after
    assert queue.store.lead_delivery(fire) == (ref, before[1][0].lead_id)


def test_directory_sync(joint, monkeypatch, tmp_path):
    import stat
    from types import SimpleNamespace

    import test_lead_custody_protocol as vec
    import v1e_sender

    cap = joint.wire.capability(
        joint.wire.manifest(joint.cp.RouteReference.model_validate(vec.route())), 32123, "x" * 43
    )
    req = joint.cp.parse_untrusted_request(vec.wire(vec.request()))
    job, _ = joint.wire.prepare(cap, req)
    sender = joint.Sender(
        SimpleNamespace(path=tmp_path / "db"), None, None, None, None, None, None, None, None
    )
    seen = []
    sync = os.fsync

    def record(fd):
        seen.append(stat.S_ISDIR(os.fstat(fd).st_mode))
        sync(fd)

    monkeypatch.setattr(v1e_sender.os, "fsync", record)
    sender.freeze(job, req)
    sender.freeze(job, req)
    assert seen == ([False, True, True] if os.name == "posix" else [False])


def test_loopback_only(joint, monkeypatch):
    from types import SimpleNamespace

    def stop(code):
        raise SystemExit(code)

    # Synthetic audit events only. No resolver, socket or external destination.
    monkeypatch.setattr(joint, "os", SimpleNamespace(_exit=stop))
    for event in ("socket.connect", "socket.bind", "socket.sendto"):
        joint.network_audit(event, (None, ("127.0.0.1", 1)))
        for wrong in (("192.0.2.1", 1), ["127.0.0.1", 1]):
            with pytest.raises(SystemExit):
                joint.network_audit(event, (None, wrong))
    for event in ("socket.getaddrinfo", "socket.gethostbyname", "socket.gethostbyaddr"):
        joint.network_audit(event, ("127.0.0.1",))
        with pytest.raises(SystemExit):
            joint.network_audit(event, ("fixture.invalid",))
