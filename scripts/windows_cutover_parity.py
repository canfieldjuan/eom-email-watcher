"""Measured production/qualification payload parity; unexpected deltas stop proof."""

from __future__ import annotations

import argparse
import hashlib
import io
import json
import subprocess
import zipfile
import zlib
from pathlib import Path, PurePosixPath

from windows_cutover_fixture import write_private

from eom_email_watcher.windows_engine_payload import RUNTIME_DIRECTORY, verify_packaged_runtime

ROOT = Path(__file__).resolve().parents[1]
KEYRING = "connect_automate_data/connect-entitlement-keyring.json"
SOURCES = (
    "desktop/src-tauri/windows/hooks.nsh",
    "desktop/src-tauri/windows/cutover.ps1",
    "scripts/build_desktop_sidecar.py",
    "packaging/engine_entry.py",
    "packaging/windows_engine.spec",
    "src/eom_email_watcher/windows_engine_payload.py",
    "src/eom_email_watcher/windows_cutover.py",
    "scripts/windows_installer_template.py",
    "desktop/src-tauri/tauri.windows.conf.json",
)


def digest(path: Path) -> str:
    return hashlib.sha256(path.read_bytes()).hexdigest()


def source_receipt() -> dict:
    return {
        "source_head": subprocess.check_output(
            ["git", "rev-parse", "HEAD"], cwd=ROOT, text=True
        ).strip(),
        "sources": {name: digest(ROOT / name) for name in SOURCES},
    }


def compare_manifests(release: dict, qualification: dict, expected_changes: set) -> list:
    """Closed comparison: same names/types, and exactly the named content deltas."""
    if release.keys() != qualification.keys() or not expected_changes <= release.keys():
        raise ValueError("Payload names differ or required payload is absent")
    changed = []
    for name in sorted(release):
        if release[name]["type"] != qualification[name]["type"]:
            raise ValueError(f"Payload type changed: {name}")
        if release[name] != qualification[name]:
            changed.append(name)
    if set(changed) != expected_changes:
        raise ValueError(
            f"Unexpected payload differences: {changed}; expected {sorted(expected_changes)}"
        )
    return changed


def base_library_manifest(content: bytes) -> dict:
    """Ignore member order only; duplicates, corruption and metadata changes fail."""
    try:
        with zipfile.ZipFile(io.BytesIO(content)) as archive:
            members = []
            seen = set()
            for info in sorted(archive.infolist(), key=lambda item: item.filename):
                if info.filename in seen or info.filename != info.orig_filename:
                    raise ValueError("Duplicate or truncated base_library.zip member name")
                seen.add(info.filename)
                members.append({
                    "name": info.filename,
                    "crc": info.CRC,
                    "size": info.file_size,
                    "date": info.date_time,
                    "sha256": hashlib.sha256(archive.read(info)).hexdigest(),
                    "metadata": {
                        field: getattr(info, field)
                        for field in (
                            "compress_type", "compress_size", "create_system", "create_version",
                            "extract_version", "reserved", "flag_bits", "volume", "internal_attr",
                            "external_attr",
                        )
                    },
                    "extra": info.extra.hex(),
                    "comment": info.comment.hex(),
                })
            return {"members": members, "comment": archive.comment.hex()}
    except (zipfile.BadZipFile, RuntimeError, NotImplementedError, EOFError, zlib.error) as error:
        raise ValueError("Invalid base_library.zip") from error


def _file_manifest(content: bytes, name: str, kind: str) -> dict:
    record = {"type": kind, "size": len(content)}
    if name == "base_library.zip":
        record["zip"] = base_library_manifest(content)
    else:
        record["sha256"] = hashlib.sha256(content).hexdigest()
    return record


def sidecar_manifest(binary: Path, *, require_windows_runtime: bool = False) -> dict:
    from PyInstaller.archive.readers import CArchiveReader

    archive = CArchiveReader(str(binary))
    manifest = {}
    for raw_name, entry in archive.toc.items():
        name = raw_name.replace("\\", "/")
        if name in manifest:
            raise ValueError(f"Duplicate payload name: {name}")
        content = archive.extract(raw_name)
        manifest[name] = _file_manifest(content, name, entry[-1])
    for index, option in enumerate(archive.options):
        name = f"OPTION/{index}"
        if name in manifest:
            raise ValueError("Option collides with a payload name")
        manifest[name] = {"type": "o", "value": option}
    has_windows_runtime = f"pyi-contents-directory {RUNTIME_DIRECTORY}" in archive.options
    if require_windows_runtime and not has_windows_runtime:
        raise ValueError("Expected a Windows one-folder engine")
    if has_windows_runtime:
        inventory = verify_packaged_runtime(binary)
        runtime = binary.with_name(RUNTIME_DIRECTORY)
        for entry in inventory.files:
            if entry.path in manifest:
                raise ValueError(f"Runtime path collides with an archive member: {entry.path}")
            content = (runtime / entry.path).read_bytes()
            if hashlib.sha256(content).hexdigest() != entry.sha256:
                raise ValueError(f"Runtime file changed after inventory verification: {entry.path}")
            manifest[entry.path] = _file_manifest(content, entry.path, "file")
    return manifest


