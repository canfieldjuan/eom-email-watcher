from __future__ import annotations

import hashlib
import json
import os
import shutil
import sys

import pytest

from eom_email_watcher import windows_cutover
from eom_email_watcher import windows_engine_payload as payload
from eom_email_watcher.source_locks import SOURCE_LOCK_PROTOCOL, SourceProtocolUnavailable


@pytest.fixture
def runtime(tmp_path):
    directory = tmp_path / payload.RUNTIME_DIRECTORY
    (directory / "lib").mkdir(parents=True)
    (directory / "python313.dll").write_bytes(b"python fixture")
    (directory / "lib" / "module.pyd").write_bytes(b"module fixture")
    return directory


@pytest.fixture
def inventory(runtime):
    return payload.collect_runtime(runtime).model_dump_json().encode()


@pytest.mark.parametrize("path", [
    "/dll", "C:/dll", "C:dll", "../dll", "lib/../dll", "lib//dll", "lib/./dll",
    "lib\\dll", "lib/dll:stream", "lib/dll.", "lib/CON.txt", "lib/dll?",
])
def test_runtime_inventory_refuses_ambiguous_or_nonrelative_path(path):
    with pytest.raises(ValueError, match="relative Windows runtime path"):
        payload.RuntimeFile(path=path, sha256="0" * 64)


@pytest.mark.parametrize("damage", ["unknown-field", "bool-version", "digest", "duplicate"])
def test_runtime_inventory_has_closed_versioned_fields(inventory, damage):
    record = json.loads(inventory)
    if damage == "unknown-field":
        record["files"][0]["extra"] = True
    elif damage == "bool-version":
        record["version"] = True
    elif damage == "digest":
        record["files"][0]["sha256"] = "z" * 64
    else:
        first = record["files"][0]
        record["files"].append(dict(first, path=first["path"].upper()))
    with pytest.raises(ValueError):
        payload.RuntimeInventory.model_validate_json(json.dumps(record))


@pytest.mark.parametrize("damage", ["missing", "substituted", "extra", "empty-directory"])
def test_inventory_matches_exact_live_runtime_tree(runtime, inventory, damage):
    payload.verify_runtime(runtime, inventory)
    extension = runtime / "lib" / "module.pyd"
    if damage == "missing":
        (runtime / "python313.dll").unlink()
    elif damage == "substituted":
        extension.write_bytes(b"another module")
    elif damage == "extra":
        (runtime / "lib" / "retired.pyd").write_bytes(b"unexpected loader input")
    else:
        (runtime / "empty").mkdir()
    with pytest.raises(ValueError):
        payload.verify_runtime(runtime, inventory)


@pytest.mark.skipif(os.name == "nt", reason="Windows uses the native reparse-point fixture")
def test_runtime_walk_refuses_links(runtime, inventory, tmp_path):
    outside = tmp_path / "outside"
    outside.mkdir()
    (outside / "retired.pyd").write_bytes(b"outside")
    (runtime / "linked").symlink_to(outside, target_is_directory=True)
    with pytest.raises(ValueError, match="Unsafe runtime file"):
        payload.verify_runtime(runtime, inventory)


def test_receipt_uses_hashed_bytes_and_detects_path_replacement(runtime, inventory, monkeypatch):
    binary = runtime.with_name("engine.exe")
    binary.write_bytes(b"running image")
    replacement = binary.with_name("replacement.exe")
    replacement.write_bytes(b"replacement")
    monkeypatch.setattr(sys, "executable", str(binary))
    monkeypatch.setattr(windows_cutover, "_read_receipt", lambda _: json.dumps({
        "version": 1, "protocol": SOURCE_LOCK_PROTOCOL,
        "engine_sha256": hashlib.sha256(b"running image").hexdigest(),
    }).encode())
    monkeypatch.setattr(windows_cutover, "running_inventory", lambda: inventory)
    seen: list[bytes] = []

    def resource(image):
        seen.append(image)
        replacement.replace(binary)
        return inventory

    monkeypatch.setattr(windows_cutover, "embedded_inventory", resource)
    with pytest.raises(SourceProtocolUnavailable, match="installer update"):
        windows_cutover.verify_installation()
    assert seen == [b"running image"]


