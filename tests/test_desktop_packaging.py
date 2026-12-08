from __future__ import annotations

import base64
import importlib.util
import json
import os
import shutil
import stat
import subprocess
from pathlib import Path
from types import ModuleType

import pytest

from eom_email_watcher import windows_engine_payload


def _load_builder() -> ModuleType:
    path = Path(__file__).parents[1] / "scripts" / "build_desktop_sidecar.py"
    spec = importlib.util.spec_from_file_location("build_desktop_sidecar", path)
    if spec is None or spec.loader is None:
        raise RuntimeError("Unable to load desktop sidecar builder")
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


build_desktop_sidecar = _load_builder()


@pytest.fixture(scope="module")
def desktop_build_script(tmp_path_factory: pytest.TempPathFactory) -> Path:
    """Execute the real build owner; stub only Tauri's resource-generation work."""
    directory = tmp_path_factory.mktemp("desktop-build-owner")
    dependency = directory / "tauri_build.rs"
    dependency.write_text('pub fn build() { println!("TAURI_BUILD_CALLED"); }\n')
    library = directory / "libtauri_build.rlib"
    binary = directory / ("build-script.exe" if os.name == "nt" else "build-script")
    subprocess.run(
        ["rustc", "--edition=2024", "--crate-name", "tauri_build", "--crate-type", "rlib",
         str(dependency), "-o", str(library)],
        check=True,
        capture_output=True,
        text=True,
    )
    subprocess.run(
        ["rustc", "--edition=2024", str(Path(__file__).parents[1] / "desktop/src-tauri/build.rs"),
         "--extern", f"tauri_build={library}", "-o", str(binary)],
        check=True,
        capture_output=True,
        text=True,
    )
    return binary


def _desktop_build_output(binary: Path, target_os, target_env, config="{}") -> list[str]:
    environment = os.environ.copy()
    for key, value in (("CARGO_CFG_TARGET_OS", target_os), ("CARGO_CFG_TARGET_ENV", target_env)):
        environment.pop(key, None)
        if value is not None:
            environment[key] = value
    environment["TAURI_CONFIG"] = config
    result = subprocess.run(
        [str(binary)], env=environment, check=True, capture_output=True, text=True,
    )
    lines = result.stdout.splitlines()
    assert lines.count("TAURI_BUILD_CALLED") == 1
    return [line for line in lines if line.startswith("cargo:rustc-link-arg")]


@pytest.mark.parametrize("phase", ["release", "qualification"])
def test_desktop_build_owner_emits_reproducible_msvc_link(desktop_build_script, phase):
    config = "{}" if phase == "release" else json.dumps({"build": {"beforeBuildCommand": ""}})
    assert _desktop_build_output(desktop_build_script, "windows", "msvc", config) == [
        "cargo:rustc-link-arg-bin=eom-email-watcher-desktop=/Brepro"
    ]


@pytest.mark.parametrize(
    ("target_os", "target_env"),
    [("linux", "gnu"), ("macos", ""), ("windows", "gnu"), ("windows", "gnullvm"),
     ("linux", "msvc"), (None, None), ("", ""), ("windows", ""), ("", "msvc"),
     ("windows", "MSVC"), ("windows", "msvc-other")],
)
def test_desktop_build_owner_leaves_other_targets_unchanged(
    desktop_build_script, target_os, target_env,
):
    assert _desktop_build_output(desktop_build_script, target_os, target_env) == []


def _build_data(arguments: list[str]) -> list[tuple[Path, str]]:
    if "--" in arguments:
        inputs = json.loads(Path(arguments[arguments.index("--") + 1]).read_text(encoding="utf-8"))
        return [(Path(source), destination) for source, destination in inputs["data"]]
    return [
        (Path(source), destination)
        for index, argument in enumerate(arguments)
        if argument == "--add-data"
        for source, destination in [
            arguments[index + 1].rsplit(build_desktop_sidecar.os.pathsep, 1)
        ]
    ]


def _credential_data(arguments: list[str]) -> list[tuple[Path, str]]:
    units = [
        (source, destination)
        for source, destination in _build_data(arguments)
        if destination == "eom_email_watcher_data/systemd"
    ]
    shipped = build_desktop_sidecar._unit_payloads()
    assert {source.name for source, _ in units} == {unit.name for unit in shipped}
    assert len(units) == len(shipped)
    expected = {unit.name: unit.content for unit in shipped}
    assert all(source.read_bytes() == expected[source.name] for source, _ in units)
    return [
        (source, destination)
        for source, destination in _build_data(arguments)
        if destination != "eom_email_watcher_data/systemd"
    ]


def _load_smoke() -> ModuleType:
    path = Path(__file__).parents[1] / "scripts" / "smoke_packaged_engine.py"
    spec = importlib.util.spec_from_file_location("smoke_packaged_engine", path)
    if spec is None or spec.loader is None:
        raise RuntimeError("Unable to load packaged-engine smoke script")
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


smoke_packaged_engine = _load_smoke()

ADMISSION_TOKEN = {
    "version": 1,
    "revision": f"sha256:{'a' * 64}",
    "identity": f"sha256:{'b' * 64}",
}


@pytest.mark.parametrize("change", [None, "missing", "changed"])
def test_package_smoke_verifies_real_archive_sdk_data(tmp_path, change):
    from PyInstaller.archive.writers import CArchiveWriter
    from PyInstaller.utils.hooks import collect_data_files

    entries = []
    for source, destination in collect_data_files("connect_automate"):
        name = Path(source).name
        if name == "README.md":
            if change == "missing":
                continue
            if change == "changed":
                altered = tmp_path / name
                altered.write_bytes(b"not the pinned policy")
                source = str(altered)
        entries.append(((Path(destination) / name).as_posix(), source, True, "x"))
    binary = tmp_path / "engine.pkg"
    CArchiveWriter(str(binary), entries, "python313.dll")
    if change is None:
        smoke_packaged_engine.verify_bundled_connect_data(binary)
    else:
        with pytest.raises(smoke_packaged_engine.PackagedEngineSmokeError,
                           match="Packaged Connect data missing or changed"):
            smoke_packaged_engine.verify_bundled_connect_data(binary)


def test_smoke_cli_checks_archive_before_running_engine(tmp_path, monkeypatch):
    binary = tmp_path / "engine"
    binary.write_bytes(b"placeholder")
    calls = []
    monkeypatch.setattr(smoke_packaged_engine.sys, "argv", [
        "smoke", str(binary), "--expected-entitlement-state", "missing",
    ])

    def reject(path, *, require_windows_runtime):
        assert path == binary.resolve()
        assert not require_windows_runtime
        calls.append("archive")
        raise smoke_packaged_engine.PackagedEngineSmokeError("missing policy")

    monkeypatch.setattr(smoke_packaged_engine, "verify_bundled_connect_data", reject)
    monkeypatch.setattr(smoke_packaged_engine, "smoke_packaged_engine",
                        lambda *args: calls.append("engine"))
    with pytest.raises(SystemExit) as exc:
        smoke_packaged_engine.main()
    assert exc.value.code == 2
    assert calls == ["archive"]


