"""Native existing-db qualification of the real NSIS publication boundary.

Ports the round-3 schema-34 frozen Store/native-lock/HTTP actor to Windows.
Uses public fixtures only; must run on an isolated Windows CI runner.
"""

from __future__ import annotations

import argparse
import hashlib
import json
import os
import re
import shutil
import sqlite3
import subprocess
import sys
import threading
import time
from contextlib import redirect_stderr, redirect_stdout
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path

from probe_windows_cutover_context import assert_standard_context, parse_tokens, token_profile
from smoke_packaged_engine import PackagedEngineRequestError, _request, _snapshot_admission_token
from windows_cutover_parity import installer_manifest
from windows_cutover_process_fixture import (
    ScheduledActor,
    deny_termination,
)
from windows_cutover_process_fixture import (
    run_standard_user_case as standard_case,
)
from windows_qualification_environment import powershell_environment, profile_environment_report
from windows_s4u_task_fixture import request_s4u_task

from eom_email_watcher.windows_engine_payload import RUNTIME_DIRECTORY, verify_packaged_runtime

PREDECESSOR = "43a850d8b00cddfdad2a767b7b27fc792707b010"
ROOT = Path(__file__).resolve().parents[1]


def _source_marker(database: Path) -> str | None:
    with sqlite3.connect(database) as db:
        if db.execute(
            "SELECT 1 FROM sqlite_schema WHERE type='table' AND name='maintenance_state'"
        ).fetchone() is None:
            return None
        record = db.execute(
            "SELECT value FROM maintenance_state WHERE key='source_lock_protocol'"
        ).fetchone()
        return None if record is None else record[0]


def prove_runtime_admission(
    engine: Path, database: Path, config: Path, folder: Path, environment: dict[str, str],
) -> dict[str, object]:
    """Run the real installed Store admission on the legacy database before qualification."""
    assert _source_marker(database) is None, "Expected an unqualified predecessor database"
    runtime = engine.with_name(RUNTIME_DIRECTORY)
    # This bundled timezone is a real installed file that the America/Chicago
    # fixture does not read during startup, leaving the verifier to reject damage.
    victim = runtime / "tzdata" / "zoneinfo" / "Antarctica" / "Troll"
    original = victim.read_bytes()
    extra = runtime / "ew-cutover-proof-extra.bin"

    def open_store(*, allow_unavailable: bool = False) -> tuple[str, float]:
        snapshot = _request(
            engine, config_path=config, operation="config.admission.snapshot", payload=None,
            working_directory=folder, environment=environment,
        )
        admission_token = _snapshot_admission_token(snapshot)
        start = time.perf_counter()
        outcome = "success"
        try:
            _request(
                engine, config_path=config, operation="host.operation_lock", payload=None,
                working_directory=folder, environment=environment,
                admission_token=admission_token,
            )
        except PackagedEngineRequestError as exc:
            if not allow_unavailable or exc.public_code != "connect_queue_unavailable":
                raise
            outcome = exc.public_code
        return outcome, time.perf_counter() - start

    damaged = {}
    for change in ("missing", "substituted", "extra"):
        if change == "missing":
            victim.unlink()
        elif change == "substituted":
            victim.write_bytes(b"substituted timezone fixture")
        else:
            with extra.open("xb") as stream:
                stream.write(b"unexpected runtime fixture")
        try:
            outcome, elapsed = open_store(allow_unavailable=True)
            marker = _source_marker(database)
            damaged[change] = {
                "outcome": outcome,
                "store_open_seconds": elapsed,
                "source_lock_protocol": marker,
            }
            assert marker is None, f"Damaged runtime qualified: {change}"
        finally:
            if change == "extra":
                extra.unlink()
            else:
                victim.write_bytes(original)

    verify_packaged_runtime(engine)
    _, accepted_seconds = open_store()
    assert _source_marker(database) == "source-stripe-v1", "Intact runtime did not qualify"
    return {"damaged_runtime": damaged, "accepted_store_open_seconds": accepted_seconds}


