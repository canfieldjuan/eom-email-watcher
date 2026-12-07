#!/usr/bin/env python3
from __future__ import annotations

import argparse
import hashlib
import json
import os
import re
import shutil
import subprocess
import sys
import tempfile
from pathlib import Path

from packaged_proof_environment import with_empty_user_manager

PROTOCOL_VERSION = 1
ENGINE_TIMEOUT_SECONDS = 90
EXPECTED_ENTITLEMENT_STATES = ("authority_unavailable", "missing")
EXPECTED_MAIL_PROVIDERS = ("gmail", "microsoft365")
PUBLIC_FAILURE_CODES = frozenset(
    {
        "configuration_error",
        "connect_queue_unavailable",
        "conflict",
        "internal_error",
        "invalid_request",
        "outcome_unknown",
        "runtime_error",
        "unsupported_operation",
        "unsupported_protocol",
    }
)


class PackagedEngineSmokeError(RuntimeError):
    pass


class PackagedEngineRequestError(PackagedEngineSmokeError):
    def __init__(self, operation: str, returncode: int, public_code: str | None) -> None:
        self.public_code = public_code
        detail = f"engine code {public_code}" if public_code else "diagnostic omitted"
        super().__init__(f"Packaged engine {operation} exited {returncode}: {detail}")


def verify_bundled_connect_data(binary: Path, *, require_windows_runtime: bool = False) -> None:
    """Check pinned SDK resources in the archive and its verified adjacent runtime."""
    from PyInstaller.utils.hooks import collect_data_files
    from windows_cutover_parity import sidecar_manifest

    try:
        manifest = sidecar_manifest(binary, require_windows_runtime=require_windows_runtime)
    except (OSError, ValueError) as exc:
        raise PackagedEngineSmokeError("Packaged engine payload verification failed") from exc
    resources = collect_data_files("connect_automate")
    if not resources:
        raise PackagedEngineSmokeError("Pinned Connect SDK has no runtime data to verify")
    for source, destination in resources:
        name = (Path(destination) / Path(source).name).as_posix()
        expected = hashlib.sha256(Path(source).read_bytes()).hexdigest()
        if manifest.get(name, {}).get("sha256") != expected:
            raise PackagedEngineSmokeError(f"Packaged Connect data missing or changed: {name}")


def _public_failure_code(output: str, operation: str) -> str | None:
    if len(output) > 4096:
        return None
    try:
        response = json.loads(output)
    except (json.JSONDecodeError, UnicodeError, RecursionError):
        return None
    if (
        not isinstance(response, dict)
        or type(response.get("protocol")) is not int
        or response["protocol"] != PROTOCOL_VERSION
        or response.get("operation") != operation
        or response.get("ok") is not False
        or not isinstance(response.get("error"), dict)
    ):
        return None
    code = response["error"].get("code")
    return code if isinstance(code, str) and code in PUBLIC_FAILURE_CODES else None


def _request(
    binary: Path,
    *,
    config_path: Path,
    operation: str,
    payload: dict[str, object] | None,
    working_directory: Path,
    environment: dict[str, str],
    admission_token: dict[str, object] | None = None,
) -> dict[str, object]:
    request = {
        "config_path": str(config_path),
        "operation": operation,
        "payload": payload or {},
        "protocol": PROTOCOL_VERSION,
    }
    if admission_token is not None:
        request["admission_token"] = admission_token
    result = subprocess.run(
        [str(binary)],
        input=json.dumps(request, separators=(",", ":")),
        capture_output=True,
        cwd=working_directory,
        env=environment,
        text=True,
        timeout=ENGINE_TIMEOUT_SECONDS,
    )
    if result.returncode != 0:
        raise PackagedEngineRequestError(
            operation, result.returncode, _public_failure_code(result.stdout, operation),
        )
    try:
        response = json.loads(result.stdout)
    except json.JSONDecodeError as exc:
        raise PackagedEngineSmokeError(
            f"Packaged engine {operation} returned invalid JSON"
        ) from exc
    if not isinstance(response, dict):
        raise PackagedEngineSmokeError(
            f"Packaged engine {operation} response must be an object"
        )
    if (
        response.get("ok") is not True
        or response.get("operation") != operation
        or response.get("protocol") != PROTOCOL_VERSION
        or not isinstance(response.get("data"), dict)
    ):
        raise PackagedEngineSmokeError(
            f"Packaged engine {operation} did not return a successful v1 response"
        )
    return response


