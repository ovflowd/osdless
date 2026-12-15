"""--require-usb: a write goes out only while a given USB device is attached to this computer."""

from __future__ import annotations

import plistlib
from pathlib import Path

import pytest

import osdless
from rig import Rig

WRITE = ("oled", "saver", "off", "--untested", "PG39WCDM")


def usb_tree(root: Path, *devices: tuple[str, str]) -> None:
    root.mkdir(exist_ok=True)
    for number, (vendor, product) in enumerate(devices, 1):
        device = root / f"1-{number}"
        device.mkdir()
        (device / "idVendor").write_text(vendor + "\n")
        (device / "idProduct").write_text(product + "\n")
    # Interfaces and hubs' ports have no ids, and are skipped.
    (root / "1-1:1.0").mkdir()


@pytest.fixture
def usb(rig: Rig, monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> Path:
    root = tmp_path / "usb"
    monkeypatch.setenv("OSDLESS_USB_ROOT", str(root))
    return root


def test_a_write_goes_out_while_the_device_is_attached(rig, usb):
    usb_tree(usb, ("1d6b", "0002"), ("31e3", "1322"))
    code, _, err = rig.run_cli(*WRITE, "--require-usb", "31e3")
    assert code == osdless.EXIT_OK, err
    assert rig.writes() == [(0xFD, 0x21)]


@pytest.mark.parametrize("spec", ["31e3:1322", "31E3:1322", "31e3", "0x31e3"[2:]])
def test_vendor_and_product_are_matched_in_hex(rig, usb, spec):
    usb_tree(usb, ("31e3", "1322"))
    assert rig.run_cli(*WRITE, "--require-usb", spec)[0] == osdless.EXIT_OK


@pytest.mark.parametrize("spec", ["31e3:0001", "046d", "046d:c548"])
def test_a_write_is_refused_when_the_device_is_not_attached(rig, usb, spec):
    usb_tree(usb, ("31e3", "1322"))
    code, _, err = rig.run_cli(*WRITE, "--require-usb", spec)
    assert code == osdless.EXIT_REFUSED
    assert f"USB device {spec} is not attached" in err
    assert rig.writes() == []
    assert rig.calls() == [], "a refused write must not touch the monitor"


def test_a_write_is_refused_when_the_usb_tree_cannot_be_read(rig, usb):
    code, _, err = rig.run_cli(*WRITE, "--require-usb", "31e3")
    assert code == osdless.EXIT_REFUSED
    assert "cannot tell whether USB device 31e3 is attached" in err
    assert rig.writes() == []


@pytest.mark.parametrize("spec", ["", "wooting", "31e3:", "31e3:1322:1", "12345", "31e3:zz"])
def test_a_bad_spec_is_refused(rig, usb, spec):
    usb_tree(usb, ("31e3", "1322"))
    code, _, err = rig.run_cli(*WRITE, "--require-usb", spec)
    assert code == osdless.EXIT_REFUSED
    assert "--require-usb takes VID or VID:PID" in err
    assert rig.writes() == []


def test_reads_do_not_need_the_device(rig, usb):
    usb_tree(usb, ("1d6b", "0002"))
    for argv in (("status",), ("list",), ("features",), ("get", "FD")):
        assert rig.run_cli(*argv, "--require-usb", "31e3")[0] == osdless.EXIT_OK, argv


def test_ioreg_lists_usb_devices_as_a_tree():
    tree = [{"idVendor": 1, "idProduct": 2, "IORegistryEntryChildren": [{"idVendor": 0x31E3, "idProduct": 0x1322}]}]
    found: list[tuple[int, int]] = []
    osdless.collect_usb_ids(plistlib.loads(plistlib.dumps(tree)), found)
    assert found == [(1, 2), (0x31E3, 0x1322)]