def package_program_paths(payload, hooks):
    """Resolve only NSIS OUTDIR aliases established by the packaged hooks."""
    saved = set(re.findall(r'(?m)^\s*StrCpy\s+(\$\w+)\s+"\$OUTDIR"\s*$', hooks))
    restored = set(re.findall(r'(?m)^\s*SetOutPath\s+"(\$\w+)"\s*$', hooks))
    aliases = saved & restored
    programs = set()
    for raw in payload:
        name = raw.replace("\\", "/")
        if not name.casefold().endswith(".exe"):
            continue
        if name.startswith("$PLUGINSDIR/"):
            continue
        parts = name.split("/")
        if parts[0] in aliases:
            parts = parts[1:]
        if not parts or any(p in {"", ".", ".."} or "$" in p or ":" in p for p in parts):
            raise ValueError("Unresolved installer program destination: " + raw)
        relative = "/".join(parts).casefold()
        if relative in programs:
            raise ValueError("Colliding installer program destinations: " + raw)
        programs.add(relative)
    return programs


def verify_package_programs(payload, catalog_lines, hooks, receipt_path):
    packaged_programs = package_program_paths(payload, hooks)
    assert catalog_lines[0] == "EW-PACKAGE-FILES-V1"
    catalog_programs = {
        name.replace("\\", "/").casefold()
        for name in catalog_lines[1:]
        if name.casefold().endswith(".exe") and not name.startswith("EW-APP-IMAGE|")
    }
    receipt_path.write_text(json.dumps({
        "package": sorted(packaged_programs), "catalog": sorted(catalog_programs),
    }, indent=2))
    assert catalog_programs == packaged_programs, (
        "Owned programs differ from the actual installer payload"
    )


def powershell(script: str, *, timeout: int = 40, **values: str) -> str:
    # Data travels through environment, never interpolated as PowerShell code.
    result = subprocess.run(
        ["powershell.exe", "-NoProfile", "-NonInteractive", "-Command", script],
        env=powershell_environment(dict(os.environ, **values)),
        capture_output=True,
        text=True,
        timeout=timeout,
    )
    if result.returncode:
        raise RuntimeError(result.stdout + result.stderr)
    return result.stdout.strip()


def probe_output(name, fallback):
    """CI selects the evidence root; a probe never writes into another probe."""
    destination = os.environ.get("EW_QUALIFICATION_TEST_OUTPUT")
    if not destination:
        return fallback
    path = Path(destination) / hashlib.sha256(name.encode()).hexdigest()[:24]
    path.mkdir(mode=0o700, parents=True, exist_ok=True)
    return path


def settle_case_cleanup(path, account, case, operations, *, primary=None):
    """Run all owners, keeping failure evidence even when earlier cleanup throws."""
    result = {"account": account, "case": case, "phase": "pending", "quiesced": False, "errors": []}
    result["primary_error"] = str(primary) if primary is not None else None
    try:
        path.write_text(json.dumps(result, indent=2))
    except Exception as error:
        result["errors"].append({"owner": "receipt", "error": str(error)})
    for owner, operation in operations:
        try:
            operation()
        except BaseException as error:
            result["errors"].append({"owner": owner, "error": str(error)})
    result["quiesced"] = not result["errors"]
    result["phase"] = "complete"
    path.write_text(json.dumps(result, indent=2))
    return result


def task_state(task, path):
    """Keep the original CIM observation/oracle; diagnose failures separately."""
    row = {"task": task, "phase": "query-enter", "outcome": "pending"}
    path.write_text(json.dumps(row, indent=2))
    started = time.monotonic()
    try:
        state = powershell("(Get-ScheduledTask -TaskName $env:EW_TASK).State", EW_TASK=task)
        row.update(outcome="returned", state=state)
        return state
    except Exception as error:
        row.update(outcome="timeout" if isinstance(error, subprocess.TimeoutExpired) else "error")
        row["error"] = str(error)
        for stream in ("stdout", "stderr"):
            value = getattr(error, stream, None)
            row[stream] = value.decode(errors="replace") if isinstance(value, bytes) else value
        try:
            row["direct_scheduler"] = powershell(
                "$ErrorActionPreference='Stop'; $s=New-Object -ComObject Schedule.Service; "
                "$s.Connect(); $t=$s.GetFolder('\\').GetTask($env:EW_TASK); "
                "@{State=$t.State; Enabled=$t.Enabled; LastTaskResult=$t.LastTaskResult} "
                "| ConvertTo-Json -Compress",
                timeout=10,
                EW_TASK=task,
            )
        except Exception as diagnostic:
            row["direct_scheduler_error"] = str(diagnostic)
        raise
    finally:
        row.update(phase="query-exit", elapsed_seconds=time.monotonic() - started)
        path.write_text(json.dumps(row, indent=2))


