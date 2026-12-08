#!/usr/bin/env python3
from __future__ import annotations

import json
import os
import re
import shutil
import subprocess
import sys
import tempfile
from collections.abc import Iterator
from contextlib import ExitStack, contextmanager, suppress
from pathlib import Path

from connect_automate.entitlement import APPROVED_RELEASE_AUTHORITIES

from eom_email_watcher.deployment import _unit_payloads
from eom_email_watcher.windows_engine_payload import (
    RUNTIME_DIRECTORY,
    verify_packaged_runtime,
)

SCRIPT_DIRECTORY = Path(__file__).resolve().parent
PROJECT_DIRECTORY = SCRIPT_DIRECTORY.parent
BUILD_DIRECTORY = PROJECT_DIRECTORY / ".sidecar-build"
OUTPUT_DIRECTORY = PROJECT_DIRECTORY / "desktop" / "src-tauri" / "binaries"
ENGINE_NAME = "eom-mail-engine"
TARGET_TRIPLE_PATTERN = re.compile(r"^[A-Za-z0-9_.-]+$")
BUILD_PROFILE_ENVIRONMENT = "EOM_EMAIL_WATCHER_BUILD_PROFILE"
BUILD_PROFILES = frozenset({"development", "public"})
OAUTH_REQUIRED_FIELDS = ("auth_uri", "client_id", "client_secret", "token_uri")
OAUTH_TOKEN_FIELDS = frozenset({"access_token", "refresh_token"})
NON_PRODUCTION_KEY_TOKENS = frozenset({"dev", "example", "fixture", "test"})


class SidecarBuildError(RuntimeError):
    pass


def determine_build_profile() -> str:
    profile = os.environ.get(BUILD_PROFILE_ENVIRONMENT, "development")
    if profile not in BUILD_PROFILES:
        raise SidecarBuildError(
            f"{BUILD_PROFILE_ENVIRONMENT} must be development or public"
        )
    return profile


def validate_build_profile_inputs(
    profile: str,
    google_oauth_source: str | None,
    microsoft_oauth_source: str | None,
    entitlement_keyring_source: str | None,
) -> None:
    if profile != "public":
        return
    missing_mail_identities = [
        name
        for name, value in (
            ("Google", google_oauth_source),
            ("Microsoft 365", microsoft_oauth_source),
        )
        if not value
    ]
    if missing_mail_identities:
        raise SidecarBuildError(
            "Public builds require both Google and Microsoft 365 OAuth client identities; missing "
            + ", ".join(missing_mail_identities)
        )
    if not entitlement_keyring_source:
        raise SidecarBuildError(
            "Public builds require the approved production Connect entitlement key ring"
        )


def _target_family(target_triple: str) -> str:
    components = target_triple.split("-")
    if "windows" in components:
        return "windows"
    if components[-2:] == ["apple", "darwin"]:
        return "macos"
    if "linux" in components:
        return "linux"
    raise SidecarBuildError(f"Unsupported Rust target triple: {target_triple}")


def validate_target_triple(target_triple: str, host_target_triple: str) -> str:
    for triple in (target_triple, host_target_triple):
        if not triple or TARGET_TRIPLE_PATTERN.fullmatch(triple) is None:
            raise SidecarBuildError(f"Unsupported Rust target triple: {triple}")
        _target_family(triple)
    if target_triple != host_target_triple:
        raise SidecarBuildError(
            "PyInstaller must build for the native Rust host target; "
            f"cannot label a {host_target_triple} sidecar as {target_triple}"
        )
    return target_triple


def determine_target_triple() -> str:
    result = subprocess.run(
        ["rustc", "--print", "host-tuple"],
        check=True,
        capture_output=True,
        text=True,
    )
    host_target_triple = result.stdout.strip()
    configured = os.environ.get("CARGO_BUILD_TARGET", host_target_triple)
    return validate_target_triple(configured, host_target_triple)


def executable_suffix(target_triple: str) -> str:
    return ".exe" if _target_family(target_triple) == "windows" else ""


def sidecar_output_path(target_triple: str, *, output_directory: Path | None = None) -> Path:
    suffix = executable_suffix(target_triple)
    directory = OUTPUT_DIRECTORY if output_directory is None else output_directory
    return directory / f"{ENGINE_NAME}-{target_triple}{suffix}"


