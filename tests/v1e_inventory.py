"""One inventory for both wheels and the actual desktop engine."""

from pathlib import PurePosixPath

MODULES = {
    "test_lead_capture_reservation",
    "test_lead_form",
    "test_lead_raw_capture",
    "test_lead_signed_delivery",
    "lead_packaged_proof",
    "test_lead_joint",
    "v1e_sender",
    "v1e_joint",
    "v1e_inventory",
    "v1e_package",
    "v1e_receiver",
    "v1e_wire",
    "v1e_channel",
    "v1e_fixture",
    "v1e_authority",
    "test_v1e_receiver",
    "test_v1e_authority",
    "test_lead_source_auth",
    "test_lead_source_store",
}
DATA = {"lead_form_signed.json", "receiver.json", "jobs.sqlite3", "access.sqlite3"}


def check_inventory(entries):
    for entry in entries:
        path = PurePosixPath(entry.replace("\\", "/").casefold())
        assert path.name not in DATA
        assert path.suffix != ".job"
        for part in path.parts:
            assert MODULES.isdisjoint(part.split("."))