def wait_file(path: Path, process=None, *, observe=None):
    deadline = time.monotonic() + 40
    if observe is not None:
        observe(deadline)
    while not path.exists():
        if process is not None and process.poll() is not None:
            raise RuntimeError(f"Old actor exited before {path.name}: {process.returncode}")
        if time.monotonic() > deadline:
            raise TimeoutError(f"Missing fixture receipt: {path.name}")
        if observe is not None:
            observe(deadline)
        time.sleep(0.02)


def task_startup_observer(task, path):
    """Read the existing task inside the startup wait; never change its principal."""
    started, next_sample = time.monotonic(), float("-inf")
    rows = []
    code = r"""
$ErrorActionPreference='Stop'
$task=Get-ScheduledTask -TaskName $env:EW_TASK
$info=Get-ScheduledTaskInfo -TaskName $env:EW_TASK
@{
    State=[string]$task.State
    Principal=@{
        UserId=$task.Principal.UserId
        LogonType=[string]$task.Principal.LogonType
        RunLevel=[string]$task.Principal.RunLevel
    }
    LastTaskResult=$info.LastTaskResult
    NumberOfMissedRuns=$info.NumberOfMissedRuns
    LastRunTime=$info.LastRunTime.ToString('o')
    SessionId=[Diagnostics.Process]::GetCurrentProcess().SessionId
    CurrentUser=[Security.Principal.WindowsIdentity]::GetCurrent().Name
    Actions=@($task.Actions | ForEach-Object { @{ Execute=$_.Execute; Arguments=$_.Arguments } })
} | ConvertTo-Json -Depth 5 -Compress
"""

    def observe(deadline):
        nonlocal next_sample
        now = time.monotonic()
        if now < next_sample or now >= deadline:
            return
        row = {"elapsed_seconds": now - started}
        try:
            row["snapshot"] = json.loads(
                powershell(code, timeout=min(5, deadline - now), EW_TASK=task)
            )
        except (RuntimeError, OSError, subprocess.TimeoutExpired, json.JSONDecodeError) as error:
            key = (
                "deadline_truncation"
                if isinstance(error, subprocess.TimeoutExpired) and deadline - now < 5
                else "read_error"
            )
            row[key] = str(error)
            row["error_type"] = type(error).__name__
        rows.append(row)
        path.write_text(json.dumps(rows, indent=2))
        next_sample = time.monotonic() + 1

    return observe


def phase_outcomes(attempt: Path) -> dict:
    phases = {}
    for path in attempt.glob("eom-email-watcher-cutover-*.log"):
        text = path.read_text(encoding="utf-8-sig", errors="replace")
        for match in re.finditer(r"^phase=(Name|Pre|Post) exit=(\S+)", text, re.MULTILINE):
            phase, code = match.groups()
            phases.setdefault(phase, []).append(code)
    (attempt / "installer.phases.json").write_text(json.dumps(phases, indent=2))
    if phases.get("Post"):
        assert phases.get("Pre") == ["0"], "Post ran without a successful Pre"
    return phases


def run_installer(
    installer: Path, installation: Path, folder: Path, label: str, *, update: bool = True
):
    attempt = folder / label
    attempt.mkdir(mode=0o700)
    result = subprocess.run(
        [str(installer), "/S", *(["/UPDATE"] if update else []), "/D=" + str(installation)],
        capture_output=True,
        timeout=240,
        env=powershell_environment(TEMP=str(attempt), TMP=str(attempt)),
    )
    (attempt / "installer.stdout").write_bytes(result.stdout)
    (attempt / "installer.stderr").write_bytes(result.stderr)
    phase_outcomes(attempt)
    return result, attempt