def _document_keys(value: object) -> Iterator[str]:
    if isinstance(value, dict):
        for key, child in value.items():
            yield str(key)
            yield from _document_keys(child)
    elif isinstance(value, list):
        for child in value:
            yield from _document_keys(child)


def validate_oauth_client(path: Path) -> None:
    if not path.is_file():
        raise SidecarBuildError("Google OAuth Desktop client file is not a regular file")
    try:
        document = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, UnicodeError, json.JSONDecodeError) as exc:
        raise SidecarBuildError("Google OAuth Desktop client file is not valid JSON") from exc
    installed = document.get("installed") if isinstance(document, dict) else None
    if not isinstance(installed, dict):
        raise SidecarBuildError("Google OAuth input must be a downloaded Desktop client JSON file")
    if not all(
        isinstance(installed.get(field), str) and installed[field].strip()
        for field in OAUTH_REQUIRED_FIELDS
    ):
        raise SidecarBuildError("Google OAuth Desktop client JSON is missing required fields")
    if OAUTH_TOKEN_FIELDS.intersection(_document_keys(document)):
        raise SidecarBuildError("Google OAuth Desktop client input must not contain account tokens")


def validate_microsoft_oauth_client(path: Path) -> None:
    if not path.is_file():
        raise SidecarBuildError("Microsoft OAuth public-client file is not a regular file")
    from eom_email_watcher.microsoft365 import (
        MicrosoftConfigurationError,
        load_microsoft_public_client,
    )

    try:
        load_microsoft_public_client(path)
    except MicrosoftConfigurationError as exc:
        raise SidecarBuildError(str(exc)) from exc


def validate_entitlement_keyring(path: Path) -> bytes:
    from connect_automate.connect_windows import read_bounded_regular_file
    from connect_automate.entitlement import (
        MAX_KEYRING_BYTES,
        _parse_keyring,
    )

    try:
        content = read_bounded_regular_file(
            path,
            MAX_KEYRING_BYTES,
            require_private_acl=False,
        )
        keys = _parse_keyring(content)
    except (OSError, ValueError) as exc:
        raise SidecarBuildError("Connect entitlement public-key ring is invalid") from exc
    if not keys:
        raise SidecarBuildError(
            "Connect-enabled release key ring must contain at least one public key"
        )
    for key_id in keys:
        tokens = frozenset(re.split(r"[.-]", key_id))
        if "prod" not in tokens or tokens & NON_PRODUCTION_KEY_TOKENS:
            raise SidecarBuildError(
                "Connect-enabled release key ring contains a non-production key ID"
            )
    if frozenset(keys.items()) != APPROVED_RELEASE_AUTHORITIES:
        raise SidecarBuildError(
            "Connect entitlement key ring does not match the approved production authority"
        )
    return content


def validate_entitlement_keyring_target(target_triple: str) -> None:
    _target_family(target_triple)


@contextmanager
def _staged_build_input(
    source: Path, filename: str, prefix: str, *, build_directory: Path,
) -> Iterator[Path]:
    directory = Path(tempfile.mkdtemp(prefix=prefix, dir=build_directory))
    destination = directory / filename
    try:
        shutil.copyfile(source, destination)
        if os.name != "nt":
            destination.chmod(0o600)
        yield destination
    finally:
        destination.unlink(missing_ok=True)
        with suppress(OSError):
            directory.rmdir()


@contextmanager
def _staged_build_bytes(
    content: bytes, filename: str, prefix: str, *, build_directory: Path,
) -> Iterator[Path]:
    directory = Path(tempfile.mkdtemp(prefix=prefix, dir=build_directory))
    destination = directory / filename
    try:
        destination.write_bytes(content)
        if os.name != "nt":
            destination.chmod(0o600)
        yield destination
    finally:
        destination.unlink(missing_ok=True)
        with suppress(OSError):
            directory.rmdir()


def _publish_sidecar(source: Path, destination: Path) -> None:
    if not source.is_file():
        raise SidecarBuildError(f"PyInstaller did not produce the expected engine: {source}")
    temporary = destination.with_name(f".{destination.name}.tmp-{os.getpid()}")
    try:
        shutil.copy2(source, temporary)
        if os.name != "nt":
            temporary.chmod(0o755)
        os.replace(temporary, destination)
    finally:
        temporary.unlink(missing_ok=True)


