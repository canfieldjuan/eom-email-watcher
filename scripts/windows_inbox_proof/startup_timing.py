"""Attribute ordinary startup timing to the exact processes observed on the runner."""

import argparse
import json
from collections import Counter, defaultdict
from pathlib import Path

COMPARE = "config.admission.compare"
TERMINAL_PHASES = {"success", "child_wait_timeout", "collection_timeout"}


def within_dll_budget(wait_ticks: int, frequency: int) -> bool:
    return 0 <= wait_ticks * 2 <= frequency * 5


def host_phases(path: Path) -> dict[int, dict]:
    requests = {}
    for line in path.read_text(encoding="utf-8-sig").splitlines():
        request_id, operation, phase, pid, tick, budget = line.removeprefix(
            "startup proof: "
        ).split()
        request = requests.setdefault(int(request_id), {"operation": operation, "phases": {}})
        phases = request["phases"]
        if request["operation"] != operation or phase in phases:
            raise ValueError("Conflicting request phases")
        phases[phase] = (int(pid), int(tick), int(budget))
    return requests


def captured_startup(folder: Path) -> dict:
    launch = json.loads((folder / "launch.json").read_text(encoding="utf-8-sig"))
    kernel = json.loads((folder / "engine-delay.json").read_text(encoding="utf-8-sig"))
    frequency = kernel["QpcFrequency"]
    if (
        kernel["KernelEventsLost"]
        or kernel["DesktopPid"] != launch["desktop_pid"]
        or frequency <= 0
    ):
        raise ValueError("Kernel capture cannot be attributed to this desktop and clock")

    direct = defaultdict(list)
    descendants = defaultdict(list)
    for image in kernel["Processes"]:
        if image["Direct"]:
            direct[image["Pid"]].append(image)
        else:
            descendants[image["ParentPid"], image["ParentStartQpc"]].append(image)

    observed = {}
    processes = set()
    for request_id, request in host_phases(folder / "host-phases.txt").items():
        phases = request["phases"]
        if "stdin_dispatched" not in phases:
            continue
        pid, dispatch, budget = phases["stdin_dispatched"]
        _, before_spawn, _ = phases["before_spawn"]
        spawned_pid, spawned, _ = phases["spawned"]
        matches = [p for p in direct[pid] if before_spawn <= p["StartQpc"] <= spawned <= dispatch]
        if pid != spawned_pid or len(matches) != 1:
            raise ValueError(
                f"Request {request_id} has no unique primary process on the host clock"
            )
        (primary,) = matches
        identity = (pid, primary["StartQpc"])
        if identity in processes:
            raise ValueError("Primary process was attributed to multiple requests")
        processes.add(identity)
        dll_loads = []
        unvisited = [primary]
        while unvisited:
            process = unvisited.pop()
            load = process["PythonImageQpc"]
            if load is not None:
                stop = process["StopQpc"]
                if load < process["StartQpc"] or (stop is not None and load > stop):
                    raise ValueError("Python DLL timestamp is outside its process lifetime")
                dll_loads.append(load)
            unvisited.extend(descendants[process["Pid"], process["StartQpc"]])
        terminal = [(phase, phases[phase][1]) for phase in TERMINAL_PHASES if phase in phases]
        if len(terminal) > 1:
            raise ValueError("Request has multiple terminal phases")
        outcome, finished = terminal[0] if terminal else ("unobserved", None)
        if finished is not None and finished < dispatch:
            raise ValueError("Host terminal phase precedes dispatch")
        wait = max(0, min(dll_loads) - dispatch) if dll_loads else None
        observed[identity] = {
            "request_id": request_id,
            "operation": request["operation"],
            "pid": pid,
            "process_start_qpc": primary["StartQpc"],
            "dispatch_qpc": dispatch,
            "effective_timeout_ns": budget,
            "outcome": outcome,
            "dll_wait_ms": wait * 1000 / frequency if wait is not None else None,
            "dll_within_budget": within_dll_budget(wait, frequency) if wait is not None else None,
            "headroom_ms": (
                budget / 1_000_000 - (finished - dispatch) * 1000 / frequency
                if budget and finished is not None
                else None
            ),
        }

    compares = sorted(
        (row for row in observed.values() if row["operation"] == COMPARE),
        key=lambda row: row["dispatch_qpc"],
    )
    if len(compares) < 2 or not launch["refresh"]:
        raise ValueError("Serial and refresh comparisons were not both observed")
    serial, refresh = compares[:2]
    at_dispatch = refresh["dispatch_qpc"]
    cohort = []
    for entries in direct.values():
        for item in entries:
            if item["StartQpc"] <= at_dispatch and (
                item["StopQpc"] is None or item["StopQpc"] >= at_dispatch
            ):
                identity = item["Pid"], item["StartQpc"]
                if identity not in observed:
                    raise ValueError("An overlapping process has no attributed host request")
                cohort.append(observed[identity])
    return {
        "launch": launch,
        "serial": serial,
        "refresh": refresh,
        "cohort": sorted(cohort, key=lambda row: row["process_start_qpc"]),
    }


def classify(baseline: dict, candidate: dict) -> str:
    matched = ("config_sha256", "original_database_sha256", "diagnostic_desktop_sha256")
    if any(baseline["launch"][key] != candidate["launch"][key] for key in matched):
        return "inconclusive: host or fixture identity differs"
    if baseline["serial"]["outcome"] != "success" or candidate["serial"]["outcome"] != "success":
        return "inconclusive: serial comparison control did not succeed"
    if baseline["refresh"]["outcome"] not in {"child_wait_timeout", "collection_timeout"} or (
        baseline["launch"]["refresh"][0] != "startup refresh: engine_timeout"
    ):
        return "inconclusive: original refresh timeout did not reproduce"
    base_cohort = Counter(row["operation"] for row in baseline["cohort"])
    candidate_cohort = Counter(row["operation"] for row in candidate["cohort"])
    if base_cohort.total() != 4 or base_cohort != candidate_cohort or "unlabelled" in base_cohort:
        return "inconclusive: coordinated four-request comparison is needed"
    if any(
        row["dll_within_budget"] is None for arm in (baseline, candidate) for row in arm["cohort"]
    ):
        return "inconclusive: required Python DLL timestamp missing"
    if any(
        arm["refresh"]["effective_timeout_ns"] != 5_000_000_000 for arm in (baseline, candidate)
    ):
        return "inconclusive: comparison deadline differs from the accepted deadline"
    if (
        candidate["refresh"]["outcome"] != "success"
        or candidate["launch"]["refresh"][0] != "startup refresh: success"
        or candidate["refresh"]["headroom_ms"] <= 0
        or any(not row["dll_within_budget"] for row in candidate["cohort"])
    ):
        return "fail: candidate did not meet startup timing criteria"
    return "pass: ordinary startup reproduced and repaired the timeout"


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("evidence", type=Path)
    root = parser.parse_args().evidence
    arms = {}
    try:
        for name in ("baseline", "candidate"):
            arms[name] = captured_startup(root / name)
        verdict = classify(arms["baseline"], arms["candidate"])
    except (OSError, ValueError, KeyError) as error:
        verdict = f"inconclusive: {error}"
    result = json.dumps({"verdict": verdict, **arms}, indent=2) + "\n"
    (root / "startup-timing.json").write_text(result, encoding="utf-8")
    print(verdict)


if __name__ == "__main__":
    main()
