"""Build and verify the receipt-bound runtime of the Windows one-folder engine."""

from __future__ import annotations

import hashlib
import ntpath
import os
import stat
from collections.abc import Iterator
from contextlib import contextmanager
from pathlib import Path, PureWindowsPath
from typing import Annotated, BinaryIO

from pydantic import BaseModel, ConfigDict, Field, field_validator, model_validator

RUNTIME_DIRECTORY = "eom-mail-engine-runtime"
INVENTORY_RESOURCE_TYPE = 10  # RT_RCDATA
INVENTORY_RESOURCE_NAME = "EW_ENGINE_RUNTIME_V1"
INVENTORY_RESOURCE_LANGUAGE = 0


class RuntimeFile(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True, frozen=True)

    path: str
    sha256: Annotated[str, Field(pattern=r"^[a-f0-9]{64}$")]

    @field_validator("path")
    @classmethod
    def relative_windows_path(cls, value: str) -> str:
        path = PureWindowsPath(value)
        if (
            path.anchor
            or not path.parts
            or path.as_posix() != value
            or any(part == ".." or ntpath.isreserved(part) for part in path.parts)
        ):
            raise ValueError("Invalid relative Windows runtime path")
        return value


class RuntimeInventory(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True, frozen=True)

    version: Annotated[int, Field(ge=1, le=1)]
    files: Annotated[tuple[RuntimeFile, ...], Field(min_length=1)]

    @model_validator(mode="after")
    def unique_windows_paths(self) -> RuntimeInventory:
        if len({PureWindowsPath(entry.path) for entry in self.files}) != len(self.files):
            raise ValueError("Duplicate Windows runtime path")
        return self


def _identity(info: os.stat_result) -> tuple[int, int]:
    return info.st_dev, info.st_ino


def _snapshot(info: os.stat_result) -> tuple[int, int, int, int]:
    return (*_identity(info), info.st_size, info.st_mtime_ns)


def _is_reparse(info: os.stat_result) -> bool:
    return bool(getattr(info, "st_file_attributes", 0) & stat.FILE_ATTRIBUTE_REPARSE_POINT)


@contextmanager
def open_stable_file(path: Path) -> Iterator[BinaryIO]:
    before = path.lstat()
    if not stat.S_ISREG(before.st_mode) or _is_reparse(before):
        raise ValueError(f"Unsafe runtime file: {path.name}")
    with path.open("rb") as stream:
        opened = os.fstat(stream.fileno())
        if not stat.S_ISREG(opened.st_mode) or _snapshot(opened) != _snapshot(before):
            raise ValueError(f"Runtime file changed before it was opened: {path.name}")
        yield stream
        if _snapshot(os.fstat(stream.fileno())) != _snapshot(before):
            raise ValueError(f"Runtime file changed while being read: {path.name}")
        visible = path.lstat()
        if _is_reparse(visible) or _snapshot(visible) != _snapshot(before):
            raise ValueError(f"Runtime file changed at its path: {path.name}")


@contextmanager
def hold_runtime_directory(path: Path) -> Iterator[None]:
    before = path.lstat()
    if not stat.S_ISDIR(before.st_mode) or _is_reparse(before):
        raise ValueError(f"Unsafe runtime directory: {path.name}")
    if os.name == "nt":
        with _windows_directory_handle(path) as descriptor:
            opened = os.fstat(descriptor)
            if not stat.S_ISDIR(opened.st_mode) or _is_reparse(opened):
                raise ValueError(f"Unsafe opened runtime directory: {path.name}")
            if _identity(opened) != _identity(before):
                raise ValueError(f"Runtime directory changed before it was opened: {path.name}")
            yield
            _require_same_directory(path, before)
    else:
        yield
        _require_same_directory(path, before)


def _require_same_directory(path: Path, before: os.stat_result) -> None:
    after = path.lstat()
    if _is_reparse(after) or _identity(after) != _identity(before):
        raise ValueError(f"Runtime directory changed during verification: {path.name}")


@contextmanager
def _windows_directory_handle(path: Path) -> Iterator[int]:
    import ctypes
    import msvcrt
    from ctypes import wintypes

    kernel = ctypes.WinDLL("kernel32", use_last_error=True)
    create = kernel.CreateFileW
    create.argtypes = (
        wintypes.LPCWSTR, wintypes.DWORD, wintypes.DWORD, wintypes.LPVOID, wintypes.DWORD,
        wintypes.DWORD, wintypes.HANDLE,
    )
    create.restype = wintypes.HANDLE
    close = kernel.CloseHandle
    close.argtypes = (wintypes.HANDLE,)
    close.restype = wintypes.BOOL
    read_attributes = 0x80
    share_read_write = 0x3  # Exclude deletion and renaming while traversing children.
    open_existing = 3
    backup_semantics_and_open_reparse_point = 0x02200000
    handle = create(
        str(path), read_attributes, share_read_write, None, open_existing,
        backup_semantics_and_open_reparse_point, None,
    )
    if handle == ctypes.c_void_p(-1).value:
        raise ctypes.WinError(ctypes.get_last_error())
    try:
        descriptor = msvcrt.open_osfhandle(handle, os.O_RDONLY | os.O_NOINHERIT)
    except OSError:
        close(handle)
        raise
    try:
        yield descriptor
    finally:
        os.close(descriptor)


