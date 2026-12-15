"""Run explicitly against the engine built by each packaging job, outside its process."""

import hashlib
import json
import os
import shutil
import subprocess
import sys
from pathlib import Path, PurePosixPath

import pytest
import tomlkit
from build_desktop_sidecar import (
    BUILD_PROFILE_ENVIRONMENT,
    SidecarBuildError,
    determine_build_profile,
    publish_windows_sidecar,
)
from packaged_proof_environment import with_empty_user_manager
from PyInstaller.archive.readers import pkg_archive_contents
from smoke_packaged_engine import ENGINE_TIMEOUT_SECONDS, _request, _snapshot_admission_token
from test_config import write_config
from test_lead_capture_reservation import SENDER, body_rule, selected_message

from eom_email_watcher.windows_engine_payload import verify_packaged_runtime


@pytest.fixture(scope="module")
def binary(tmp_path_factory):
    built = Path(os.environ["EW_TEST_ENGINE"]).resolve(strict=True)
    isolated = tmp_path_factory.mktemp("engine") / built.name
    if os.name == "nt":
        publish_windows_sidecar(built, isolated)
    else:
        shutil.copy2(built, isolated)
    print("V1d packaged engine", hashlib.sha256(isolated.read_bytes()).hexdigest())
    return isolated


def test_no_fixture_modules_or_data(binary):
    # Read the outer archive AND embedded Python modules, plus the verified
    # adjacent inventory on Windows. A wheel alone is not the desktop engine.
    entries = set(pkg_archive_contents(str(binary), recursive=True))
    if os.name == "nt":
        entries.update(entry.path for entry in verify_packaged_runtime(binary).files)
    assert {"eom_email_watcher.engine_api", "eom_email_watcher.automation.lead_capture"} <= entries
    fixtures = {
        "test_lead_capture_reservation",
        "test_lead_form",
        "test_lead_raw_capture",
        "test_lead_signed_delivery",
        "lead_packaged_proof",
    }
    included = set()
    for entry in entries:
        path = PurePosixPath(entry.replace("\\", "/"))
        assert path.name != "lead_form_signed.json"
        included.update(fixtures.intersection(path.name.split(".")))
    assert not included


def test_packaged_intake_stays_off(binary, tmp_path, monkeypatch):
    home = tmp_path / "private"
    home.mkdir(mode=0o700)
    env = {
        k: os.environ[k]
        for k in ("PATH", "SYSTEMROOT", "WINDIR", "COMSPEC", "LANG")
        if k in os.environ
    }
    for key in (
        "HOME",
        "USERPROFILE",
        "APPDATA",
        "LOCALAPPDATA",
        "XDG_CONFIG_HOME",
        "XDG_STATE_HOME",
        "TMPDIR",
        "TEMP",
        "TMP",
    ):
        env[key] = str(home)
        monkeypatch.setenv(key, str(home))
    monkeypatch.delenv("STATE_DIRECTORY", raising=False)
    if sys.platform == "linux":
        env = with_empty_user_manager(tmp_path, env)
    store, args = selected_message(home)
    config = home / "config.toml"
    write_config(config)
    profile = tomlkit.parse(config.read_text(encoding="utf-8"))
    profile["database_file"] = str(store.path)
    profile["senders"][0]["email"] = SENDER
    config.write_text(tomlkit.dumps(profile), encoding="utf-8")

    def rows():
        with store.connection() as db:
            return [
                db.execute(f"SELECT * FROM {table} ORDER BY fire_id").fetchall()
                for table in (
                    "automation_fires",
                    "automation_fire_attempts",
                    "lead_capture_intents",
                    "lead_delivery_uploads",
                    "lead_recovery_operations",
                )
            ]

    def pump():
        kwargs = dict(config_path=config, working_directory=home, environment=env)
        snapshot = _request(binary, operation="config.admission.snapshot", payload={}, **kwargs)
        result = _request(
            binary,
            operation="connect.queue.pump",
            payload={"limit": 1},
            admission_token=_snapshot_admission_token(snapshot),
            **kwargs,
        )
        assert result["data"]["items"] == []
        assert rows() == baseline

    def refused(operation, payload, code):
        result = subprocess.run(
            [str(binary)],
            cwd=home,
            env=env,
            capture_output=True,
            timeout=ENGINE_TIMEOUT_SECONDS,
            input=json.dumps(
                dict(protocol=1, config_path=str(config), operation=operation, payload=payload)
            ).encode(),
        )
        assert result.returncode == 2
        response = json.loads(result.stdout)
        assert response["operation"] == operation and response["ok"] is False
        assert response["error"]["code"] == code
        assert rows() == baseline

    baseline = rows()
    assert not any(baseline)
    # Establish that this packaged process actually opens the seeded database.
    recent = _request(
        binary,
        config_path=config,
        operation="inbox.recent",
        payload={"limit": 1},
        working_directory=home,
        environment=env,
    )
    assert [item["message_id"] for item in recent["data"]["items"]] == [args["message_id"]]
    pump()
    original = config.read_bytes()
    for operation in ("automation.rules.put", "automation.rules.put_watched"):
        refused(operation, {"definition": body_rule().model_dump()}, "invalid_rule")
    for option in ("synthetic_admission", "fixture_dkim_resolver"):
        refused("settings.update", {option: True}, "invalid_request")
        flag = "--" + option.replace("_", "-")
        result = subprocess.run(
            [str(binary), "--cli", "--config", str(config), "recent", flag],
            cwd=home,
            env=env,
            capture_output=True,
            timeout=ENGINE_TIMEOUT_SECONDS,
        )
        assert result.returncode == 2 and flag.encode() in result.stderr
        assert rows() == baseline
    assert config.read_bytes() == original
    for name in ("synthetic_admission", "fixture_dkim_resolver"):
        monkeypatch.setenv(BUILD_PROFILE_ENVIRONMENT, name)
        with pytest.raises(SidecarBuildError):
            determine_build_profile()
        profile["profile"] = name
        profile[name] = True
        config.write_text(tomlkit.dumps(profile), encoding="utf-8")
        pump()
        del profile[name]
    config.write_bytes(original)
    env.update(EW_V1D_RECEIVER_PROOF="1", EW_SYNTHETIC_ADMISSION="1", EW_FIXTURE_DKIM_RESOLVER="1")
    pump()
    # Seed the control from outside. Even with test flags, the production
    # pump must leave an actual internal body fire and its one intent untouched.
    fire_id = store.admit_lead_body(**args)
    baseline = rows()
    assert [len(table) for table in baseline] == [1, 1, 1, 0, 0]
    pump()
    assert store.lead_capture_intent(fire_id)[1] is False
    print("V1d packaged rule/settings/profile/CLI/environment inert, seeded capture untouched")
