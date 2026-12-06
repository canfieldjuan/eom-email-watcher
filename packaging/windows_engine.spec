# The packaging owner stages this spec and its validated data inputs for Windows.
import json
import sys
from pathlib import Path

from PyInstaller.utils.hooks import collect_all, collect_data_files

from eom_email_watcher.windows_engine_payload import (
    INVENTORY_RESOURCE_LANGUAGE,
    INVENTORY_RESOURCE_NAME,
    INVENTORY_RESOURCE_TYPE,
    RUNTIME_DIRECTORY,
    collect_runtime,
)

with Path(sys.argv[1]).open(encoding="utf-8") as stream:
    inputs = json.load(stream)

timezone_data, timezone_binaries, timezone_imports = collect_all("tzdata")
analysis = Analysis(
    [inputs["entrypoint"]],
    binaries=timezone_binaries,
    datas=[*timezone_data, *collect_data_files("connect_automate"), *inputs["data"]],
    hiddenimports=timezone_imports,
)
archive = PYZ(analysis.pure)


def assemble_engine(resources):
    return EXE(
        archive,
        analysis.scripts,
        [],
        exclude_binaries=True,
        name=inputs["name"],
        console=True,
        contents_directory=RUNTIME_DIRECTORY,
        resources=resources,
    )


initial = assemble_engine([])
collected = COLLECT(initial, analysis.binaries, analysis.datas, name=inputs["name"])
payload = Path(collected.name)
inventory = collect_runtime(payload / RUNTIME_DIRECTORY)
resource = Path(SPECPATH) / "engine-runtime-inventory.json"
resource.write_bytes(inventory.model_dump_json().encode("utf-8"))
sealed = assemble_engine([
    f"{resource.name},{INVENTORY_RESOURCE_TYPE},{INVENTORY_RESOURCE_NAME},"
    f"{INVENTORY_RESOURCE_LANGUAGE}"
])
# COLLECT has already copied and normalized the exact files the inventory names.
Path(sealed.name).replace(payload / Path(sealed.name).name)