def collect_runtime(root: Path) -> RuntimeInventory:
    def walk(folder: Path) -> Iterator[RuntimeFile]:
        with hold_runtime_directory(folder):
            children = sorted(folder.iterdir())
            if not children:
                raise ValueError(f"Empty directory in the Windows engine runtime: {folder.name}")
            for child in children:
                info = child.lstat()
                if _is_reparse(info):
                    raise ValueError(f"Reparse point in the Windows engine runtime: {child.name}")
                if stat.S_ISDIR(info.st_mode):
                    yield from walk(child)
                else:
                    with open_stable_file(child) as stream:
                        yield RuntimeFile(
                            path=child.relative_to(root).as_posix(),
                            sha256=hashlib.file_digest(stream, "sha256").hexdigest(),
                        )
            if sorted(folder.iterdir()) != children:
                raise ValueError(f"Runtime directory membership changed: {folder.name}")

    return RuntimeInventory(version=1, files=tuple(walk(root)))


def embedded_inventory(image: bytes) -> bytes:
    import pefile

    try:
        with pefile.PE(data=image, fast_load=True) as pe:
            pe.parse_data_directories(
                directories=[pefile.DIRECTORY_ENTRY["IMAGE_DIRECTORY_ENTRY_RESOURCE"]]
            )
            entries = getattr(pe, "DIRECTORY_ENTRY_RESOURCE", None)
            resources = () if entries is None else entries.entries
            matches = [
                language
                for kind in resources if kind.id == INVENTORY_RESOURCE_TYPE
                for name in kind.directory.entries if str(name.name) == INVENTORY_RESOURCE_NAME
                for language in name.directory.entries
            ]
            if len(matches) != 1 or matches[0].id != INVENTORY_RESOURCE_LANGUAGE:
                raise ValueError("Windows engine must have one neutral runtime inventory")
            data = matches[0].data.struct
            content = pe.get_data(data.OffsetToData, data.Size)
            if not content or len(content) != data.Size:
                raise ValueError("Invalid Windows engine runtime inventory resource")
            return content
    except (pefile.PEFormatError, AttributeError) as exc:
        raise ValueError("Invalid Windows engine resource directory") from exc


def running_inventory() -> bytes:
    import ctypes
    from ctypes import wintypes

    kernel = ctypes.WinDLL("kernel32", use_last_error=True)
    find = kernel.FindResourceW
    find.argtypes = (wintypes.HMODULE, wintypes.LPCWSTR, ctypes.c_void_p)
    find.restype = wintypes.HANDLE
    size = kernel.SizeofResource
    size.argtypes = (wintypes.HMODULE, wintypes.HANDLE)
    size.restype = wintypes.DWORD
    load = kernel.LoadResource
    load.argtypes = (wintypes.HMODULE, wintypes.HANDLE)
    load.restype = wintypes.HANDLE
    lock = kernel.LockResource
    lock.argtypes = (wintypes.HANDLE,)
    lock.restype = ctypes.c_void_p

    resource = find(None, INVENTORY_RESOURCE_NAME, INVENTORY_RESOURCE_TYPE)
    if not resource:
        raise ValueError("Running Windows engine has no runtime inventory")
    byte_count = size(None, resource)
    loaded = load(None, resource)
    data = lock(loaded) if loaded else None
    if not data or not byte_count:
        raise ValueError("Running Windows engine runtime inventory is unreadable")
    return ctypes.string_at(data, byte_count)


def verify_runtime(runtime: Path, content: bytes) -> RuntimeInventory:
    expected = RuntimeInventory.model_validate_json(content)
    actual = collect_runtime(runtime)
    expected_files = {PureWindowsPath(entry.path): entry.sha256 for entry in expected.files}
    actual_files = {PureWindowsPath(entry.path): entry.sha256 for entry in actual.files}
    if expected_files != actual_files:
        raise ValueError("Windows engine runtime differs from its embedded inventory")
    return expected


def verify_packaged_runtime(binary: Path) -> RuntimeInventory:
    with open_stable_file(binary) as stream:
        content = embedded_inventory(stream.read())
    return verify_runtime(binary.with_name(RUNTIME_DIRECTORY), content)