def isolated_environment(root: Path):
    environment = powershell_environment()
    for key in ("PYTHONHOME", "PYTHONPATH", "STATE_DIRECTORY"):
        environment.pop(key, None)
    for key in ("APPDATA", "HOME", "LOCALAPPDATA", "USERPROFILE", "XDG_CONFIG_HOME"):
        environment[key] = str(root)
    environment["XDG_STATE_HOME"] = str(root / "state")
    return environment


def build_old_actor(predecessor: Path, output: Path, keyring: Path | None = None):
    actual = subprocess.check_output(
        ["git", "rev-parse", "HEAD"],
        cwd=predecessor,
        text=True,
    ).strip()
    if actual != PREDECESSOR:
        raise RuntimeError("The predecessor checkout is not the frozen schema-34 revision")
    build = output / "build"
    environment = dict(os.environ, PYTHONPATH=str(predecessor / "src"))
    command = [
        sys.executable,
        "-m",
        "PyInstaller",
        "--noconfirm",
        "--onefile",
        "--name",
        "legacy-source-owner",
        "--collect-all",
        "tzdata",
        "--paths",
        str(predecessor / "src"),
        "--distpath",
        str(build / "dist"),
        "--workpath",
        str(build / "work"),
        "--specpath",
        str(build),
    ]
    if keyring is not None:
        canonical = output / "connect-entitlement-keyring.json"
        shutil.copy2(keyring, canonical)
        command.extend(["--add-data", f"{canonical}{os.pathsep}connect_automate_data"])
    command.append(str(ROOT / "scripts/windows_cutover_legacy_actor.py"))
    subprocess.run(
        command,
        env=environment,
        check=True,
    )
    binary = build / "dist/legacy-source-owner.exe"
    content = binary.read_bytes()
    pe_offset = int.from_bytes(content[60:64], "little")
    assert content[pe_offset : pe_offset + 4] == b"PE\0\0"
    assert int.from_bytes(content[pe_offset + 4 : pe_offset + 6], "little") == 0x8664, (
        "Installer proof requires running x64 predecessor images"
    )
    return binary