def installer_manifest(installer: Path, destination: Path) -> dict:
    destination.mkdir(mode=0o700)
    result = subprocess.run(
        ["7z", "x", "-y", "-o" + str(destination), str(installer.resolve())],
        check=True,
        capture_output=True,
    )
    write_private(destination.parent / (destination.name + ".log"), result.stdout + result.stderr)
    manifest = {}
    for path in sorted(destination.rglob("*")):
        if path.is_symlink():
            raise ValueError("Installer payload cannot be a symlink")
        if path.is_file():
            manifest[path.relative_to(destination).as_posix()] = {
                "type": "file",
                "size": path.stat().st_size,
                "sha256": digest(path),
            }
    return manifest


def verify(output: Path, installer: Path, engine: Path) -> dict:
    inventory = json.loads((output / "build-inventory.json").read_text())
    release_sources = json.loads((output / "release-sources.json").read_text())
    if (
        source_receipt() != release_sources
        or inventory["source_head"] != release_sources["source_head"]
    ):
        raise ValueError("Production/qualification source inputs changed")
    release_installer, release_engine = (
        output / "release-installer.exe",
        output / "release-engine.exe",
    )
    engines = {
        "release": sidecar_manifest(release_engine, require_windows_runtime=True),
        "qualification": sidecar_manifest(engine, require_windows_runtime=True),
    }
    engine_changes = compare_manifests(engines["release"], engines["qualification"], {KEYRING})
    installers = {
        "release": installer_manifest(release_installer, output / "release-payload"),
        "qualification": installer_manifest(installer, output / "qualification-payload"),
    }
    sidecars = [name for name in installers["release"] if Path(name).name == "eom-mail-engine.exe"]
    if len(sidecars) != 1:
        raise ValueError("Expected exactly one installer sidecar")
    sidecar = sidecars[0]
    if installers["release"][sidecar]["sha256"] != digest(release_engine) or installers[
        "qualification"
    ][sidecar]["sha256"] != digest(engine):
        raise ValueError("Extracted installer does not contain the compared engine")
    runtime_relative = PurePosixPath(sidecar).with_name(RUNTIME_DIRECTORY)
    installer_non_runtime = {}
    for arm, manifest in installers.items():
        verify_packaged_runtime(output / f"{arm}-payload" / sidecar)
        installer_non_runtime[arm] = {
            name: item for name, item in manifest.items()
            if not PurePosixPath(name).is_relative_to(runtime_relative)
        }
    installer_changes = compare_manifests(
        installer_non_runtime["release"], installer_non_runtime["qualification"], {sidecar}
    )
    installer_changes += [(runtime_relative / name).as_posix() for name in engine_changes]
    desktops = [
        name for name in installers["release"] if Path(name).name == "eom-email-watcher-desktop.exe"
    ]
    if len(desktops) != 1:
        raise ValueError("Expected exactly one unchanged desktop payload")
    report = {
        "result": "PASS",
        "source_receipt": release_sources,
        "installer_sha256": digest(installer),
        "release_installer_sha256": digest(release_installer),
        "desktop_sha256": installers["release"][desktops[0]]["sha256"],
        "engine_changes": engine_changes,
        "installer_changes": installer_changes,
        "engine_manifests": engines,
        "installer_manifests": installers,
    }
    write_private(output / "parity.json", json.dumps(report, indent=2).encode())
    inventory["parity"] = {k: v for k, v in report.items() if not k.endswith("manifests")}
    write_private(output / "build-inventory.json", json.dumps(inventory, indent=2).encode())
    print(json.dumps(inventory["parity"], indent=2))
    return report


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument("phase", choices=("record", "verify"))
    parser.add_argument("output", type=Path)
    parser.add_argument("--installer", type=Path)
    parser.add_argument("--engine", type=Path)
    args = parser.parse_args()
    output = args.output.resolve()
    if args.phase == "record":
        output.mkdir(mode=0o700, parents=True, exist_ok=True)
        write_private(
            output / "release-sources.json", json.dumps(source_receipt(), indent=2).encode()
        )
    else:
        if args.installer is None or args.engine is None:
            parser.error("verify requires installer and engine")
        verify(output, args.installer, args.engine)


if __name__ == "__main__":
    main()