def test_mapped_resource_must_match_the_receipt_bound_inventory(runtime, inventory, monkeypatch):
    binary = runtime.with_name("engine.exe")
    monkeypatch.setattr(windows_cutover, "embedded_inventory", lambda _: inventory)
    monkeypatch.setattr(windows_cutover, "running_inventory", lambda: inventory)
    windows_cutover._verify_running_payload(binary, b"engine")
    monkeypatch.setattr(windows_cutover, "running_inventory", lambda: b"other resource")
    with pytest.raises(ValueError, match="differs from the running engine"):
        windows_cutover._verify_running_payload(binary, b"engine")


def test_failed_windows_publication_restores_previous_pair(tmp_path, monkeypatch):
    import build_desktop_sidecar as builder

    def synthetic_pair(name, data):
        binary = tmp_path / name / "engine.exe"
        runtime = binary.with_name(payload.RUNTIME_DIRECTORY)
        runtime.mkdir(parents=True)
        (runtime / f"{name}.dll").write_bytes(data)
        binary.write_text(payload.collect_runtime(runtime).model_dump_json(), encoding="utf-8")
        return binary

    def verify_fixture(binary):
        return payload.verify_runtime(
            binary.with_name(payload.RUNTIME_DIRECTORY), binary.read_bytes(),
        )

    previous = synthetic_pair("previous", b"previous runtime")
    candidate = synthetic_pair("candidate", b"candidate runtime")
    previous_image = previous.read_bytes()
    monkeypatch.setattr(builder, "verify_packaged_runtime", verify_fixture)
    replace = os.replace

    def refuse_executable_replacement(source, destination):
        if destination == previous:
            raise PermissionError("fixture file in use")
        return replace(source, destination)

    with monkeypatch.context() as patch:
        patch.setattr(builder.os, "replace", refuse_executable_replacement)
        with pytest.raises(PermissionError, match="fixture file in use"):
            builder.publish_windows_sidecar(candidate, previous)
    assert previous.read_bytes() == previous_image
    verify_fixture(previous)
    builder.publish_windows_sidecar(candidate, previous)
    assert previous.read_bytes() == candidate.read_bytes()
    assert verify_fixture(previous).files[0].path == "candidate.dll"


@pytest.mark.skipif(os.name != "nt", reason="native Windows named PE resource fixture")
def test_windows_reads_built_pe_resource_and_rejects_a_missing_resource(
    runtime, inventory, tmp_path,
):
    from PyInstaller.utils.win32.winresource import add_or_update_resource

    binary = tmp_path / "synthetic.exe"
    shutil.copy2(sys.executable, binary)
    with pytest.raises(ValueError, match="one neutral runtime inventory"):
        payload.verify_packaged_runtime(binary)
    add_or_update_resource(
        str(binary), inventory, payload.INVENTORY_RESOURCE_TYPE,
        [payload.INVENTORY_RESOURCE_NAME], [payload.INVENTORY_RESOURCE_LANGUAGE],
    )
    assert payload.embedded_inventory(binary.read_bytes()) == inventory
    payload.verify_packaged_runtime(binary)
    add_or_update_resource(
        str(binary), b"not a runtime inventory", payload.INVENTORY_RESOURCE_TYPE,
        [payload.INVENTORY_RESOURCE_NAME], [payload.INVENTORY_RESOURCE_LANGUAGE],
    )
    with pytest.raises(ValueError, match="JSON"):
        payload.verify_packaged_runtime(binary)


@pytest.mark.skipif(os.name != "nt", reason="Windows reparse point semantics")
def test_native_runtime_directory_refuses_junction(runtime, tmp_path):
    import subprocess

    outside = tmp_path / "outside"
    outside.mkdir()
    linked = runtime / "linked"
    subprocess.run(
        ["cmd", "/c", "mklink", "/J", str(linked), str(outside)],
        check=True, capture_output=True,
    )
    with pytest.raises(ValueError, match="Reparse point"):
        payload.collect_runtime(runtime)