def publish_windows_sidecar(source: Path, destination: Path) -> None:
    """Publish an executable and the verified runtime that belongs beside it."""
    runtime = destination.with_name(RUNTIME_DIRECTORY)
    verify_packaged_runtime(source)
    with tempfile.TemporaryDirectory(prefix=".engine-publish-", dir=destination.parent) as stage:
        staging = Path(stage)
        staged_exe = staging / destination.name
        staged_runtime = staging / RUNTIME_DIRECTORY
        shutil.copy2(source, staged_exe)
        shutil.copytree(source.with_name(RUNTIME_DIRECTORY), staged_runtime)
        verify_packaged_runtime(staged_exe)
        prior_runtime = staging / "previous-runtime"
        if runtime.exists():
            runtime.rename(prior_runtime)
        try:
            staged_runtime.rename(runtime)
            os.replace(staged_exe, destination)
        except OSError:
            if runtime.exists():
                runtime.rename(staged_runtime)
            if prior_runtime.exists():
                prior_runtime.rename(runtime)
            raise


def build_sidecar() -> Path:
    profile = determine_build_profile()
    oauth_source_value = os.environ.get("EOM_EMAIL_WATCHER_GOOGLE_OAUTH_CLIENT_FILE")
    microsoft_source_value = os.environ.get(
        "EOM_EMAIL_WATCHER_MICROSOFT_OAUTH_CLIENT_FILE"
    )
    keyring_source_value = os.environ.get("LOCAL_CONNECT_ENTITLEMENT_KEYRING_FILE")
    validate_build_profile_inputs(
        profile,
        oauth_source_value,
        microsoft_source_value,
        keyring_source_value,
    )

    target_triple = determine_target_triple()
    keyring_content = None
    if keyring_source_value:
        validate_entitlement_keyring_target(target_triple)
        keyring_content = validate_entitlement_keyring(Path(keyring_source_value))
    return _package_sidecar(
        target_triple, oauth_source_value, microsoft_source_value, keyring_content
    )