@pytest.mark.skipif(os.name != "nt", reason="requires native Windows stat and lock semantics")
def test_windows_first_run_initialization_loads_in_packaged_smoke_environment(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from eom_email_watcher.config import (
        ConfigInitializationOutcomeUnknownError,
        initialize_config,
        load_config,
        update_settings,
    )

    private_root = tmp_path / "private"
    private_root.mkdir()
    state_home = private_root / "state"
    state_home.mkdir()
    monkeypatch.delenv("STATE_DIRECTORY", raising=False)
    for key in ("APPDATA", "HOME", "LOCALAPPDATA", "USERPROFILE", "XDG_CONFIG_HOME"):
        monkeypatch.setenv(key, str(private_root))
    monkeypatch.setenv("XDG_STATE_HOME", str(state_home.resolve()))
    monkeypatch.chdir(tmp_path)
    config_path = private_root / "config.toml"

    try:
        initialized = initialize_config(
            config_path,
            model_base_url="http://127.0.0.1:9/v1",
            model_name="sidecar-build-smoke",
            timezone="America/Chicago",
        )
    except ConfigInitializationOutcomeUnknownError:
        if config_path.is_file():
            inspected = os.stat(config_path, follow_symlinks=False)
            file_fd = os.open(config_path, os.O_RDONLY | getattr(os, "O_BINARY", 0))
            try:
                opened = os.fstat(file_fd)
            finally:
                os.close(file_fd)
            fields = (
                "st_mode", "st_dev", "st_ino", "st_nlink", "st_size",
                "st_mtime_ns", "st_ctime_ns", "st_file_attributes",
            )
            mismatches = {
                name: (getattr(inspected, name, None), getattr(opened, name, None))
                for name in fields
                if getattr(inspected, name, None) != getattr(opened, name, None)
            }
            print(f"Windows admission path/descriptor stat mismatches: {mismatches}")
        raise

    assert config_path.is_file()
    assert initialized.timezone == "America/Chicago"
    assert load_config(config_path).timezone == "America/Chicago"
    updated = update_settings(config_path, {"poll_interval_minutes": 45})
    assert updated.poll_interval_minutes == 45
    assert load_config(config_path).poll_interval_minutes == 45


@pytest.fixture
def windows_smoke_binary(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    from PyInstaller.archive.writers import CArchiveWriter
    from PyInstaller.utils.hooks import collect_data_files

    binary = tmp_path / "engine.exe"
    runtime = binary.with_name(windows_engine_payload.RUNTIME_DIRECTORY)
    for source, destination in collect_data_files("connect_automate"):
        target = runtime / destination / Path(source).name
        target.parent.mkdir(parents=True, exist_ok=True)
        shutil.copyfile(source, target)
    (runtime / "python313.dll").write_bytes(b"fixture Python DLL")
    option = f"pyi-contents-directory {runtime.name}"
    CArchiveWriter(str(binary), [(option, "", False, "o")], "python313.dll")
    archive_bytes = binary.read_bytes()
    inventory = windows_engine_payload.collect_runtime(runtime).model_dump_json().encode()

    def embedded_inventory(image: bytes) -> bytes:
        assert image == archive_bytes
        return inventory

    monkeypatch.setattr(windows_engine_payload, "embedded_inventory", embedded_inventory)
    monkeypatch.setattr(smoke_packaged_engine.sys, "argv", [
        "smoke", str(binary), "--require-windows-runtime",
        "--expected-entitlement-state", "authority_unavailable",
    ])
    return binary


@pytest.mark.parametrize("windows_runtime", [False, True], ids=["single-file", "one-folder"])
def test_packaged_smoke_uses_owner_private_config_parent(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    request: pytest.FixtureRequest,
    windows_runtime: bool,
) -> None:
    if windows_runtime:
        binary = request.getfixturevalue("windows_smoke_binary")
    else:
        binary = tmp_path / "engine"
        binary.write_bytes(b"engine")
    responses = {
        "config.initialize": {"data": {"settings": {"timezone": "America/Chicago"}}},
        "config.admission.snapshot": {
            "data": {
                "settings": {"timezone": "America/Chicago"},
                "token": ADMISSION_TOKEN,
            },
        },
        "watchlist.list": {"data": {"items": []}},
        "health.get": {
            "data": {
                "watchlist_count": 0,
                "mail": {
                    "providers": [
                        {
                            "provider": "microsoft365",
                            "connection_available": False,
                        }
                    ]
                },
            }
        },
        "connect.entitlement.status": {
            "data": {"state": "authority_unavailable", "active": False, "automations_active": False}
        },
        "watcher.check": {"data": {"active": False}},
    }
    operations: list[str] = []
    watcher_tokens: list[object] = []
    observed_state_homes: list[Path] = []
    launched_binaries: list[Path] = []

    def record_launch(isolated_binary: Path) -> None:
        launched_binaries.append(isolated_binary)
        assert isolated_binary != binary
        assert isolated_binary.read_bytes() == binary.read_bytes()
        if windows_runtime:
            windows_engine_payload.verify_packaged_runtime(isolated_binary)

    def smoke_request(isolated_binary: Path, **kwargs: object) -> dict[str, object]:
        record_launch(isolated_binary)
        config_path = kwargs["config_path"]
        assert isinstance(config_path, Path)
        assert config_path.parent.is_dir()
        if os.name == "posix":
            assert stat.S_IMODE(config_path.parent.stat().st_mode) == 0o700
        operation = kwargs["operation"]
        assert isinstance(operation, str)
        operations.append(operation)
        environment = kwargs["environment"]
        assert isinstance(environment, dict)
        assert "STATE_DIRECTORY" not in environment
        state_home = Path(environment["XDG_STATE_HOME"])
        assert state_home.is_absolute()
        assert state_home.is_dir()
        if os.name == "posix":
            assert stat.S_IMODE(state_home.stat().st_mode) == 0o700
        observed_state_homes.append(state_home)
        if operation == "watcher.check":
            watcher_tokens.append(kwargs.get("admission_token"))
        else:
            assert kwargs.get("admission_token") is None
        return responses[operation]

    monkeypatch.setattr(smoke_packaged_engine, "_request", smoke_request)
    monkeypatch.setattr(smoke_packaged_engine, "_cli_read", lambda path, *_: record_launch(path))

    if windows_runtime:
        smoke_packaged_engine.main()
    else:
        smoke_packaged_engine.smoke_packaged_engine(binary, "authority_unavailable")
    assert operations == [
        "config.initialize",
        "config.admission.snapshot",
        "watchlist.list",
        "health.get",
        "connect.entitlement.status",
        "watcher.check",
    ]
    assert watcher_tokens == [ADMISSION_TOKEN]
    assert len(launched_binaries) == len(operations) + 1
    assert len(set(launched_binaries)) == 1
    assert len(set(observed_state_homes)) == 1
    assert observed_state_homes[0].parent.name == "private"


@pytest.mark.parametrize("damage", ["missing", "changed"])
def test_packaged_smoke_refuses_unverified_staged_windows_runtime(
    windows_smoke_binary: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
    damage: str,
) -> None:
    source_runtime = windows_smoke_binary.with_name(windows_engine_payload.RUNTIME_DIRECTORY)
    copytree = shutil.copytree

    def damage_runtime_copy(source, destination, *args, **kwargs):
        if source == source_runtime:
            if damage == "missing":
                return destination
            copytree(source, destination, *args, **kwargs)
            (destination / "python313.dll").write_bytes(b"changed Python DLL")
            return destination
        return copytree(source, destination, *args, **kwargs)

    def unexpected_launch(*args, **kwargs):
        pytest.fail("Smoke launched before verifying the staged Windows runtime")

    monkeypatch.setattr(shutil, "copytree", damage_runtime_copy)
    monkeypatch.setattr(smoke_packaged_engine, "_request", unexpected_launch)
    monkeypatch.setattr(smoke_packaged_engine, "_cli_read", unexpected_launch)

    with pytest.raises(SystemExit) as exc:
        smoke_packaged_engine.main()
    assert exc.value.code == 2
    assert "Packaged engine Windows runtime staging failed" in capsys.readouterr().err


def test_packaged_smoke_rejects_unknown_expected_authority_state(tmp_path: Path) -> None:
    binary = tmp_path / "engine"
    binary.write_bytes(b"not executed")

    with pytest.raises(
        smoke_packaged_engine.PackagedEngineSmokeError,
        match="authority state is unsupported",
    ):
        smoke_packaged_engine.smoke_packaged_engine(binary, "ambient")


def test_packaged_smoke_rejects_unknown_expected_mail_provider(tmp_path: Path) -> None:
    binary = tmp_path / "engine"
    binary.write_bytes(b"not executed")

    with pytest.raises(
        smoke_packaged_engine.PackagedEngineSmokeError,
        match="mail provider is unsupported",
    ):
        smoke_packaged_engine.smoke_packaged_engine(
            binary,
            "missing",
            ("untrusted-provider",),
        )


@pytest.mark.parametrize("connection_available", [False, None])
def test_packaged_smoke_rejects_unavailable_expected_mail_provider(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    connection_available: object,
) -> None:
    binary = tmp_path / "engine"
    binary.write_bytes(b"engine")
    responses = iter(
        [
            {"data": {"settings": {"timezone": "America/Chicago"}}},
            {
                "data": {
                    "settings": {"timezone": "America/Chicago"},
                    "token": ADMISSION_TOKEN,
                }
            },
            {"data": {"items": []}},
            {
                "data": {
                    "watchlist_count": 0,
                    "mail": {
                        "providers": [
                            {
                                "provider": "gmail",
                                "connection_available": connection_available,
                            },
                            {
                                "provider": "microsoft365",
                                "connection_available": True,
                            },
                        ]
                    },
                }
            },
        ]
    )
    monkeypatch.setattr(
        smoke_packaged_engine,
        "_request",
        lambda *args, **kwargs: next(responses),
    )

    with pytest.raises(
        smoke_packaged_engine.PackagedEngineSmokeError,
        match="expected gmail identity",
    ):
        smoke_packaged_engine.smoke_packaged_engine(
            binary,
            "missing",
            ("gmail",),
        )


def test_packaged_smoke_accepts_all_expected_mail_providers(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    binary = tmp_path / "engine"
    binary.write_bytes(b"engine")
    responses = iter(
        [
            {"data": {"settings": {"timezone": "America/Chicago"}}},
            {
                "data": {
                    "settings": {"timezone": "America/Chicago"},
                    "token": ADMISSION_TOKEN,
                }
            },
            {"data": {"items": []}},
            {
                "data": {
                    "watchlist_count": 0,
                    "mail": {
                        "providers": [
                            {"provider": "gmail", "connection_available": True},
                            {
                                "provider": "microsoft365",
                                "connection_available": True,
                            },
                        ]
                    },
                }
            },
            {"data": {"state": "missing", "active": False, "automations_active": False}},
            {"data": {"active": False}},
        ]
    )
    monkeypatch.setattr(
        smoke_packaged_engine,
        "_request",
        lambda *args, **kwargs: next(responses),
    )

    monkeypatch.setattr(smoke_packaged_engine, "_cli_read", lambda *args: None)
    smoke_packaged_engine.smoke_packaged_engine(
        binary,
        "missing",
        ("gmail", "microsoft365"),
    )


def test_packaged_smoke_rejects_malformed_admission_snapshot(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    binary = tmp_path / "engine"
    binary.write_bytes(b"engine")
    responses = iter(
        [
            {"data": {"settings": {"timezone": "America/Chicago"}}},
            {
                "data": {
                    "settings": {"timezone": "America/Chicago"},
                    "token": {"version": 1, "revision": f"sha256:{'a' * 64}"},
                }
            },
        ]
    )
    monkeypatch.setattr(
        smoke_packaged_engine,
        "_request",
        lambda *args, **kwargs: next(responses),
    )

    with pytest.raises(
        smoke_packaged_engine.PackagedEngineSmokeError,
        match="invalid public shape",
    ):
        smoke_packaged_engine.smoke_packaged_engine(binary, "authority_unavailable")


def test_token_bound_smoke_failure_does_not_render_admission_token(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    binary = tmp_path / "engine"
    binary.write_bytes(b"engine")
    token_text = json.dumps(ADMISSION_TOKEN, sort_keys=True)
    monkeypatch.setattr(
        smoke_packaged_engine.subprocess,
        "run",
        lambda *args, **kwargs: subprocess.CompletedProcess(
            args=[str(binary)],
            returncode=2,
            stdout="",
            stderr=token_text,
        ),
    )

    with pytest.raises(smoke_packaged_engine.PackagedEngineSmokeError) as failure:
        smoke_packaged_engine._request(
            binary,
            config_path=tmp_path / "config.toml",
            operation="watcher.check",
            payload={"dry_run": False},
            working_directory=tmp_path,
            environment={},
            admission_token=ADMISSION_TOKEN,
        )

    rendered = str(failure.value)
    assert ADMISSION_TOKEN["revision"] not in rendered
    assert ADMISSION_TOKEN["identity"] not in rendered


def test_unbound_smoke_failure_does_not_render_state_lock_or_child_stderr(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    binary = tmp_path / "engine"
    binary.write_bytes(b"engine")
    private_canary = "/private/STATE_LOCK_CANARY/config-serialization.lock"
    monkeypatch.setattr(
        smoke_packaged_engine.subprocess,
        "run",
        lambda *args, **kwargs: subprocess.CompletedProcess(
            args=[str(binary)],
            returncode=2,
            stdout="",
            stderr=f"failure at {private_canary}",
        ),
    )

    with pytest.raises(smoke_packaged_engine.PackagedEngineSmokeError) as failure:
        smoke_packaged_engine._request(
            binary,
            config_path=tmp_path / "config.toml",
            operation="config.initialize",
            payload={},
            working_directory=tmp_path,
            environment={},
        )

    assert private_canary not in str(failure.value)
    assert "failure at" not in str(failure.value)


def test_packaged_smoke_reports_validated_failure_code_without_private_data(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    binary = tmp_path / "engine"
    binary.write_bytes(b"engine")
    private_canary = "/private/CONFIG_PATH_CANARY/config.toml"
    response = {
        "protocol": 1,
        "operation": "config.initialize",
        "ok": False,
        "error": {
            "code": "configuration_error",
            "message": private_canary,
        },
    }
    monkeypatch.setattr(
        smoke_packaged_engine.subprocess,
        "run",
        lambda *args, **kwargs: subprocess.CompletedProcess(
            args=[str(binary)],
            returncode=2,
            stdout=json.dumps(response),
            stderr=f"failure at {private_canary}",
        ),
    )

    with pytest.raises(smoke_packaged_engine.PackagedEngineSmokeError) as failure:
        smoke_packaged_engine._request(
            binary,
            config_path=tmp_path / "config.toml",
            operation="config.initialize",
            payload={},
            working_directory=tmp_path,
            environment={},
        )

    rendered = str(failure.value)
    assert "configuration_error" in rendered
    assert private_canary not in rendered


@pytest.mark.parametrize(
    "response",
    [
        {"protocol": 1, "operation": "config.initialize", "ok": False,
         "error": {"code": "private_token_canary", "message": "secret"}},
        {"protocol": 1, "operation": "watcher.check", "ok": False,
         "error": {"code": "configuration_error", "message": "secret"}},
        {"protocol": 1, "operation": "config.initialize", "ok": True,
         "error": {"code": "configuration_error", "message": "secret"}},
        {"protocol": True, "operation": "config.initialize", "ok": False,
         "error": {"code": "configuration_error", "message": "secret"}},
        {"protocol": 1, "operation": "config.initialize", "ok": False},
    ],
)
def test_packaged_smoke_rejects_untrusted_failure_codes(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    response: dict[str, object],
) -> None:
    binary = tmp_path / "engine"
    binary.write_bytes(b"engine")
    monkeypatch.setattr(
        smoke_packaged_engine.subprocess,
        "run",
        lambda *args, **kwargs: subprocess.CompletedProcess(
            args=[str(binary)],
            returncode=2,
            stdout=json.dumps(response),
            stderr="private_token_canary secret",
        ),
    )

    with pytest.raises(smoke_packaged_engine.PackagedEngineSmokeError) as failure:
        smoke_packaged_engine._request(
            binary,
            config_path=tmp_path / "config.toml",
            operation="config.initialize",
            payload={},
            working_directory=tmp_path,
            environment={},
        )

    assert str(failure.value).endswith("diagnostic omitted")
    assert "private_token_canary" not in str(failure.value)


def test_packaged_smoke_failure_code_has_bounded_output(
) -> None:
    response = json.dumps(
        {
            "protocol": 1,
            "operation": "config.initialize",
            "ok": False,
            "error": {"code": "configuration_error"},
        }
    )

    assert smoke_packaged_engine._public_failure_code(
        response.ljust(4096), "config.initialize"
    ) == "configuration_error"
    assert smoke_packaged_engine._public_failure_code(
        response.ljust(4097), "config.initialize"
    ) is None


def test_packaged_smoke_reports_public_uncertain_initialization_code() -> None:
    response = json.dumps(
        {
            "protocol": 1,
            "operation": "config.initialize",
            "ok": False,
            "error": {"code": "outcome_unknown", "message": "private canary"},
        }
    )

    assert smoke_packaged_engine._public_failure_code(response, "config.initialize") == (
        "outcome_unknown"
    )


@pytest.mark.parametrize(
    ("target_triple", "suffix"),
    [
        ("x86_64-unknown-linux-gnu", ""),
        ("aarch64-apple-darwin", ""),
        ("x86_64-pc-windows-msvc", ".exe"),
    ],
)
def test_sidecar_target_contract(target_triple: str, suffix: str) -> None:
    validated = build_desktop_sidecar.validate_target_triple(target_triple, target_triple)

    assert validated == target_triple
    assert build_desktop_sidecar.executable_suffix(target_triple) == suffix


@pytest.mark.parametrize(
    ("target_triple", "host_target_triple"),
    [
        ("../../outside", "x86_64-unknown-linux-gnu"),
        ("", "x86_64-unknown-linux-gnu"),
        ("x86_64-pc-windows-msvc", "x86_64-unknown-linux-gnu"),
        ("x86_64-unknown-linux-gnu", "x86_64-pc-windows-msvc"),
        ("aarch64-unknown-linux-gnu", "x86_64-unknown-linux-gnu"),
        ("x86_64-unknown-linux-musl", "x86_64-unknown-linux-gnu"),
        ("xwindows-unknown-unknown", "x86_64-unknown-linux-gnu"),
        ("wasm32-unknown-unknown", "x86_64-unknown-linux-gnu"),
    ],
)
def test_sidecar_target_contract_rejects_unsafe_or_cross_platform_builds(
    target_triple: str, host_target_triple: str
) -> None:
    with pytest.raises(build_desktop_sidecar.SidecarBuildError):
        build_desktop_sidecar.validate_target_triple(target_triple, host_target_triple)


def test_configured_target_is_checked_against_rustc_host(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setenv("CARGO_BUILD_TARGET", "aarch64-unknown-linux-gnu")
    monkeypatch.setattr(
        build_desktop_sidecar.subprocess,
        "run",
        lambda *args, **kwargs: build_desktop_sidecar.subprocess.CompletedProcess(
            args=args[0], returncode=0, stdout="x86_64-unknown-linux-gnu\n"
        ),
    )

    with pytest.raises(
        build_desktop_sidecar.SidecarBuildError,
        match="cannot label a x86_64-unknown-linux-gnu sidecar as aarch64-unknown-linux-gnu",
    ):
        build_desktop_sidecar.determine_target_triple()


def test_windows_sidecar_output_uses_tauri_executable_name(monkeypatch: pytest.MonkeyPatch) -> None:
    output_directory = Path("bundle")
    monkeypatch.setattr(build_desktop_sidecar, "OUTPUT_DIRECTORY", output_directory)

    output = build_desktop_sidecar.sidecar_output_path("x86_64-pc-windows-msvc")

    assert output == output_directory / "eom-mail-engine-x86_64-pc-windows-msvc.exe"


def test_sidecar_build_profile_defaults_to_development(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.delenv(build_desktop_sidecar.BUILD_PROFILE_ENVIRONMENT, raising=False)

    assert build_desktop_sidecar.determine_build_profile() == "development"


def test_sidecar_build_profile_rejects_unknown_value_before_subprocess(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setenv(build_desktop_sidecar.BUILD_PROFILE_ENVIRONMENT, "release")
    monkeypatch.setattr(
        build_desktop_sidecar.subprocess,
        "run",
        lambda *args, **kwargs: pytest.fail("build profile must fail before subprocess"),
    )

    with pytest.raises(
        build_desktop_sidecar.SidecarBuildError,
        match="must be development or public",
    ):
        build_desktop_sidecar.build_sidecar()


@pytest.mark.parametrize(
    ("google_identity", "microsoft_identity", "missing"),
    [
        (None, None, "Google, Microsoft 365"),
        ("google.json", None, "Microsoft 365"),
        (None, "microsoft.json", "Google"),
    ],
)
def test_public_build_rejects_incomplete_mail_identities_before_subprocess(
    monkeypatch: pytest.MonkeyPatch,
    google_identity: str | None,
    microsoft_identity: str | None,
    missing: str,
) -> None:
    monkeypatch.setenv(build_desktop_sidecar.BUILD_PROFILE_ENVIRONMENT, "public")
    monkeypatch.setenv("LOCAL_CONNECT_ENTITLEMENT_KEYRING_FILE", "keyring.json")
    if google_identity is None:
        monkeypatch.delenv("EOM_EMAIL_WATCHER_GOOGLE_OAUTH_CLIENT_FILE", raising=False)
    else:
        monkeypatch.setenv("EOM_EMAIL_WATCHER_GOOGLE_OAUTH_CLIENT_FILE", google_identity)
    if microsoft_identity is None:
        monkeypatch.delenv("EOM_EMAIL_WATCHER_MICROSOFT_OAUTH_CLIENT_FILE", raising=False)
    else:
        monkeypatch.setenv("EOM_EMAIL_WATCHER_MICROSOFT_OAUTH_CLIENT_FILE", microsoft_identity)
    monkeypatch.setattr(
        build_desktop_sidecar.subprocess,
        "run",
        lambda *args, **kwargs: pytest.fail("public admission must fail before subprocess"),
    )

    with pytest.raises(
        build_desktop_sidecar.SidecarBuildError,
        match=f"both Google and Microsoft 365 OAuth client identities; missing {missing}",
    ):
        build_desktop_sidecar.build_sidecar()


def test_public_build_rejects_missing_keyring_before_subprocess(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setenv(build_desktop_sidecar.BUILD_PROFILE_ENVIRONMENT, "public")
    monkeypatch.setenv("EOM_EMAIL_WATCHER_GOOGLE_OAUTH_CLIENT_FILE", "google.json")
    monkeypatch.setenv("EOM_EMAIL_WATCHER_MICROSOFT_OAUTH_CLIENT_FILE", "microsoft.json")
    monkeypatch.delenv("LOCAL_CONNECT_ENTITLEMENT_KEYRING_FILE", raising=False)
    monkeypatch.setattr(
        build_desktop_sidecar.subprocess,
        "run",
        lambda *args, **kwargs: pytest.fail("public admission must fail before subprocess"),
    )

    with pytest.raises(
        build_desktop_sidecar.SidecarBuildError,
        match="approved production Connect entitlement key ring",
    ):
        build_desktop_sidecar.build_sidecar()


def _write_oauth_client(path: Path) -> None:
    path.write_text(
        json.dumps(
            {
                "installed": {
                    "auth_uri": "https://accounts.example.test/auth",
                    "client_id": "desktop-client",
                    "client_secret": "desktop-secret",
                    "token_uri": "https://accounts.example.test/token",
                }
            }
        ),
        encoding="utf-8",
    )


def test_oauth_build_input_accepts_desktop_client_without_account_tokens(tmp_path: Path) -> None:
    path = tmp_path / "client.json"
    _write_oauth_client(path)

    build_desktop_sidecar.validate_oauth_client(path)


@pytest.mark.parametrize("token_field", ["access_token", "refresh_token"])
def test_oauth_build_input_rejects_nested_account_tokens(
    tmp_path: Path, token_field: str
) -> None:
    path = tmp_path / "client.json"
    _write_oauth_client(path)
    document = json.loads(path.read_text(encoding="utf-8"))
    document["metadata"] = {"nested": [{token_field: "account-grant"}]}
    path.write_text(json.dumps(document), encoding="utf-8")

    with pytest.raises(
        build_desktop_sidecar.SidecarBuildError,
        match="must not contain account tokens",
    ):
        build_desktop_sidecar.validate_oauth_client(path)


@pytest.mark.parametrize(
    "document",
    [
        {"web": {}},
        {"installed": {"client_id": "missing-fields"}},
        [],
    ],
)
def test_oauth_build_input_rejects_non_desktop_shapes(
    tmp_path: Path, document: object
) -> None:
    path = tmp_path / "client.json"
    path.write_text(json.dumps(document), encoding="utf-8")

    with pytest.raises(build_desktop_sidecar.SidecarBuildError):
        build_desktop_sidecar.validate_oauth_client(path)


def _write_microsoft_oauth_client(path: Path) -> None:
    path.write_text(
        json.dumps(
            {
                "client_id": "11111111-2222-4333-8444-555555555555",
                "tenant": "organizations",
            }
        ),
        encoding="utf-8",
    )


def test_microsoft_oauth_build_input_accepts_public_client_without_secrets(
    tmp_path: Path,
) -> None:
    path = tmp_path / "microsoft.json"
    _write_microsoft_oauth_client(path)

    build_desktop_sidecar.validate_microsoft_oauth_client(path)


@pytest.mark.parametrize(
    "document",
    [
        {
            "client_id": "11111111-2222-4333-8444-555555555555",
            "tenant": "organizations",
            "client_secret": "must-not-ship",
        },
        {"client_id": "not-a-uuid", "tenant": "organizations"},
        {"client_id": "11111111-2222-4333-8444-555555555555", "tenant": "common"},
    ],
)
def test_microsoft_oauth_build_input_rejects_secret_or_invalid_shapes(
    tmp_path: Path,
    document: object,
) -> None:
    path = tmp_path / "microsoft.json"
    path.write_text(json.dumps(document), encoding="utf-8")

    with pytest.raises(build_desktop_sidecar.SidecarBuildError):
        build_desktop_sidecar.validate_microsoft_oauth_client(path)


def test_sidecar_build_stages_microsoft_public_client(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    source = tmp_path / "microsoft.json"
    _write_microsoft_oauth_client(source)
    build_directory = tmp_path / "build"
    output_directory = tmp_path / "output"
    calls: list[list[str]] = []

    monkeypatch.setattr(build_desktop_sidecar, "BUILD_DIRECTORY", build_directory)
    monkeypatch.setattr(build_desktop_sidecar, "OUTPUT_DIRECTORY", output_directory)
    monkeypatch.setattr(
        build_desktop_sidecar,
        "determine_target_triple",
        lambda: "x86_64-unknown-linux-gnu",
    )
    monkeypatch.delenv("EOM_EMAIL_WATCHER_GOOGLE_OAUTH_CLIENT_FILE", raising=False)
    monkeypatch.delenv("LOCAL_CONNECT_ENTITLEMENT_KEYRING_FILE", raising=False)
    monkeypatch.setenv("EOM_EMAIL_WATCHER_MICROSOFT_OAUTH_CLIENT_FILE", str(source))

    def run(arguments: list[str], **kwargs):
        calls.append(arguments)
        if "PyInstaller" in arguments:
            _credential_data(arguments)
            built = build_directory / "dist" / build_desktop_sidecar.ENGINE_NAME
            built.write_bytes(b"engine")
        return build_desktop_sidecar.subprocess.CompletedProcess(arguments, 0)

    monkeypatch.setattr(build_desktop_sidecar.subprocess, "run", run)

    output = build_desktop_sidecar.build_sidecar()

    assert output.read_bytes() == b"engine"
    credentials = [
        (source, destination)
        for source, destination in _build_data(calls[0])
        if destination != "eom_email_watcher_data/systemd"
    ]
    assert len(credentials) == 1
    staged_source, destination = credentials[0]
    assert Path(staged_source).name == "microsoft-oauth-client.json"
    assert destination == "eom_email_watcher_data"
    assert not Path(staged_source).exists()
    assert calls[1][-2:] == [
        "--expected-mail-provider",
        "microsoft365",
    ]


def _write_entitlement_keyring(
    path: Path,
    *,
    key_id: str = "local-connect-prod-2026-01",
    public_key: bytes | None = None,
) -> None:
    selected_public_key = public_key
    if selected_public_key is None:
        selected_public_key = next(
            key
            for approved_key_id, key in build_desktop_sidecar.APPROVED_RELEASE_AUTHORITIES
            if approved_key_id == "local-connect-prod-2026-01"
        )
    encoded_public_key = (
        base64.urlsafe_b64encode(selected_public_key).rstrip(b"=").decode("ascii")
    )
    path.write_text(
        json.dumps(
            {
                "keys": [
                    {
                        "algorithm": "Ed25519",
                        "key_id": key_id,
                        "public_key_base64url": encoded_public_key,
                    }
                ]
            }
        ),
        encoding="utf-8",
    )


def _configure_fake_sidecar_build(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    *,
    profile: str = "development",
    google: Path | None = None,
    microsoft: Path | None = None,
    keyring: Path | None = None,
) -> tuple[list[list[str]], list[tuple[str, bytes]]]:
    build_directory = tmp_path / "build"
    output_directory = tmp_path / "output"
    calls: list[list[str]] = []
    staged_files: list[tuple[str, bytes]] = []
    monkeypatch.setattr(build_desktop_sidecar, "BUILD_DIRECTORY", build_directory)
    monkeypatch.setattr(build_desktop_sidecar, "OUTPUT_DIRECTORY", output_directory)
    monkeypatch.setattr(
        build_desktop_sidecar,
        "determine_target_triple",
        lambda: "x86_64-unknown-linux-gnu",
    )
    monkeypatch.setenv(build_desktop_sidecar.BUILD_PROFILE_ENVIRONMENT, profile)
    for environment, value in (
        ("EOM_EMAIL_WATCHER_GOOGLE_OAUTH_CLIENT_FILE", google),
        ("EOM_EMAIL_WATCHER_MICROSOFT_OAUTH_CLIENT_FILE", microsoft),
        ("LOCAL_CONNECT_ENTITLEMENT_KEYRING_FILE", keyring),
    ):
        if value is None:
            monkeypatch.delenv(environment, raising=False)
        else:
            monkeypatch.setenv(environment, str(value))

    def run(arguments: list[str], **kwargs):
        calls.append(arguments)
        if "PyInstaller" in arguments:
            for source_path, _destination in _credential_data(arguments):
                staged_files.append((source_path.name, source_path.read_bytes()))
            built = Path(arguments[arguments.index("--distpath") + 1]) / (
                build_desktop_sidecar.ENGINE_NAME
            )
            built.write_bytes(b"engine")
        return build_desktop_sidecar.subprocess.CompletedProcess(arguments, 0)

    monkeypatch.setattr(build_desktop_sidecar.subprocess, "run", run)
    return calls, staged_files


def test_packaged_connect_policy_reads_collected_runtime_data(tmp_path, monkeypatch):
    from connect_automate import _manifest_policy
    from PyInstaller.utils.hooks import collect_data_files

    calls, _ = _configure_fake_sidecar_build(tmp_path, monkeypatch)
    build_desktop_sidecar.build_sidecar()
    arguments = calls[0]
    # Apply the real collector requested by the packaging owner, then execute
    # the SDK reader from a relocated bundle with no source-tree data fallback.
    bundle = tmp_path / "bundle"
    module_path = bundle / "connect_automate" / "_manifest_policy.py"
    module_path.parent.mkdir(parents=True)
    shutil.copyfile(_manifest_policy.__file__, module_path)
    for index, argument in enumerate(arguments):
        if argument == "--collect-data":
            for source, destination in collect_data_files(arguments[index + 1]):
                target = bundle / destination / Path(source).name
                target.parent.mkdir(parents=True, exist_ok=True)
                shutil.copyfile(source, target)
    spec = importlib.util.spec_from_file_location("packaged_policy", module_path)
    assert spec is not None and spec.loader is not None
    policy = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(policy)

    assert policy.freshness_fields({
        "cache-control": "no-store", "vary": "Local-Connect-Manifest-Features",
    }) == ([], {"no-store"}, {"local-connect-manifest-features"})
    assert policy.freshness_fields({"cache-control": "no-store=1"})[0] == [
        "malformed recognized cache directive"
    ]


def test_development_build_remains_credential_free(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    calls, staged_files = _configure_fake_sidecar_build(tmp_path, monkeypatch)

    output = build_desktop_sidecar.build_sidecar()

    assert output.read_bytes() == b"engine"
    assert staged_files == []
    assert calls[1][-2:] == [
        "--expected-entitlement-state",
        "authority_unavailable",
    ]


@pytest.mark.parametrize("reuse", [False, True])
def test_qualification_preserves_release_and_refuses_output_reuse(tmp_path, monkeypatch, reuse):
    from types import SimpleNamespace

    import build_windows_cutover_qualification as qualification
    import connect_automate.connect_windows as windows

    from eom_email_watcher.windows_engine_payload import RUNTIME_DIRECTORY

    output = tmp_path / "qualification"
    output.mkdir()
    receipt = {"source_head": "public fixture"}
    (output / "release-sources.json").write_text(json.dumps(receipt))
    engine, installer = tmp_path / "engine.exe", tmp_path / "installer.exe"
    engine.write_bytes(b"release engine")
    installer.write_bytes(b"release installer")
    independent = tmp_path / "other" / "independent.exe"
    independent.parent.mkdir()
    independent.write_bytes(b"qualification engine")
    for binary, content in ((engine, b"release runtime"), (independent, b"fixture runtime")):
        directory = binary.with_name(RUNTIME_DIRECTORY)
        directory.mkdir()
        (directory / "runtime.dll").write_bytes(content)
    keyring = tmp_path / "keyring"
    keyring.write_bytes(b"public fixture")
    monkeypatch.setattr(qualification, "os", SimpleNamespace(name="nt"))
    monkeypatch.setattr(windows, "_protect_windows_directory", lambda _: None)
    monkeypatch.setattr(qualification, "source_receipt", lambda: receipt)
    monkeypatch.setattr(qualification, "fixture_authority", lambda _: (keyring, None))
    monkeypatch.setattr(qualification.builder, "verify_packaged_runtime", lambda _: None)
    monkeypatch.setattr(
        qualification, "build_test_sidecar", lambda _: engine if reuse else independent,
    )
    monkeypatch.setattr(qualification.sys, "argv", [
        "qualification", str(output), str(engine), str(installer),
    ])
    if reuse:
        with pytest.raises(RuntimeError, match="reused the production output"):
            qualification.main()
        assert engine.read_bytes() == b"release engine"
    else:
        qualification.main()
        assert engine.read_bytes() == independent.read_bytes() == b"qualification engine"
        assert (engine.with_name(RUNTIME_DIRECTORY) / "runtime.dll").read_bytes() == (
            b"fixture runtime"
        )
        assert json.loads((output / "qualification-config.json").read_text()) == {
            "build": {"beforeBuildCommand": ""},
        }
        inventory = json.loads((output / "build-inventory.json").read_text())
        assert inventory["release_engine_sha256"] != inventory["qualification_engine_sha256"]
    assert (output / "release-engine.exe").read_bytes() == b"release engine"
    assert (output / "release-installer.exe").read_bytes() == b"release installer"
    assert (output / RUNTIME_DIRECTORY / "runtime.dll").read_bytes() == b"release runtime"


def test_qualification_reuses_release_packaging_owner(tmp_path, monkeypatch):
    import build_windows_cutover_qualification as qualification
    from windows_cutover_fixture import fixture_authority

    google, microsoft, release_ring = (
        tmp_path / name for name in ("google.json", "microsoft.json", "release.json")
    )
    _write_oauth_client(google)
    _write_microsoft_oauth_client(microsoft)
    _write_entitlement_keyring(release_ring)
    calls, _ = _configure_fake_sidecar_build(
        tmp_path, monkeypatch, google=google, microsoft=microsoft, keyring=release_ring
    )
    monkeypatch.setattr(qualification, "builder", build_desktop_sidecar, raising=False)
    monkeypatch.setenv("PYTHONHASHSEED", "random")
    snapshots = []
    run = build_desktop_sidecar.subprocess.run

    def capture(arguments, **kwargs):
        if "PyInstaller" in arguments:
            build_root = Path(kwargs["env"]["PYINSTALLER_CONFIG_DIR"]).parent
            assert all(source.is_relative_to(build_root) for source, _ in _build_data(arguments))
            normalized = list(arguments)
            for index, argument in enumerate(arguments):
                if argument == "--add-data":
                    source, destination = arguments[index + 1].rsplit(os.pathsep, 1)
                    normalized[index + 1] = Path(source).name + os.pathsep + destination
                if argument in {"--distpath", "--workpath", "--specpath"}:
                    normalized[index + 1] = argument
            snapshots.append(
                (
                    normalized,
                    {
                        destination + "/" + source.name: source.read_bytes()
                        for source, destination in _build_data(arguments)
                    },
                    kwargs["env"]["PYINSTALLER_CONFIG_DIR"],
                    kwargs["env"].get("PYTHONHASHSEED"),
                    {Path(arguments[arguments.index(flag) + 1]) for flag in (
                        "--distpath", "--workpath", "--specpath",
                    )},
                )
            )
        return run(arguments, **kwargs)

    monkeypatch.setattr(build_desktop_sidecar.subprocess, "run", capture)
    release = build_desktop_sidecar.build_sidecar()
    test_ring, _ = fixture_authority(tmp_path / "qualification")
    qualified = qualification.build_test_sidecar(test_ring)
    assert qualified != release, "Independent builds share the published output path"
    assert snapshots[0][0] == snapshots[1][0]
    assert snapshots[0][2] != snapshots[1][2]
    assert snapshots[0][4].isdisjoint(snapshots[1][4])
    assert snapshots[0][3] == snapshots[1][3] == "random", "packager overrides the caller hash seed"
    key = "connect_automate_data/connect-entitlement-keyring.json"
    assert snapshots[0][1][key] != snapshots[1][1][key]
    assert {k: v for k, v in snapshots[0][1].items() if k != key} == {
        k: v for k, v in snapshots[1][1].items() if k != key
    }
    assert calls[1][:2] == calls[3][:2]
    # Shared smoke contract plus real catalog acceptance under fixture authority.
    assert calls[3][3:] == calls[1][3:] + [
        "--catalog-entitlement", str(test_ring.parent / "fixture-entitlement.json"),
    ]
    with pytest.raises(build_desktop_sidecar.SidecarBuildError, match="labelled qualification"):
        qualification.build_test_sidecar(release_ring)
    with pytest.raises(build_desktop_sidecar.SidecarBuildError, match="non-production"):
        build_desktop_sidecar.validate_entitlement_keyring(test_ring)
    monkeypatch.setenv(build_desktop_sidecar.BUILD_PROFILE_ENVIRONMENT, "public")
    with pytest.raises(build_desktop_sidecar.SidecarBuildError, match="not a public build"):
        qualification.build_test_sidecar(test_ring)


def test_public_build_accepts_complete_provider_identity_set(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    google = tmp_path / "google.json"
    microsoft = tmp_path / "microsoft.json"
    keyring = tmp_path / "keyring.json"
    _write_oauth_client(google)
    _write_microsoft_oauth_client(microsoft)
    _write_entitlement_keyring(keyring)
    calls, staged_files = _configure_fake_sidecar_build(
        tmp_path,
        monkeypatch,
        profile="public",
        google=google,
        microsoft=microsoft,
        keyring=keyring,
    )

    output = build_desktop_sidecar.build_sidecar()

    assert output.read_bytes() == b"engine"
    smoke_arguments = calls[1]
    declared_providers = [
        smoke_arguments[index + 1]
        for index, argument in enumerate(smoke_arguments)
        if argument == "--expected-mail-provider"
    ]
    assert declared_providers == ["gmail", "microsoft365"]
    staged_names = {name for name, _content in staged_files}
    assert "connect-entitlement-keyring.json" in staged_names
    assert "google-oauth-client.json" in staged_names
    assert "microsoft-oauth-client.json" in staged_names
    assert not list((tmp_path / "build").glob("oauth-client.*"))
    assert not list((tmp_path / "build").glob("microsoft-oauth-client.*"))
    assert not list((tmp_path / "build").glob("connect-keyring.*"))


def test_google_oauth_build_stages_validated_snapshot(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    google = tmp_path / "google.json"
    _write_oauth_client(google)
    expected = google.read_bytes()
    calls, staged_files = _configure_fake_sidecar_build(
        tmp_path,
        monkeypatch,
        google=google,
    )

    build_desktop_sidecar.build_sidecar()

    assert calls[1][-2:] == ["--expected-mail-provider", "gmail"]
    assert staged_files == [("google-oauth-client.json", expected)]
    assert not list((tmp_path / "build").glob("oauth-client.*"))


def test_public_build_rejects_token_bearing_google_input_before_pyinstaller(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    google = tmp_path / "google.json"
    microsoft = tmp_path / "microsoft.json"
    keyring = tmp_path / "keyring.json"
    _write_oauth_client(google)
    _write_microsoft_oauth_client(microsoft)
    document = json.loads(google.read_text(encoding="utf-8"))
    document["installed"]["refresh_token"] = "account-grant"
    google.write_text(json.dumps(document), encoding="utf-8")
    _write_entitlement_keyring(keyring)
    calls, _staged_files = _configure_fake_sidecar_build(
        tmp_path,
        monkeypatch,
        profile="public",
        google=google,
        microsoft=microsoft,
        keyring=keyring,
    )

    with pytest.raises(
        build_desktop_sidecar.SidecarBuildError,
        match="must not contain account tokens",
    ):
        build_desktop_sidecar.build_sidecar()

    assert calls == []


def test_entitlement_build_input_accepts_approved_public_keyring(tmp_path: Path) -> None:
    path = tmp_path / "keyring.json"
    _write_entitlement_keyring(path)
    expected = path.read_bytes()

    assert build_desktop_sidecar.validate_entitlement_keyring(path) == expected


def test_entitlement_build_input_rejects_unapproved_production_authority(
    tmp_path: Path,
) -> None:
    path = tmp_path / "keyring.json"
    _write_entitlement_keyring(path, public_key=b"q" * 32)

    with pytest.raises(
        build_desktop_sidecar.SidecarBuildError,
        match="approved production authority",
    ):
        build_desktop_sidecar.validate_entitlement_keyring(path)


def test_entitlement_build_input_rejects_windows_reparse_metadata(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from connect_automate import connect_windows

    path = tmp_path / "keyring.json"
    _write_entitlement_keyring(path)
    monkeypatch.setattr(connect_windows, "_is_reparse", lambda _metadata: True)

    with pytest.raises(build_desktop_sidecar.SidecarBuildError):
        build_desktop_sidecar.validate_entitlement_keyring(path)


def test_entitlement_build_input_rejects_non_production_key_id(tmp_path: Path) -> None:
    path = tmp_path / "keyring.json"
    _write_entitlement_keyring(path, key_id="local-connect-test-2026-01")

    with pytest.raises(
        build_desktop_sidecar.SidecarBuildError,
        match="non-production key ID",
    ):
        build_desktop_sidecar.validate_entitlement_keyring(path)


@pytest.mark.parametrize(
    "target_triple",
    [
        "x86_64-unknown-linux-gnu",
        "aarch64-apple-darwin",
        "x86_64-pc-windows-msvc",
    ],
)
def test_entitlement_keyring_target_accepts_supported_platforms(target_triple: str) -> None:
    build_desktop_sidecar.validate_entitlement_keyring_target(target_triple)


def test_windows_build_stages_validated_connect_keyring_in_the_onedir_spec(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from eom_email_watcher.windows_engine_payload import RUNTIME_DIRECTORY

    source = tmp_path / "keyring.json"
    _write_entitlement_keyring(source)
    build_directory = tmp_path / "build"
    output_directory = tmp_path / "output"
    calls: list[list[str]] = []
    staged_keyring: list[tuple[Path, bytes]] = []
    validated_keyring = source.read_bytes()

    monkeypatch.setattr(build_desktop_sidecar, "BUILD_DIRECTORY", build_directory)
    monkeypatch.setattr(build_desktop_sidecar, "OUTPUT_DIRECTORY", output_directory)
    monkeypatch.setattr(
        build_desktop_sidecar,
        "determine_target_triple",
        lambda: "x86_64-pc-windows-msvc",
    )
    monkeypatch.setattr(build_desktop_sidecar, "verify_packaged_runtime", lambda _: None)
    monkeypatch.delenv("EOM_EMAIL_WATCHER_GOOGLE_OAUTH_CLIENT_FILE", raising=False)
    monkeypatch.delenv("EOM_EMAIL_WATCHER_MICROSOFT_OAUTH_CLIENT_FILE", raising=False)
    monkeypatch.setenv("LOCAL_CONNECT_ENTITLEMENT_KEYRING_FILE", str(source))

    validate_keyring = build_desktop_sidecar.validate_entitlement_keyring

    def validate_then_replace(path: Path) -> bytes:
        content = validate_keyring(path)
        path.write_bytes(b"substituted after validation")
        return content

    monkeypatch.setattr(
        build_desktop_sidecar,
        "validate_entitlement_keyring",
        validate_then_replace,
    )

    def run(arguments: list[str], **kwargs):
        calls.append(arguments)
        if "PyInstaller" in arguments:
            assert Path(arguments[arguments.index("--") - 1]).name == "windows_engine.spec"
            credentials = _credential_data(arguments)
            assert len(credentials) == 1
            staged_source, destination = credentials[0]
            assert destination == "connect_automate_data"
            staged_keyring.append((staged_source, staged_source.read_bytes()))
            built = build_directory / "dist" / "eom-mail-engine" / "eom-mail-engine.exe"
            runtime = built.with_name(RUNTIME_DIRECTORY)
            runtime.mkdir(parents=True)
            (runtime / "python313.dll").write_bytes(b"python fixture")
            built.write_bytes(b"engine")
        return build_desktop_sidecar.subprocess.CompletedProcess(arguments, 0)

    monkeypatch.setattr(build_desktop_sidecar.subprocess, "run", run)

    output = build_desktop_sidecar.build_sidecar()

    assert output.read_bytes() == b"engine"
    assert (output.with_name(RUNTIME_DIRECTORY) / "python313.dll").is_file()
    (staged_source, staged_bytes), = staged_keyring
    assert staged_source.name == "connect-entitlement-keyring.json"
    assert staged_bytes == validated_keyring
    assert source.read_bytes() == b"substituted after validation"
    assert not staged_source.exists()
    assert "--require-windows-runtime" in calls[1]
    assert calls[1][-2:] == ["--expected-entitlement-state", "missing"]


@pytest.mark.parametrize("document", [{"keys": []}, {"keys": "not-a-list"}, {}])
def test_entitlement_build_input_rejects_invalid_keyring(
    tmp_path: Path, document: object
) -> None:
    path = tmp_path / "keyring.json"
    path.write_text(json.dumps(document), encoding="utf-8")

    with pytest.raises(build_desktop_sidecar.SidecarBuildError):
        build_desktop_sidecar.validate_entitlement_keyring(path)


def test_tauri_uses_cross_platform_hook_and_platform_bundle_targets() -> None:
    repository = Path(__file__).parents[1]
    base_config = json.loads(
        (repository / "desktop/src-tauri/tauri.conf.json").read_text(encoding="utf-8")
    )
    windows_config = json.loads(
        (repository / "desktop/src-tauri/tauri.windows.conf.json").read_text(encoding="utf-8")
    )

    assert base_config["build"]["beforeBuildCommand"] == "pnpm build && pnpm build:sidecar"
    assert base_config["bundle"]["targets"] == ["deb"]
    assert windows_config["bundle"]["targets"] == ["nsis"]


def test_windows_package_has_required_icon_and_hidden_console_contract() -> None:
    repository = Path(__file__).parents[1]
    windows_config = json.loads(
        (repository / "desktop/src-tauri/tauri.windows.conf.json").read_text(encoding="utf-8")
    )
    icon = repository / "desktop/src-tauri" / windows_config["bundle"]["icon"][0]

    icon_header = icon.read_bytes()[:6]
    assert icon_header[:4] == b"\x00\x00\x01\x00"
    assert int.from_bytes(icon_header[4:], byteorder="little") > 0

    main_source = (repository / "desktop/src-tauri/src/main.rs").read_text(encoding="utf-8")
    engine_source = (repository / "desktop/src-tauri/src/engine.rs").read_text(
        encoding="utf-8"
    )
    assert 'windows_subsystem = "windows"' in main_source
    assert (
        "command.creation_flags(CREATE_NO_WINDOW | CREATE_SUSPENDED);" in engine_source
    )


def test_release_candidate_workflow_is_private_main_only_and_fail_closed() -> None:
    repository = Path(__file__).parents[1]
    workflow = (repository / ".github/workflows/release-candidate.yml").read_text(
        encoding="utf-8"
    )

    assert "\n  workflow_dispatch:" in workflow
    assert "\n  pull_request:" not in workflow
    assert "\n  push:" not in workflow
    assert '"refs/heads/main"' in workflow
    assert "EMAIL_WATCHER_GOOGLE_OAUTH_DESKTOP_JSON_B64" in workflow
    assert "EMAIL_WATCHER_MICROSOFT_OAUTH_PUBLIC_JSON_B64" in workflow
    assert 'if [ -z "$GOOGLE_OAUTH_JSON_B64" ] || [ -z "$MICROSOFT_OAUTH_JSON_B64" ]' in workflow
    assert workflow.count('--expected-mail-provider\", \"gmail') == 1
    assert workflow.count('--expected-mail-provider\", \"microsoft365') == 1
    assert workflow.count("EOM_EMAIL_WATCHER_BUILD_PROFILE: public") == 3
    linux_cargo_sidecar_profile = (
        "name: Build Linux sidecar for Cargo checks\n"
        "        env:\n"
        "          EOM_EMAIL_WATCHER_BUILD_PROFILE: public\n"
        "        run: pnpm --dir desktop build:sidecar"
    )
    assert linux_cargo_sidecar_profile in workflow
    linux_build_profile = (
        "name: Build Linux DEB\n"
        "        env:\n"
        "          EOM_EMAIL_WATCHER_BUILD_PROFILE: public"
    )
    assert linux_build_profile in workflow
    assert (
        "name: Build Windows NSIS installer\n"
        "        env:\n"
        "          EOM_EMAIL_WATCHER_BUILD_PROFILE: public" in workflow
    )
    assert "3005d82a7be885fba36f8688b5967a5b56a0abea" in workflow
    assert "pnpm --dir desktop tauri build --bundles deb" in workflow
    assert "pnpm --dir desktop tauri build --bundles nsis" in workflow
    assert workflow.count("if-no-files-found: error") == 2
    assert workflow.count("retention-days: 7") == 2
    assert "actions/upload-artifact@v7" in workflow
    assert "gh release" not in workflow
    assert "softprops/action-gh-release" not in workflow

    packaging_test = workflow.index("- run: uv run pytest tests/test_desktop_packaging.py")
    sidecar_build = workflow.index(linux_cargo_sidecar_profile)
    cargo_format = workflow.index(
        "cargo fmt --manifest-path desktop/src-tauri/Cargo.toml --check"
    )
    cargo_clippy = workflow.index(
        "cargo clippy --manifest-path desktop/src-tauri/Cargo.toml --all-targets"
    )
    cargo_test = workflow.index(
        "cargo test --manifest-path desktop/src-tauri/Cargo.toml --all-targets"
    )
    linux_deb = workflow.index(linux_build_profile)

    assert packaging_test < sidecar_build
    assert sidecar_build < cargo_format < cargo_clippy < cargo_test < linux_deb


@pytest.mark.parametrize("code,output", [(2, "[]"), (0, "invalid"), (0, "{}"), (0, "[1]")])
def test_packaged_cli_smoke_rejects_failed_or_wrong_reader(monkeypatch, tmp_path, code, output):
    monkeypatch.setattr(
        subprocess, "run", lambda *a, **k: subprocess.CompletedProcess(a, code, output)
    )
    with pytest.raises(smoke_packaged_engine.PackagedEngineSmokeError):
        smoke_packaged_engine._cli_read(tmp_path / "engine", tmp_path / "config", {})


def test_packaged_cli_smoke_calls_same_binary_and_config(monkeypatch, tmp_path):
    calls = []

    def run(argv, **kwargs):
        calls.append((argv, kwargs))
        return subprocess.CompletedProcess(argv, 0, "[]")

    monkeypatch.setattr(subprocess, "run", run)
    binary, config = tmp_path / "engine", tmp_path / "config"
    smoke_packaged_engine._cli_read(binary, config, {"isolated": "yes"})
    assert calls[0][0] == [str(binary), "--cli", "--config", str(config), "recent", "--limit", "1"]
    assert calls[0][1]["env"] == {"isolated": "yes"}