def _snapshot_admission_token(response: dict[str, object]) -> dict[str, object]:
    data = response.get("data")
    token = data.get("token") if isinstance(data, dict) else None
    settings = data.get("settings") if isinstance(data, dict) else None
    digest_pattern = re.compile(r"sha256:[0-9a-f]{64}")
    if (
        not isinstance(settings, dict)
        or not isinstance(token, dict)
        or set(token) != {"version", "revision", "identity"}
        or token.get("version") != 1
        or not isinstance(token.get("revision"), str)
        or digest_pattern.fullmatch(token["revision"]) is None
        or not isinstance(token.get("identity"), str)
        or digest_pattern.fullmatch(token["identity"]) is None
    ):
        raise PackagedEngineSmokeError(
            "Packaged engine admission snapshot returned an invalid public shape"
        )
    return dict(token)


def _cli_read(binary: Path, config_path: Path, environment: dict[str, str]) -> None:
    result = subprocess.run(
        [str(binary), "--cli", "--config", str(config_path), "recent", "--limit", "1"],
        capture_output=True,
        text=True,
        env=environment,
        timeout=ENGINE_TIMEOUT_SECONDS,
    )
    if result.returncode != 0:
        raise PackagedEngineSmokeError("Packaged CLI could not read the engine-owned database")
    try:
        value = json.loads(result.stdout)
    except ValueError as exc:
        raise PackagedEngineSmokeError("Packaged CLI returned invalid JSON") from exc
    if value != []:
        raise PackagedEngineSmokeError("Packaged CLI did not read the empty smoke database")


def smoke_packaged_engine(
    binary: Path,
    expected_entitlement_state: str,
    expected_mail_providers: tuple[str, ...] = (),
    catalog_entitlement: Path | None = None,
    *,
    require_windows_runtime: bool = False,
) -> None:
    if not binary.is_file():
        raise PackagedEngineSmokeError("Packaged engine is not a regular file")
    if expected_entitlement_state not in EXPECTED_ENTITLEMENT_STATES:
        raise PackagedEngineSmokeError("Expected Connect authority state is unsupported")
    unsupported_providers = set(expected_mail_providers) - set(EXPECTED_MAIL_PROVIDERS)
    if unsupported_providers:
        raise PackagedEngineSmokeError("Expected mail provider is unsupported")
    with tempfile.TemporaryDirectory(prefix="eom-mail-engine-smoke-") as temporary_value:
        temporary = Path(temporary_value)
        isolated_binary = temporary / binary.name
        if require_windows_runtime:
            from build_desktop_sidecar import publish_windows_sidecar

            try:
                publish_windows_sidecar(binary, isolated_binary)
            except (OSError, ValueError) as exc:
                raise PackagedEngineSmokeError(
                    "Packaged engine Windows runtime staging failed"
                ) from exc
        else:
            shutil.copy2(binary, isolated_binary)
        if os.name != "nt":
            isolated_binary.chmod(0o755)

        private_root = temporary / "private"
        private_root.mkdir(mode=0o700)
        if os.name != "nt":
            private_root.chmod(0o700)
        config_path = private_root / "config.toml"
        state_home = private_root / "state"
        state_home.mkdir(mode=0o700)
        if os.name != "nt":
            state_home.chmod(0o700)
        environment = os.environ.copy()
        environment.pop("PYTHONHOME", None)
        environment.pop("PYTHONPATH", None)
        environment.pop("STATE_DIRECTORY", None)
        for key in ("APPDATA", "HOME", "LOCALAPPDATA", "USERPROFILE", "XDG_CONFIG_HOME"):
            environment[key] = str(private_root)
        environment["XDG_STATE_HOME"] = str(state_home.resolve())
        if sys.platform == "linux":
            environment = with_empty_user_manager(temporary, environment)

        initialized = _request(
            isolated_binary,
            config_path=config_path,
            operation="config.initialize",
            payload={
                "model_base_url": "http://127.0.0.1:9/v1",
                "model_name": "sidecar-build-smoke",
                "timezone": "America/Chicago",
            },
            working_directory=temporary,
            environment=environment,
        )
        settings = initialized["data"].get("settings")
        if not isinstance(settings, dict) or settings.get("timezone") != "America/Chicago":
            raise PackagedEngineSmokeError(
                "Packaged engine did not preserve the initialized timezone"
            )

        admission = _request(
            isolated_binary,
            config_path=config_path,
            operation="config.admission.snapshot",
            payload=None,
            working_directory=temporary,
            environment=environment,
        )
        admission_token = _snapshot_admission_token(admission)

        watchlist = _request(
            isolated_binary,
            config_path=config_path,
            operation="watchlist.list",
            payload=None,
            working_directory=temporary,
            environment=environment,
        )
        if watchlist["data"].get("items") != []:
            raise PackagedEngineSmokeError("Packaged engine first run did not start empty")

        health = _request(
            isolated_binary,
            config_path=config_path,
            operation="health.get",
            payload=None,
            working_directory=temporary,
            environment=environment,
        )
        if health["data"].get("watchlist_count") != 0:
            raise PackagedEngineSmokeError("Packaged engine health did not report zero senders")
        mail = health["data"].get("mail")
        providers = mail.get("providers") if isinstance(mail, dict) else None
        if not isinstance(providers, list):
            raise PackagedEngineSmokeError(
                "Packaged engine did not advertise mail providers"
            )
        provider_states = {
            item.get("provider"): item.get("connection_available")
            for item in providers
            if isinstance(item, dict)
        }
        if "microsoft365" not in provider_states:
            raise PackagedEngineSmokeError(
                "Packaged engine did not advertise the Microsoft 365 provider"
            )
        for provider in expected_mail_providers:
            if provider_states.get(provider) is not True:
                raise PackagedEngineSmokeError(
                    f"Packaged engine did not embed the expected {provider} identity"
                )

        entitlement = _request(
            isolated_binary,
            config_path=config_path,
            operation="connect.entitlement.status",
            payload=None,
            working_directory=temporary,
            environment=environment,
        )
        if entitlement["data"] != {
            "state": expected_entitlement_state,
            "active": False,
            "automations_active": False,
        }:
            raise PackagedEngineSmokeError(
                "Packaged engine did not report the expected Connect authority state"
            )

        inactive_check = _request(
            isolated_binary,
            config_path=config_path,
            operation="watcher.check",
            payload={"dry_run": False},
            working_directory=temporary,
            environment=environment,
            admission_token=admission_token,
        )
        if inactive_check["data"].get("active") is not False:
            raise PackagedEngineSmokeError(
                "Packaged engine zero-sender watcher check was not safely inactive"
            )

        _cli_read(isolated_binary, config_path, environment)

        if catalog_entitlement is not None:
            from windows_cutover_fixture import reference_provider

            environment["XDG_RUNTIME_DIR"] = str(private_root)
            _request(
                isolated_binary, config_path=config_path,
                operation="connect.entitlement.install",
                payload={"source_path": str(catalog_entitlement.resolve())},
                working_directory=temporary, environment=environment,
            )
            with reference_provider(private_root, manifest_freshness=True) as (provider, _, _):
                catalog = _request(
                    isolated_binary, config_path=config_path, operation="connect.catalog",
                    payload=None, working_directory=temporary, environment=environment,
                )
                items = catalog["data"].get("items", [])
                if not items or any(
                    item.get("provider", {}).get("instance_id") != provider.instance_id
                    for item in items
                ):
                    raise PackagedEngineSmokeError("Packaged catalog did not admit the fixture")
                print("packaged-catalog-smoke: ok")