def _package_sidecar(
    target_triple: str,
    oauth_source_value: str | None,
    microsoft_source_value: str | None,
    keyring_content: bytes | None,
    *,
    build_directory: Path | None = None,
    output_directory: Path | None = None,
    catalog_entitlement: Path | None = None,
) -> Path:
    """One packaging owner; callers supply already validated authority bytes.

    The release CLI always goes through build_sidecar's approved-authority check.
    Native qualification calls this same packager with its labelled test authority.
    """
    suffix = executable_suffix(target_triple)
    build_directory = BUILD_DIRECTORY if build_directory is None else build_directory
    output_directory = OUTPUT_DIRECTORY if output_directory is None else output_directory
    output_path = sidecar_output_path(target_triple, output_directory=output_directory)
    for directory in (
        build_directory,
        build_directory / "cache",
        build_directory / "dist",
        build_directory / "spec",
        build_directory / "work",
        output_directory,
    ):
        directory.mkdir(parents=True, exist_ok=True)

    windows = _target_family(target_triple) == "windows"
    pyinstaller_arguments = [
        sys.executable,
        "-m",
        "PyInstaller",
        "--clean",
        "--noconfirm",
        "--distpath",
        str(build_directory / "dist"),
        "--workpath",
        str(build_directory / "work"),
    ]

    with ExitStack() as stack:
        data: list[tuple[str, str]] = []
        for unit in _unit_payloads():
            staged_unit = stack.enter_context(
                _staged_build_bytes(
                    unit.content, unit.name, "deployment-unit.", build_directory=build_directory,
                )
            )
            data.append((str(staged_unit), "eom_email_watcher_data/systemd"))
        expected_mail_providers: list[str] = []
        if oauth_source_value:
            oauth_source = Path(oauth_source_value)
            if not oauth_source.is_file():
                raise SidecarBuildError(
                    "Google OAuth Desktop client file is not a regular file"
                )
            staged_oauth = stack.enter_context(
                _staged_build_input(
                    oauth_source,
                    "google-oauth-client.json",
                    "oauth-client.",
                    build_directory=build_directory,
                )
            )
            validate_oauth_client(staged_oauth)
            data.append((str(staged_oauth), "eom_email_watcher_data"))
            expected_mail_providers.append("gmail")

        if microsoft_source_value:
            microsoft_source = Path(microsoft_source_value)
            if not microsoft_source.is_file():
                raise SidecarBuildError(
                    "Microsoft OAuth public-client file is not a regular file"
                )
            staged_microsoft = stack.enter_context(
                _staged_build_input(
                    microsoft_source,
                    "microsoft-oauth-client.json",
                    "microsoft-oauth-client.",
                    build_directory=build_directory,
                )
            )
            validate_microsoft_oauth_client(staged_microsoft)
            data.append((str(staged_microsoft), "eom_email_watcher_data"))
            expected_mail_providers.append("microsoft365")

        if keyring_content is not None:
            staged_keyring = stack.enter_context(
                _staged_build_bytes(
                    keyring_content,
                    "connect-entitlement-keyring.json",
                    "connect-keyring.",
                    build_directory=build_directory,
                )
            )
            data.append((str(staged_keyring), "connect_automate_data"))

        entrypoint = PROJECT_DIRECTORY / "packaging" / "engine_entry.py"
        if windows:
            spec = build_directory / "spec" / "windows_engine.spec"
            shutil.copy2(PROJECT_DIRECTORY / "packaging" / spec.name, spec)
            inputs = stack.enter_context(_staged_build_bytes(
                json.dumps({
                    "entrypoint": str(entrypoint), "name": ENGINE_NAME, "data": data,
                }).encode("utf-8"),
                "inputs.json", "windows-engine-inputs.", build_directory=build_directory,
            ))
            pyinstaller_arguments.extend([str(spec), "--", str(inputs)])
        else:
            pyinstaller_arguments.extend([
                "--onefile", "--name", ENGINE_NAME,
                "--specpath", str(build_directory / "spec"),
                "--collect-all", "tzdata", "--collect-data", "connect_automate",
            ])
            for source, directory in data:
                pyinstaller_arguments.extend(["--add-data", f"{source}{os.pathsep}{directory}"])
            pyinstaller_arguments.append(str(entrypoint))
        build_environment = os.environ.copy()
        build_environment["PYINSTALLER_CONFIG_DIR"] = str(build_directory / "cache")
        subprocess.run(
            pyinstaller_arguments,
            check=True,
            cwd=PROJECT_DIRECTORY,
            env=build_environment,
        )

    built_path = build_directory / "dist" / f"{ENGINE_NAME}{suffix}"
    if windows:
        publish_windows_sidecar(built_path.parent / ENGINE_NAME / built_path.name, output_path)
    else:
        _publish_sidecar(built_path, output_path)
    smoke_arguments = [
        sys.executable,
        str(SCRIPT_DIRECTORY / "smoke_packaged_engine.py"),
        str(output_path),
    ]
    if windows:
        smoke_arguments.append("--require-windows-runtime")
    smoke_arguments.extend([
        "--expected-entitlement-state",
        "missing" if keyring_content is not None else "authority_unavailable",
    ])
    for provider in expected_mail_providers:
        smoke_arguments.extend(["--expected-mail-provider", provider])
    if catalog_entitlement is not None:
        smoke_arguments.extend(["--catalog-entitlement", str(catalog_entitlement)])
    subprocess.run(
        smoke_arguments,
        check=True,
        cwd=PROJECT_DIRECTORY,
    )
    return output_path


def main() -> None:
    try:
        output_path = build_sidecar()
        if sys.platform == "win32":
            from windows_installer_template import prepare

            prepare(PROJECT_DIRECTORY, BUILD_DIRECTORY)
    except SidecarBuildError as exc:
        print(str(exc), file=sys.stderr)
        raise SystemExit(2) from exc
    except FileNotFoundError as exc:
        print(f"Required sidecar build tool is unavailable: {exc.filename}", file=sys.stderr)
        raise SystemExit(2) from exc
    except subprocess.CalledProcessError as exc:
        raise SystemExit(exc.returncode or 1) from exc
    print(output_path)


if __name__ == "__main__":
    main()