def run_case(
    output: Path, installer: Path, new_engine: Path, old_actor: Path, case: str,
    *, registered_task=None,
):
    if case == "old-then-new":
        assert_standard_context(
            token_profile([os.getpid()], output / "standard-user-profile"),
            required_roles={"diagnostic-probe", "stop-host-entry"},
            required_pids={os.getpid()},
        )
    folder = output / case
    folder.mkdir(mode=0o700)
    installation = folder / "installed"
    installation.mkdir(exist_ok=True)
    private = folder / "private"
    private.mkdir(mode=0o700)
    database = private / "mail.sqlite3"
    config = private / "config.toml"
    config.write_text(
        'timezone = "America/Chicago"\n'
        f'database_file = "{database.as_posix()}"\n'
        'model_base_url = "http://127.0.0.1:9/v1"\n'
        'model_name = "public-fixture"\nmodel_require_auth = false\n'
        "notifications_enabled = false\n",
        encoding="utf-8",
    )
    config.chmod(0o600)
    environment = isolated_environment(private)
    engine = installation / "eom-mail-engine.exe"
    desktop = installation / "eom-email-watcher-desktop.exe"
    for path in (engine, desktop):
        shutil.copy2(old_actor, path)
    posted, release = threading.Event(), threading.Event()
    posts = []

    class Handler(BaseHTTPRequestHandler):
        def do_POST(self):
            self.rfile.read(int(self.headers["Content-Length"]))
            posts.append(self.path)
            posted.set()
            release.wait(150)
            try:
                self.send_response(200)
                self.end_headers()
                self.wfile.write(b"public-result")
            except (ConnectionError, OSError):
                pass  # Installer terminated the old client; preserve the POST count.

        def log_message(self, *args):
            pass

    server = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
    worker = threading.Thread(target=server.serve_forever, daemon=True)
    worker.start()
    endpoint = f"http://127.0.0.1:{server.server_port}/public-job"
    trigger = folder / "resume-old"
    actors = []
    handles = []
    task = registered_task or ("EW-Cutover-" + case + "-" + str(os.getpid()))
    registered = False
    scheduled = None
    task_control = None

    def command(path, ready, mode):
        return [str(path), str(database), str(ready), str(trigger), endpoint, mode]

    def start(path, name, mode):
        ready = folder / (name + ".ready")
        log = (folder / (name + ".log")).open("w", encoding="utf-8")
        handles.append(log)
        process = subprocess.Popen(
            command(path, ready, mode), env=environment, stdout=log, stderr=subprocess.STDOUT
        )
        actors.append(process)
        wait_file(ready, process)
        return process

    try:
        subprocess.run(
            command(engine, folder / "seed.ready", "seed"), env=environment, check=True, timeout=60
        )
        with sqlite3.connect(database) as db:
            assert db.execute("PRAGMA user_version").fetchone()[0] == 34
        first = start(engine, "sidecar", "held" if case == "old-then-new" else "idle")
        second = start(desktop, "desktop", "idle")
        if case == "old-then-new":
            assert posted.wait(15)
        task_ready = folder / "scheduled.ready"
        task_args = subprocess.list2cmdline(command(engine, task_ready, "idle")[1:])
        registered = True  # A partial registration still belongs to cleanup.
        if case == "old-then-new":
            assert registered_task, "Standard case requires its elevated S4U fixture owner"
            task_control = request_s4u_task(
                output, task, engine, command(engine, task_ready, "idle")[1:], powershell,
            )
            powershell("Start-ScheduledTask -TaskName $env:EW_TASK", EW_TASK=task)
        else:
            powershell(
                "$ErrorActionPreference='Stop'; "
                "$a=New-ScheduledTaskAction -Execute $env:EW_ENGINE -Argument $env:EW_ARGS; "
                "$t=New-ScheduledTaskTrigger -Once -At (Get-Date).AddDays(1); "
                "Register-ScheduledTask -TaskName $env:EW_TASK -Action $a -Trigger $t | Out-Null; "
                "Start-ScheduledTask -TaskName $env:EW_TASK",
                EW_ENGINE=str(engine), EW_ARGS=task_args, EW_TASK=task,
            )
        wait_file(
            task_ready, observe=task_startup_observer(task, folder / "scheduled-task-state.json")
        )
        scheduled_pid = int(task_ready.with_suffix(".pid").read_text())
        scheduled = ScheduledActor(scheduled_pid)
        if case == "old-then-new":
            scheduled_profile = token_profile([scheduled_pid], folder / "scheduled-actor-profile")
            assert_standard_context(
                scheduled_profile,
                required_roles={"diagnostic-probe"},
                required_pids={scheduled_pid},
            )
        if case == "new-then-old":
            # The new image opens first without a lifecycle receipt. It must
            # keep the legacy protocol and allow ordinary reads, not qualify.
            view = _request(
                new_engine,
                config_path=config,
                operation="mail.accounts.list",
                payload=None,
                working_directory=folder,
                environment=environment,
            )
            assert "upgrade pending" in view["data"]["accounts"][0]["source_lock_notice"]
            late_ready = folder / "late-old.ready"
            late = subprocess.run(
                command(engine, late_ready, "idle"),
                env=environment,
                capture_output=True,
                text=True,
                timeout=60,
            )
            assert late.returncode != 0 and "newer than supported" in late.stderr
            assert not late_ready.exists() and not posts
        if case == "unknown-image":
            prior_digest = hashlib.sha256(engine.read_bytes()).hexdigest()
            unknown_image = installation / "not-from-package.exe"
            shutil.copy2(old_actor, unknown_image)
            unknown_ready = folder / "unknown.ready"
            unknown = subprocess.Popen(
                command(unknown_image, unknown_ready, "idle"), env=environment
            )
            actors.append(unknown)
            wait_file(unknown_ready, unknown)
            refusal, attempt = run_installer(installer, installation, folder, "unknown-refusal")
            (folder / "installer.unknown.stdout").write_bytes(refusal.stdout)
            (folder / "installer.unknown.stderr").write_bytes(refusal.stderr)
            assert refusal.returncode != 0, "Unknown image was admitted"
            assert unknown.poll() is None and first.poll() is None and second.poll() is None
            assert hashlib.sha256(engine.read_bytes()).hexdigest() == prior_digest
            assert not (installation / "windows-source-cutover-v1.json").exists()
            assert task_state(task, folder / "task-state-query.json") == "Ready"
            transcripts = "\n".join(
                p.read_text(encoding="utf-8-sig", errors="replace")
                for p in attempt.glob("cutover-*-Pre-*.txt")
            )
            assert "Unknown installation image: " + str(unknown_image) in transcripts
            return {"case": case, "result": "PASS", "unknown_survived_refusal": True}
        if case == "old-then-new":
            # A real installed owner survives the stop attempt. Refusal must
            # leave bytes intact; restoring permissions admits the same update.
            prior_digest = hashlib.sha256(engine.read_bytes()).hexdigest()
            with deny_termination(first):
                actor_profile = token_profile(
                    [os.getpid(), first.pid], folder / "protected-actor-profile"
                )
                assert_standard_context(
                    actor_profile,
                    required_roles={"diagnostic-probe", "stop-host-entry"},
                    required_pids={os.getpid(), first.pid},
                )
                refusal, attempt = run_installer(
                    installer, installation, folder, "protected-refusal"
                )
                (folder / "installer.refusal.stdout").write_bytes(refusal.stdout)
                (folder / "installer.refusal.stderr").write_bytes(refusal.stderr)
                restored_state = task_state(task, folder / "task-state-query.json")
                pending = installation / "windows-cutover-pending-v1.json"
                observed = {
                    "installer_exit": refusal.returncode,
                    "protected_pid": first.pid,
                    "protected_actor_profile": actor_profile,
                    "task_state": restored_state,
                    "pending": pending.read_text(encoding="utf-8-sig")
                    if pending.exists()
                    else None,
                    "diagnostic_files": sorted(p.name for p in folder.glob("*cutover*")),
                }
                (folder / "installer.refusal.state.json").write_text(json.dumps(observed, indent=2))
                print("REFUSAL_OBSERVED", json.dumps(observed), flush=True)
                transcripts = "\n".join(
                    p.read_text(encoding="utf-8-sig", errors="replace")
                    for p in attempt.glob("cutover-*-Pre-*.txt")
                )
                observed["stopping_pids"] = [
                    int(value)
                    for value in re.findall(r"Cutover stopping process=(\d+)", transcripts)
                ]
                observed["protected_pid_selected"] = first.pid in observed["stopping_pids"]
                observed["stop_tokens"] = parse_tokens(transcripts)
                (folder / "installer.refusal.state.json").write_text(json.dumps(observed, indent=2))
                print("REFUSAL_CONTEXT", json.dumps(observed), flush=True)
                assert_standard_context(
                    observed["stop_tokens"],
                    required_roles={
                        "installer",
                        "stop-host-entry",
                        "stop-host-before-handle",
                        "actor-before-stop",
                    },
                    required_pids={first.pid},
                )
                assert f"failure-stage=process-stop process={first.pid} code=5" in transcripts, (
                    "Refusal was not caused by the protected owner's access-denied stop"
                )
                assert refusal.returncode != 0, "Installer accepted an unquiesced owner"
                assert first.poll() is None, "Protected old owner did not survive"
                assert hashlib.sha256(engine.read_bytes()).hexdigest() == prior_digest
                assert not (installation / "windows-source-cutover-v1.json").exists()
                assert restored_state == "Ready", observed
        install, attempt = run_installer(installer, installation, folder, "successful-update")
        (folder / "installer.stdout").write_bytes(install.stdout)
        (folder / "installer.stderr").write_bytes(install.stderr)
        if case == "old-then-new":
            retry_tokens = parse_tokens(
                "\n".join(
                    p.read_text(encoding="utf-8-sig", errors="replace")
                    for p in attempt.glob("cutover-*-Pre-*.txt")
                )
            )
            assert_standard_context(
                retry_tokens,
                required_roles={
                    "installer",
                    "stop-host-entry",
                    "stop-host-before-terminate",
                    "actor-before-stop",
                },
                required_pids={first.pid},
            )
        assert install.returncode == 0, install.returncode
        first.wait(timeout=10)
        second.wait(timeout=10)
        assert first.returncode != 0 and second.returncode != 0
        restored_state = task_state(task, folder / "task-state-query.json")
        assert restored_state == "Ready", restored_state
        assert (
            hashlib.sha256(engine.read_bytes()).digest()
            == hashlib.sha256(new_engine.read_bytes()).digest()
        )
        receipt = json.loads(
            (installation / "windows-source-cutover-v1.json").read_text(encoding="utf-8-sig")
        )
        assert receipt["engine_sha256"] == hashlib.sha256(engine.read_bytes()).hexdigest()
        verify_packaged_runtime(engine)
        installed_catalog = installation / "windows-package-files-v1.txt"
        assert (
            receipt["program_catalog_sha256"]
            == hashlib.sha256(installed_catalog.read_bytes()).hexdigest()
        )
        payload = installer_manifest(installer, folder / "package-payload")
        catalog_lines = installed_catalog.read_text(encoding="utf-16").splitlines()
        verify_package_programs(
            payload, catalog_lines, (ROOT / "desktop/src-tauri/windows/hooks.nsh").read_text(),
            folder / "package-programs.json",
        )
        runtime_admission = (
            prove_runtime_admission(engine, database, config, folder, environment)
            if case == "old-then-new" else None
        )
        view = _request(
            engine,
            config_path=config,
            operation="mail.accounts.list",
            payload=None,
            working_directory=folder,
            environment=environment,
        )
        assert view["data"]["accounts"][0]["source_lock_notice"] is None
        _request(
            engine,
            config_path=config,
            operation="health.get",
            payload=None,
            working_directory=folder,
            environment=environment,
        )
        with sqlite3.connect(database) as db:
            assert db.execute("PRAGMA user_version").fetchone()[0] == 36
            for table in (
                "message_removal_requests", "message_removal_intents", "message_removal_targets"
            ):
                assert db.execute(f"SELECT COUNT(*) FROM {table}").fetchone()[0] == 0
            assert db.execute("PRAGMA foreign_key_check").fetchall() == []
            assert (
                db.execute(
                    "SELECT value FROM maintenance_state WHERE key='source_lock_protocol'"
                ).fetchone()[0]
                == "source-stripe-v1"
            )
            assert db.execute("SELECT COUNT(*) FROM cutover_probe_outcomes").fetchone()[0] == 0
        # Trigger all old idle actors after marker publication. They were killed,
        # so no late legacy lock, POST or stale completion can appear.
        trigger.write_text("resume", encoding="ascii")
        release.set()
        server.shutdown()
        server.server_close()
        worker.join(5)
        assert len(posts) == (1 if case == "old-then-new" else 0), posts
        return {
            "case": case,
            "result": "PASS",
            "pre_cutover_posts": len(posts),
            "task_restored": restored_state,
            "installed_sha256": receipt["engine_sha256"],
            "installer_refusal_then_retry": case == "old-then-new",
            "task_control": task_control,
            "runtime_admission": runtime_admission,
        }
    finally:
        operations = []
        if registered:
            for action in ("Stop", "Unregister"):
                script = action + "-ScheduledTask -TaskName $env:EW_TASK -ErrorAction Stop"
                if action == "Unregister":
                    script += " -Confirm:$false"
                else:
                    script += (
                        "; $s=New-Object -ComObject Schedule.Service; $s.Connect(); "
                        "$t=$s.GetFolder('\\').GetTask($env:EW_TASK); "
                        "if ($t.GetInstances(0).Count -ne 0) { "
                        "throw 'Scheduled instances remain live' }"
                    )
                operations.append(
                    (action + " task", lambda code=script: powershell(code, EW_TASK=task))
                )

            def settle_scheduled():
                if scheduled is None:
                    raise RuntimeError("Scheduled actor handle was never established")
                scheduled.settle()

            operations.append(("scheduled actor", settle_scheduled))
        for process in actors:

            def settle_actor(actor=process):
                if actor.poll() is None:
                    subprocess.run(
                        ["taskkill", "/PID", str(actor.pid), "/T", "/F"],
                        check=True,
                        timeout=10,
                    )
                actor.wait(timeout=10)

            operations.append(("actor " + str(process.pid), settle_actor))
        operations.extend(("log", log.close) for log in handles)
        operations.extend(
            [
                ("release", release.set),
                ("server shutdown", server.shutdown),
                ("server close", server.server_close),
            ]
        )
        cleanup = settle_case_cleanup(
            folder / "case-cleanup.json",
            os.environ.get("USERNAME", ""),
            case,
            operations,
            primary=sys.exception(),
        )
        if cleanup["errors"]:
            raise RuntimeError("Case cleanup incomplete: " + json.dumps(cleanup["errors"]))


