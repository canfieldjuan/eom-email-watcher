import json

import pytest
from startup_timing import captured_startup, classify, within_dll_budget


@pytest.mark.parametrize("ticks,expected", [(0, True), (2500, True), (2501, False), (-1, False)])
def test_two_and_a_half_second_dll_boundary(ticks, expected):
    assert within_dll_budget(ticks, 1000) is expected


def make_capture(tmp_path, name, *, timeout=False, wait_ticks=2500, others=3, lost=0):
    folder = tmp_path / name
    folder.mkdir()
    finished = "child_wait_timeout" if timeout else "success"
    declared = "engine_timeout" if timeout else "success"
    launch = {
        "desktop_pid": 42,
        "refresh": [f"startup refresh: {declared}"],
        "config_sha256": "fixture-config",
        "original_database_sha256": "fixture-db",
        "diagnostic_desktop_sha256": "shared-host",
    }
    phases = []
    processes = []
    operations = [
        "config.admission.compare",
        "host.operation_lock",
        "connect.queue.pump",
        "inbox.conversations.query",
        "config.admission.compare",
    ]
    cohort_ids = {1, 5, *range(2, 2 + others)}
    for pid, operation in enumerate(operations, 1):
        if pid not in cohort_ids:
            continue
        start = 100 if pid == 1 else 1000 + pid
        dispatch = start + 10
        end = dispatch + (5000 if pid == 5 and timeout else 4000 if pid != 1 else 500)
        load = dispatch + (wait_ticks if pid != 1 else -5)
        outcome = finished if pid == 5 else "success"
        phases.extend(
            [
                f"startup proof: {pid} {operation} before_spawn 0 {start - 1} 0",
                f"startup proof: {pid} {operation} spawned {pid} {start + 1} 0",
                f"startup proof: {pid} {operation} stdin_dispatched {pid} {dispatch} 5000000000",
                f"startup proof: {pid} {operation} {outcome} {pid} {end} 0",
            ]
        )
        processes.append(
            {
                "Pid": pid,
                "ParentPid": 42,
                "ParentStartQpc": None,
                "Direct": True,
                "StartQpc": start,
                "StopQpc": end,
                "PythonImageQpc": load if not timeout else None,
            }
        )
        if timeout:
            processes.append(
                {
                    "Pid": pid + 50,
                    "ParentPid": pid,
                    "ParentStartQpc": start,
                    "Direct": False,
                    "StartQpc": start + 3,
                    "StopQpc": end,
                    "PythonImageQpc": load,
                }
            )
    (folder / "launch.json").write_text(json.dumps(launch), encoding="utf-8")
    (folder / "host-phases.txt").write_text("\n".join(phases), encoding="utf-8")
    (folder / "engine-delay.json").write_text(
        json.dumps(
            {
                "DesktopPid": 42,
                "KernelEventsLost": lost,
                "Processes": processes,
                "QpcFrequency": 1000,
            }
        ),
        encoding="utf-8",
    )
    return folder


@pytest.mark.parametrize(
    "wait_ticks,others,verdict",
    [(2500, 3, "pass:"), (2501, 3, "fail:"), (2500, 2, "inconclusive:")],
)
def test_matched_capture_uses_child_and_primary_dll_loads(tmp_path, wait_ticks, others, verdict):
    baseline = captured_startup(make_capture(tmp_path, "baseline", timeout=True, wait_ticks=3100))
    candidate = captured_startup(
        make_capture(tmp_path, "candidate", wait_ticks=wait_ticks, others=others)
    )
    assert baseline["refresh"]["dll_wait_ms"] == 3100
    assert candidate["refresh"]["dll_wait_ms"] == wait_ticks
    assert candidate["serial"]["dll_wait_ms"] == 0
    assert classify(baseline, candidate).startswith(verdict)


def test_capture_with_lost_events_is_inconclusive(tmp_path):
    with pytest.raises(ValueError, match="cannot be attributed"):
        captured_startup(make_capture(tmp_path, "lost", lost=1))