def main() -> None:
    parser = argparse.ArgumentParser(
        description="Smoke-test one packaged Email Watcher engine binary."
    )
    parser.add_argument("engine_binary", type=Path)
    parser.add_argument(
        "--catalog-entitlement", type=Path,
        help="Signed qualification licence for isolated native catalog acceptance.",
    )
    parser.add_argument(
        "--require-windows-runtime", action="store_true",
        help="Verify the Windows one-folder layout and receipt-bound adjacent runtime.",
    )
    parser.add_argument(
        "--expected-entitlement-state",
        required=True,
        choices=EXPECTED_ENTITLEMENT_STATES,
        help="Authority state embedded in the already-built engine binary.",
    )
    parser.add_argument(
        "--expected-mail-provider",
        action="append",
        choices=EXPECTED_MAIL_PROVIDERS,
        default=[],
        help="Mail provider identity expected in the already-built engine binary.",
    )
    args = parser.parse_args()
    try:
        verify_bundled_connect_data(
            args.engine_binary.resolve(), require_windows_runtime=args.require_windows_runtime,
        )
        smoke_packaged_engine(
            args.engine_binary.resolve(),
            args.expected_entitlement_state,
            tuple(args.expected_mail_provider),
            args.catalog_entitlement,
            require_windows_runtime=args.require_windows_runtime,
        )
    except PackagedEngineSmokeError as exc:
        print(str(exc), file=sys.stderr)
        raise SystemExit(2) from exc
    print("packaged-engine-smoke: ok")


if __name__ == "__main__":
    main()