def run_standard_user_case(output, installer, engine, actor):
    return standard_case(output, installer, engine, actor, powershell)


def run_cases(output, installer, engine, actor):
    return [
        run_case(output, installer, engine, actor, "unknown-image"),
        run_standard_user_case(output, installer, engine, actor),
        run_case(output, installer, engine, actor, "new-then-old"),
    ]


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument("installer", type=Path)
    parser.add_argument("engine", type=Path)
    parser.add_argument("predecessor", type=Path)
    parser.add_argument("output", type=Path)
    parser.add_argument("--case", choices=["old-then-new"])
    parser.add_argument("--actor", type=Path)
    parser.add_argument("--tool-directory", type=Path)
    parser.add_argument("--registered-task")
    parser.add_argument("--timeout-probe", action="store_true")
    parser.add_argument("--orphan-probe", action="store_true")
    args = parser.parse_args()
    if os.name != "nt":
        parser.error("This qualification requires native Windows")
    args.output.mkdir(parents=True, mode=0o700, exist_ok=True)
    if args.case:
        if args.actor is None:
            parser.error("Standard-user child requires the prebuilt frozen actor")
        with (
            (args.output / "standard-user.stdout.log").open("w") as stdout,
            (args.output / "standard-user.stderr.log").open("w") as stderr,
            redirect_stdout(stdout),
            redirect_stderr(stderr),
        ):
            try:
                profile = profile_environment_report()
                (args.output / "standard-user-profile.json").write_text(
                    json.dumps(profile, indent=2)
                )
                if args.tool_directory is None:
                    parser.error("Standard-user child requires the explicit fixture tool directory")
                # Add only the measured extraction tool, never the administrator's PATH.
                os.environ["PATH"] = (
                    os.environ.get("PATH", "") + os.pathsep + str(args.tool_directory)
                )
                if args.timeout_probe or args.orphan_probe:
                    scope = args.output / "old-then-new"
                    scope.mkdir(mode=0o700)
                    settle_case_cleanup(
                        scope / "case-cleanup.json",
                        os.environ["USERNAME"],
                        "old-then-new",
                        [],
                    )
                    probe = subprocess.Popen([sys.executable, "-c", "import time; time.sleep(120)"])
                    if args.orphan_probe:
                        (args.output / "orphan-actor.json").write_text(
                            json.dumps({"pid": probe.pid})
                        )
                        raise RuntimeError("Public early-cleanup failure with a live descendant")
                    with deny_termination(probe):
                        (args.output / "timeout-protected-actor.json").write_text(
                            json.dumps({"pid": probe.pid})
                        )
                        time.sleep(120)  # Native launcher times out and kills this protected tree.
                    raise RuntimeError("Timeout probe was not interrupted")
                result = run_case(
                    args.output.resolve(),
                    args.installer.resolve(),
                    args.engine.resolve(),
                    args.actor.resolve(),
                    args.case,
                    registered_task=args.registered_task,
                )
                (args.output / "standard-user-result.json").write_text(json.dumps(result, indent=2))
                print(json.dumps(result, indent=2))
            except BaseException:
                import traceback

                traceback.print_exc()
                raise
        return
    actor = build_old_actor(args.predecessor.resolve(), args.output.resolve())
    results = run_cases(
        args.output.resolve(), args.installer.resolve(), args.engine.resolve(), actor
    )
    receipt = {
        "predecessor": PREDECESSOR,
        "platform": sys.platform,
        "python": sys.version,
        "legacy_actor_sha256": hashlib.sha256(actor.read_bytes()).hexdigest(),
        "cases": results,
        "limits": (
            "Public frozen Store/native-lock/HTTP actors, not live vendor mail or "
            "live licences. Native Watcher/capture/retention/Connect integration "
            "tests run separately in this same CI job."
        ),
    }
    path = args.output / "qualification.json"
    path.write_text(json.dumps(receipt, indent=2) + "\n", encoding="utf-8")
    path.chmod(0o600)
    print(json.dumps(receipt, indent=2))


if __name__ == "__main__":
    main()
