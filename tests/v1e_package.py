"""Build from the paired checkouts. Never resolve an installed entitlement."""

import os
import subprocess
import sys
import zipfile
from pathlib import Path

import pytest
from v1e_inventory import check_inventory


@pytest.mark.parametrize(
    "entry",
    [
        "test_lead_joint",
        "tests.v1e_sender",
        "test/v1e_fixture.py",
        "TESTS\\V1E_RECEIVER.PYC",
        "runtime/receiver.json",
        "private/access.sqlite3",
        "jobs.sqlite3",
        "example.job",
    ],
)
def test_inventory_control(entry):
    with pytest.raises(AssertionError):
        check_inventory(["connect_automate.connect", entry])


def test_joint_packages(tmp_path, monkeypatch):
    root = Path(os.environ["EW_V1E_RECEIVER"]).resolve()
    monkeypatch.syspath_prepend(str(root / "tests"))
    import test_automate_runtime as signed
    import v1e_joint as joint
    from connect_automate import entitlement

    joint.pinned()
    for repo, package in [(Path.cwd(), "eom_email_watcher"), (root, "connect_automate")]:
        out = tmp_path / package
        subprocess.run(
            ["uv", "build", "--offline", "--wheel", "--out-dir", str(out), str(repo)],
            check=True,
            timeout=90,
        )
        (wheel,) = out.glob("*.whl")
        with zipfile.ZipFile(wheel) as archive:
            entries = archive.namelist()
            assert package + "/__init__.py" in entries
            check_inventory(entries)
            assert all(name.startswith(package + "/") or ".dist-info/" in name for name in entries)
    # Load the registered entry point directly from the receiver wheel, with
    # only its installation boundary replaced by a disposable signed fixture.
    home = joint.private(tmp_path / "home")
    key = joint.Ed25519PrivateKey.generate()
    env = {
        name: os.environ[name]
        for name in ("SYSTEMROOT", "WINDIR", "PATH", "LANG")
        if name in os.environ
    }
    for name in (
        "HOME",
        "USERPROFILE",
        "APPDATA",
        "LOCALAPPDATA",
        "XDG_CONFIG_HOME",
        "XDG_STATE_HOME",
        "EW_V1E_RECEIVER",
    ):
        env[name] = str(home)
    (home / "keys").write_bytes(signed._ent_keyring(key))
    for features, expected in [
        ([], 1),
        ([entitlement.CONNECT_FEATURE_ID, entitlement.AUTOMATIONS_FEATURE_ID], 0),
    ]:
        (home / "licence").write_bytes(signed._signed_license(key, features))
        (home / "licence").chmod(0o600)
        subprocess.run(
            [sys.executable, "-I", "-c", CHECK_HOST, str(wheel), str(expected)],
            cwd=home,
            env=env,
            timeout=30,
            check=True,
        )
    assert not (home / "local-connect").exists()
    print("V1e isolated wheels and host entry point passed")


CHECK_HOST = """
import sys,importlib.metadata
from pathlib import Path
from datetime import datetime
wheel,expected=sys.argv[1:]
sys.path.insert(0,wheel)
dist,=importlib.metadata.distributions(path=[wheel])
entry,=dist.entry_points.select(group="console_scripts",name="connect-automate-host")
def deny_network(event,args):
    if event in ("socket.bind","socket.connect","socket.getaddrinfo"):
        raise AssertionError("unexpected host networking")
sys.addaudithook(deny_network)
main=entry.load()
from connect_automate.automate import host
from connect_automate import entitlement
assert Path(wheel) in Path(host.__file__).parents
gate=entitlement.EntitlementGate.for_test(path=Path("licence").resolve(),
    keyring_document=Path("keys").read_bytes(),now=datetime.fromisoformat("2026-10-18T12:30:00Z"))
host.AutomateHost.from_installation=classmethod(lambda cls:cls(entitlement=gate))
assert main()==int(expected)
assert not any(name.startswith("v1e_") for name in sys.modules)
"""
