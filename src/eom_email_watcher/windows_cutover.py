"""Validate the receipt published by the Windows installer lifecycle owner."""

from __future__ import annotations

import hashlib
import json
import sys
from pathlib import Path

from .windows_engine_payload import (
    RUNTIME_DIRECTORY,
    embedded_inventory,
    hold_runtime_directory,
    open_stable_file,
    running_inventory,
    verify_runtime,
)

RECEIPT_NAME = "windows-source-cutover-v1.json"


def _read_receipt(path: Path) -> bytes:
    from connect_automate.connect_windows import read_bounded_regular_file

    return read_bounded_regular_file(path, 4096, require_private_acl=False)


def _verify_running_payload(binary: Path, image: bytes) -> None:
    inventory = embedded_inventory(image)
    if inventory != running_inventory():
        raise ValueError("Receipt-bound runtime inventory differs from the running engine")
    verify_runtime(binary.with_name(RUNTIME_DIRECTORY), inventory)


def verify_installation() -> None:
    from .source_locks import SOURCE_LOCK_PROTOCOL, SourceProtocolUnavailable

    binary = Path(sys.executable)
    try:
        with hold_runtime_directory(binary.parent):
            record = json.loads(_read_receipt(binary.parent / RECEIPT_NAME).decode("utf-8-sig"))
            if (
                not isinstance(record, dict)
                or type(record.get("version")) is not int
                or record["version"] != 1
            ):
                raise ValueError("Invalid installer receipt")
            if record.get("protocol") != SOURCE_LOCK_PROTOCOL:
                raise ValueError("Unsupported installer protocol")
            with open_stable_file(binary) as handle:
                image = handle.read()
                if hashlib.sha256(image).hexdigest() != record.get("engine_sha256"):
                    raise ValueError("Installer receipt does not name this engine")
                # A retained one-file engine carries its original verifier. This
                # executable always verifies the inventory in its mapped image.
                _verify_running_payload(binary, image)
    except (OSError, ValueError, RuntimeError, ImportError) as exc:
        raise SourceProtocolUnavailable(
            "Windows source-lock upgrade is deferred; complete the Email Watcher installer update"
        ) from exc
