"""The read-only macOS backend, on Linux: a fake IOKit (tests/fake_ioav.py) and a fake ioreg stand in for the Mac."""

from __future__ import annotations

import ctypes
import json
import plistlib
from pathlib import Path
from typing import Any

import pytest

import osdless
from fake_ioav import FakeIoKit
from rig import FIXTURES, Rig

IOREG = FIXTURES / "macos" / "ioreg-PG39WCDM.plist"
FAKE_IOREG = """
import json, os, sys, time
with open(os.environ["FAKE_HELPER_LOG"], "a") as f:
    f.write(json.dumps({"tool": "ioreg", "argv": sys.argv[1:], "pid": os.getpid(), "t": time.time()}) + "\\n")
usb = "IOUSB" in sys.argv
sys.stdout.buffer.write(open(os.environ["FAKE_IOREG_USB_PLIST" if usb else "FAKE_IOREG_PLIST"], "rb").read())
"""
FAKE_SYSCTL = "print('Apple M4 Pro')\n"
READ_COMMANDS = (("list",), ("status",), ("features",), ("get", "FD"), ("status", "--json"))


class Mac:
    def __init__(self, rig: Rig, monkeypatch: pytest.MonkeyPatch, *, fast: bool = True) -> None:
        self.rig = rig
        gap, wait = (0.002, 0.001) if fast else (osdless.MIN_GAP, osdless.IOAV_REPLY_WAIT)
        if fast:
            monkeypatch.setattr(osdless, "MIN_GAP", gap)
            monkeypatch.setattr(osdless, "IOAV_REPLY_WAIT", wait)
        self.io = FakeIoKit(rig.fixture, gap=gap * 0.9, wait=wait * 0.9)
        monkeypatch.setattr(osdless, "MACOS", True)
        monkeypatch.setattr(osdless, "IoKit", lambda: self.io)
        monkeypatch.setattr(osdless.platform, "mac_ver", lambda: ("26.7.3", ("", "", ""), "arm64"))
        rig._script(rig.bin / "ioreg", FAKE_IOREG)
        rig._script(rig.bin / "sysctl", FAKE_SYSCTL)
        self.plist = rig.root / "ioreg.plist"
        self.nodes: list[dict[str, Any]] = plistlib.loads(IOREG.read_bytes())
        self.set_nodes(self.nodes)
        monkeypatch.setenv("FAKE_IOREG_PLIST", str(self.plist))

    def set_nodes(self, nodes: list[dict[str, Any]]) -> None:
        self.plist.write_bytes(plistlib.dumps(nodes))

    def add_display(self, serial: str) -> None:
        node = json.loads(json.dumps(self.nodes[1]))
        node["IONameMatched"] = "dispext1,t604x"
        node["DisplayAttributes"]["ProductAttributes"]["AlphanumericSerialNumber"] = serial
        self.set_nodes([*self.nodes, node])

    def finish(self) -> None:
        assert self.io.violations == [], "osdless sent something it must never send"
        assert self.rig.calls() == [], "ddcutil ran on macOS"


@pytest.fixture
def mac(rig: Rig, monkeypatch: pytest.MonkeyPatch) -> Any:
    instance = Mac(rig, monkeypatch)
    yield instance
    instance.finish()


def report(rig: Rig, *argv: str) -> tuple[dict[str, Any], str]:
    out_dir = rig.root / "reports"
    out_dir.mkdir(exist_ok=True)
    code, out, err = rig.run_cli("report", "--output", str(out_dir), *argv)
    assert code == osdless.EXIT_OK, err
    (path,) = out_dir.glob("osdless-report-*.json")
    return json.loads(path.read_text()), out


def write_commands() -> list[list[str]]:
    commands = []
    for feature in osdless.FEATURES:
        if feature.write is osdless.Write.BIT:
            commands.append([*feature.command, "on"])
        elif feature.write is osdless.Write.CLEAN:
            commands.append([*feature.command, "--yes"])
        else:
            commands.append([*feature.command, feature.choices[0][0], *(["--yes"] if feature.warning else [])])
    return commands


# --- Framing -------------------------------------------------------------------------------------


def test_requests_are_framed_as_ddc_ci_specifies():
    # The DDC/CI standard's own examples, 6E 51 82 01 10 AC and 6E 51 83 F3 00 00 4F, without the addresses.
    assert osdless.ddc_request(bytes([0x01, 0x10])) == bytes.fromhex("82 01 10 ac")
    assert osdless.ddc_request(bytes([0xF3, 0x00, 0x00])) == bytes.fromhex("83 f3 00 00 4f")


@pytest.mark.parametrize(
    "payload",
    [bytes([0x03, 0xFD, 0x00, 0x69]), bytes([0x03, 0x10, 0x00, 0x32]), bytes([0x0C]), bytes([0xF1]), b""],
)
def test_only_reads_can_be_framed(payload):
    with pytest.raises(osdless.Refused, match="does not send"):
        osdless.ddc_request(payload)


def test_never_send_codes_cannot_be_framed_even_as_reads():
    for code in osdless.NEVER_SEND:
        with pytest.raises(osdless.Refused, match="does not send Get VCP"):
            osdless.ddc_request(bytes([0x01, code]))


def good_reply(code: int = 0xFD, result: int = 0) -> bytes:
    body = bytes([0x6E, 0x88, 0x02, result, code, 0x00, 0x00, 0xFD, 0x00, 0x29])
    return body + bytes([osdless.ddc_checksum(0x50, body)])


def test_a_get_vcp_reply_is_checked_byte_by_byte():
    assert osdless.vcp_reply(good_reply(), 0xFD) == osdless.Reading(0xFD, 0x00, 0xFD, 0x00, 0x29)
    assert osdless.vcp_reply(good_reply() + b"\0" * 5, 0xFD) == osdless.Reading(0xFD, 0x00, 0xFD, 0x00, 0x29)
    assert osdless.vcp_reply(None, 0xFD) == "no reply"
    assert osdless.vcp_reply(bytes(11), 0xFD) == "no reply"
    assert osdless.vcp_reply(good_reply()[:10], 0xFD) == "short reply"
    assert osdless.vcp_reply(bytes([0x6E, 0x80, 0xBE]) + bytes(8), 0xFD) == "not a Get VCP reply"
    assert osdless.vcp_reply(good_reply()[:-1] + b"\0", 0xFD) == "bad checksum"
    assert osdless.vcp_reply(good_reply(0x10), 0xFD) == "a reply for 0x10"
    assert osdless.vcp_reply(good_reply(result=1), 0xFD) == osdless.UNSUPPORTED
    assert osdless.vcp_reply(good_reply(result=2), 0xFD) == "result code 0x02"


def test_a_capabilities_reply_is_checked_byte_by_byte():
    body = bytes([0x6E, 0x86, 0xE3, 0x00, 0x20, *b"vcp"])
    fragment = body + bytes([osdless.ddc_checksum(0x50, body)])
    assert osdless.caps_reply(fragment + bytes(20), 0x20) == b"vcp"
    last = bytes([0x6E, 0x83, 0xE3, 0x00, 0x40])
    assert osdless.caps_reply(last + bytes([osdless.ddc_checksum(0x50, last)]), 0x40) == b""
    assert osdless.caps_reply(fragment, 0x40) == "a reply for offset 32"
    assert osdless.caps_reply(fragment[:-1] + b"\0", 0x20) == "bad checksum"
    assert osdless.caps_reply(fragment[:5], 0x20) == "not a capabilities reply"
    assert osdless.caps_reply(good_reply(), 0x20) == "not a capabilities reply"
    assert osdless.caps_reply(None, 0x20) == "no reply"


def test_framebuffers_come_from_the_external_display_only():
    found = osdless.parse_framebuffers(plistlib.loads(IOREG.read_bytes()))
    assert found == [
        osdless.Framebuffer(osdless.Display(None, "dispext0", "AUS", "PG39WCDM", "SYNTHETIC0001"), "DisplayPort")
    ]
    assert osdless.parse_framebuffers({}) == []


# --- Commands ------------------------------------------------------------------------------------


def test_status_on_macos_reads_and_decodes_like_linux(rig, monkeypatch):
    linux = json.loads(rig.run_cli("status", "--json")[1])
    rig.forget_calls()
    monkeypatch.setenv("XDG_CACHE_HOME", str(rig.root / "mac-cache"))
    mac = Mac(rig, monkeypatch)
    code, out, err = rig.run_cli("status", "--json")
    assert code == osdless.EXIT_OK, err
    doc = json.loads(out)
    assert doc["codes"] == linux["codes"]
    assert doc["profile"] == linux["profile"]
    assert doc["caps_source"] == "read live"
    assert doc["display"] == {
        "mfg": "AUS",
        "model": "PG39WCDM",
        "serial": "SYNTHETIC0001",
        "bus": None,
        "connector": "dispext0",
        "transport": "DisplayPort",
    }
    assert mac.io.requests(0xF3)
    mac.finish()


def test_status_text_names_the_backend_and_the_read_only_rule(mac, rig):
    code, out, _ = rig.run_cli("status")
    assert code == osdless.EXIT_OK
    head, profile = out.splitlines()[:2]
    assert head == "AUS:PG39WCDM:SYNTHETIC0001 on dispext0 (DisplayPort, through IOAVService); capabilities read live"
    assert profile == "profile asus-v2-gaming: writes the settings `osdless features` lists"
    assert "0xFD  OLED care          0x0029" in out


def test_list_on_macos(mac, rig):
    code, out, _ = rig.run_cli("list")
    assert code == osdless.EXIT_OK
    assert out.strip() == "AUS:PG39WCDM:SYNTHETIC0001 (dispext0, DisplayPort: read-only)"
    assert mac.io.packets == []
    assert rig.helper_calls("ioreg") == [["-a", "-l", "-r", "-d", "1", "-c", "IOMobileFramebufferShim"]]


def test_features_on_macos_are_untested(mac, rig):
    code, out, _ = rig.run_cli("features", "--json")
    assert code == osdless.EXIT_OK
    rows = json.loads(out)["features"]
    assert {row["status"] for row in rows} == {"untested"}
    assert all("IOAVService on macOS have not been verified" in row["reason"] for row in rows)


def test_report_on_macos(mac, rig):
    doc, out = report(rig)
    assert doc["ddcutil"] is None
    assert doc["system"] == {
        "backend": "IOAVService",
        "macos": "26.7.3",
        "chip": "Apple M4 Pro",
        "kernel": doc["system"]["kernel"],
        "transport": "DisplayPort",
        "pairing": "dispext0 with the only External DCPAVServiceProxy",
    }
    assert doc["display"]["serial"] == "<redacted>"
    assert "SYNTHETIC0001" not in json.dumps(doc) and "SYNTHETIC0001" not in out
    assert doc["capabilities"] == rig.fixture["capabilities"]
    assert doc["registers"] == rig.fixture["registers"]
    assert doc["read_errors"] == {}
    assert doc["profile"]["name"] == "asus-v2-gaming"
    assert {row["status"] for row in doc["features"]} == {"untested"}
    assert "- IOAVService on macOS 26.7.3, Apple M4 Pro" in out
    swept = {p[2] for p in mac.io.requests(0x01)}
    assert swept & osdless.NEVER_SEND == set()


def usb_c(mac: Mac, value: int = 0x1A) -> None:
    mac.io.regs[0x60] = (value, mac.io.regs[0x60][1])


def sets(mac: Mac) -> list[bytes]:
    return mac.io.requests(0x03)


def test_a_write_on_macos_needs_untested_and_sends_one_set_vcp(mac, rig):
    usb_c(mac)
    code, _, err = rig.run_cli("power", "standard")
    assert code == osdless.EXIT_REFUSED
    assert "writes through IOAVService on macOS have not been verified" in err
    assert sets(mac) == []
    code, out, err = rig.run_cli("power", "standard", "--untested", "PG39WCDM")
    assert code == osdless.EXIT_OK, err
    # 6E 51 84 03 E1 00 00 <checksum>: Set VCP 0xE1 = 0, as DDC/CI frames it.
    assert [p.hex(" ") for p in sets(mac)] == [
        "84 03 e1 00 00 " + f"{osdless.ddc_checksum(0x6E ^ 0x51, bytes.fromhex('84 03 e1 00 00')):02x}"
    ]
    assert mac.io.regs[0xE1][0] == 0
    assert "0xE1" in out
    assert rig.writes() == []


def test_a_write_on_macos_is_read_back_and_a_change_that_never_happened_is_reported(mac, rig):
    usb_c(mac)
    mac.io.ignore_sets = True
    code, _, err = rig.run_cli("power", "standard", "--untested", "PG39WCDM")
    assert code == osdless.EXIT_WRITE_UNCONFIRMED, err
    assert len(sets(mac)) == 2, "one retry while the read-back still shows the old value"


def test_a_monitor_silent_after_a_write_on_macos_is_polled_until_it_answers(mac, rig):
    usb_c(mac)
    mac.io.silent_after_set = 0.25
    code, _, err = rig.run_cli("power", "standard", "--untested", "PG39WCDM")
    assert code == osdless.EXIT_OK, err
    assert len(sets(mac)) == 1
    assert mac.io.regs[0xE1][0] == 0


@pytest.mark.parametrize("value", [0x0F, 0x11, 0x12])
def test_a_write_on_macos_is_refused_unless_the_monitor_shows_usb_c(mac, rig, value):
    usb_c(mac, value)
    code, _, err = rig.run_cli("power", "standard", "--untested", "PG39WCDM")
    assert code == osdless.EXIT_REFUSED
    assert "writes only while it shows USB-C" in err
    assert sets(mac) == []


def test_a_write_on_macos_is_refused_when_the_input_cannot_be_read(mac, rig):
    usb_c(mac)
    mac.io.garble[0x60] = -1
    code, _, err = rig.run_cli("power", "standard", "--untested", "PG39WCDM")
    assert code == osdless.EXIT_REFUSED
    assert "not known to show USB-C" in err
    assert sets(mac) == []


def test_oled_clean_is_not_available_on_macos(mac, rig):
    usb_c(mac)
    code, _, err = rig.run_cli("oled", "clean", "--yes", "--untested", "PG39WCDM")
    assert code == osdless.EXIT_REFUSED
    assert "not available on macOS" in err
    assert sets(mac) == []


def test_every_write_command_stays_behind_its_gates_on_macos(mac, rig):
    # Without --untested, and on a monitor showing DisplayPort, nothing may be sent.
    usb_c(mac, 0x0F)
    reads = len(mac.io.packets)
    for argv in write_commands():
        for extra in ((), ("--untested", "PG39WCDM")):
            code, _, _ = rig.run_cli(*argv, *extra)
            assert code == osdless.EXIT_REFUSED, argv
    assert sets(mac) == []
    assert {packet[1] for packet in mac.io.packets} <= {0x01, 0xF3}
    assert len(mac.io.packets) >= reads


def test_a_read_only_runner_cannot_build_or_send_a_set_vcp(mac, rig):
    ddc = osdless.Ioav()
    with pytest.raises(osdless.Refused, match="only reads"):
        ddc.set_vcp(0xE1, 0)
    with pytest.raises(osdless.Refused, match="does not send"):
        osdless.ddc_request(bytes([0x03, 0xE1, 0x00, 0x00]))
    mon = osdless.Monitor(osdless.Ioav(), untested="PG39WCDM")
    mon.connect()
    mon.input_reason = ""
    feature = next(f for f in osdless.FEATURES if f.name == "power")
    mon._fresh[0xE1] = 1
    with pytest.raises(osdless.Refused, match="only reads"):
        mon.set_value(feature, 0, "power standard")
    assert sets(mac) == []


@pytest.mark.parametrize("code", sorted(osdless.NEVER_SEND | osdless.NEVER_WRITE))
def test_a_set_vcp_for_a_forbidden_code_cannot_be_framed_or_sent(code):
    with pytest.raises(osdless.Refused, match="does not send Set VCP"):
        osdless.ddc_request(bytes([0x03, code, 0x00, 0x01]), writes=True)
    kit = object.__new__(osdless.IoKit)
    packet = bytes([0x84, 0x03, code, 0x00, 0x01, 0x00])
    with pytest.raises(osdless.Refused, match="does not send"):
        kit.write_i2c(1, packet, writes=True)


def test_a_set_vcp_frames_as_ddc_ci_specifies():
    body = bytes.fromhex("84 03 e1 00 01")
    assert osdless.ddc_request(bytes([0x03, 0xE1, 0x00, 0x01]), writes=True) == body + bytes(
        [osdless.ddc_checksum(0x6E ^ 0x51, body)]
    )
    for payload in (bytes([0x03, 0xE1]), bytes([0x03, 0xE1, 0, 1, 0]), bytes([0x0C]), bytes([0xF1])):
        with pytest.raises(osdless.Refused, match="does not send"):
            osdless.ddc_request(payload, writes=True)


def test_get_of_a_never_send_code_is_refused_on_macos(mac, rig):
    code, _, err = rig.run_cli("get", "DD")
    assert code == osdless.EXIT_REFUSED
    assert "never-send" in err
    assert mac.io.packets == []


def test_transactions_are_spaced_and_wait_for_their_replies(rig, monkeypatch):
    mac = Mac(rig, monkeypatch, fast=False)
    assert rig.run_cli("get", "10")[0] == osdless.EXIT_OK
    assert len(mac.io.packets) > 3
    mac.finish()


def test_a_garbled_reply_is_asked_for_again(mac, rig):
    mac.io.garble[0x12] = 2
    mac.io.garble[("caps", 32)] = 1
    code, out, _ = rig.run_cli("status")
    assert code == osdless.EXIT_OK
    assert "Contrast           80 / 100" in out
    assert len(mac.io.requests(0x01, 0x12)) == 3


def test_a_read_gives_up_after_a_bounded_number_of_attempts(mac, rig):
    mac.io.garble[0x12] = -1
    code, out, _ = rig.run_cli("status")
    assert code == osdless.EXIT_READ_FAILED
    assert "read failed: bad checksum" in out
    assert len(mac.io.requests(0x01, 0x12)) == osdless.IOAV_ATTEMPTS


def test_an_unsupported_code_is_not_asked_for_again(mac, rig):
    del mac.io.regs[0x12]
    code, _, err = rig.run_cli("get", "12")
    assert code == osdless.EXIT_READ_FAILED
    assert "Unsupported feature code" in err
    assert len(mac.io.requests(0x01, 0x12)) == 1


def test_capabilities_that_never_end_are_cut_off(mac, rig, monkeypatch):
    monkeypatch.setattr(osdless, "CAPS_MAX_LENGTH", 64)
    code, _, err = rig.run_cli("status")
    assert code == osdless.EXIT_READ_FAILED
    assert "runs past 64 bytes" in err


def test_capabilities_that_keep_failing_stop_the_run(mac, rig):
    mac.io.garble[("caps", 0)] = -1
    code, _, err = rig.run_cli("status")
    assert code == osdless.EXIT_READ_FAILED
    assert "reading the capabilities at offset 0 failed: bad checksum" in err
    assert len(mac.io.requests(0xF3)) == osdless.IOAV_ATTEMPTS


# --- Choosing a monitor --------------------------------------------------------------------------


def test_two_external_displays_are_listed_but_not_read(mac, rig):
    mac.add_display("SYNTHETIC0002")
    assert rig.run_cli("list")[1].count("read-only") == 2
    for argv in (("status",), ("--serial", "SYNTHETIC0001", "status")):
        code, _, err = rig.run_cli(*argv)
        assert code == osdless.EXIT_REFUSED
        assert "found 2 displays (PG39WCDM, PG39WCDM) and 1 proxies" in err
    assert mac.io.packets == []


def test_two_proxies_for_one_display_are_not_guessed_between(mac, rig):
    mac.io.proxies = 2
    code, _, err = rig.run_cli("status")
    assert code == osdless.EXIT_REFUSED
    assert "found 1 displays (PG39WCDM) and 2 proxies" in err
    assert mac.io.packets == []


def test_no_external_display(mac, rig):
    mac.set_nodes(mac.nodes[:1])
    for argv in (("list",), ("status",)):
        code, _, err = rig.run_cli(*argv)
        assert code == osdless.EXIT_READ_FAILED
        assert "macOS lists no external display" in err


def test_serial_and_model_choose_on_macos(mac, rig):
    assert rig.run_cli("--serial", "SYNTHETIC0001", "--model", "pg39wcdm", "get", "FD")[0] == osdless.EXIT_OK
    code, _, err = rig.run_cli("--model", "PG34WCDM", "get", "FD")
    assert code == osdless.EXIT_READ_FAILED
    assert "no detected display matches --model PG34WCDM" in err


@pytest.mark.parametrize("selector", [["--bus", "9"], ["--connector", "DP-1"]])
def test_linux_selectors_are_refused_on_macos(mac, rig, selector):
    code, _, err = rig.run_cli(*selector, "status")
    assert code == osdless.EXIT_REFUSED
    assert "on macOS, use --serial or --model" in err
    assert rig.helper_calls("ioreg") == []


# --- Files and platforms -------------------------------------------------------------------------


def test_macos_files_go_where_macos_keeps_them(monkeypatch, tmp_path):
    for name in ("XDG_RUNTIME_DIR", "XDG_CACHE_HOME", "XDG_STATE_HOME"):
        monkeypatch.delenv(name, raising=False)
    monkeypatch.setenv("HOME", str(tmp_path))
    monkeypatch.setenv("TMPDIR", str(tmp_path / "T"))
    monkeypatch.setattr(osdless, "MACOS", True)
    assert osdless.runtime_dir() == tmp_path / "T"
    assert osdless.xdg_dir("XDG_CACHE_HOME", ".cache") == tmp_path / "Library" / "Caches" / "osdless"
    assert osdless.clean_state_file() == tmp_path / "Library" / "Application Support" / "osdless" / "last-clean.json"
    monkeypatch.setenv("XDG_RUNTIME_DIR", str(tmp_path / "run"))
    monkeypatch.setenv("XDG_CACHE_HOME", str(tmp_path / "cache"))
    assert osdless.runtime_dir() == tmp_path / "run"
    assert osdless.xdg_dir("XDG_CACHE_HOME", ".cache") == tmp_path / "cache" / "osdless"
    monkeypatch.setattr(osdless, "MACOS", False)
    monkeypatch.delenv("XDG_RUNTIME_DIR")
    monkeypatch.delenv("XDG_CACHE_HOME")
    assert osdless.runtime_dir() == Path(f"/run/user/{osdless.os.getuid()}")
    assert osdless.xdg_dir("XDG_CACHE_HOME", ".cache") == tmp_path / ".cache" / "osdless"


def test_linux_never_touches_iokit_or_ioreg(rig, monkeypatch):
    def no_iokit() -> None:
        raise AssertionError("IOKit on Linux")

    monkeypatch.setattr(osdless, "IoKit", no_iokit)
    for argv in READ_COMMANDS:
        assert rig.run_cli(*argv)[0] == osdless.EXIT_OK, argv
    assert rig.helper_calls("ioreg") == []


# --- The ctypes layer, against a fake IOKit library -----------------------------------------------


class FakeLibrary:
    """Plays IOKit and CoreFoundation for IoKit's ctypes calls: two proxies, one External, one Embedded."""

    def __init__(self) -> None:
        self.log: list[tuple[Any, ...]] = []
        self.written: list[bytes] = []
        locations = {11: b"External", 12: b"Embedded"}
        proxies = iter([11, 12, 0])
        strings: dict[int, bytes] = {}

        def call(name: str, result: Any = None, effect: Any = None) -> Any:
            def function(*args: Any) -> Any:
                self.log.append((name, *args))
                return effect(*args) if effect else result

            return function

        def create_string(_allocator: Any, text: bytes, _encoding: int) -> int:
            strings[100 + len(strings)] = text
            return 99 + len(strings)

        def matching_services(_port: int, _matching: int, iterator: Any) -> int:
            iterator._obj.value = 7
            return 0

        def location_of(entry: int, key: int, _allocator: Any, _options: int) -> int:
            assert strings[key] == b"Location"
            return 200 + entry

        def string_text(value: int, buffer: Any, size: int, _encoding: int) -> bool:
            buffer.value = locations[value - 200]
            return True

        def write(_service: int, chip: int, host: int, data: Any, size: int) -> int:
            assert (chip, host) == (0x37, 0x51)
            self.written.append(data.raw[:size])
            return 0

        def read(_service: int, chip: int, host: int, data: Any, size: int) -> int:
            assert (chip, host) == (0x37, 0x51)
            data.raw = good_reply().ljust(size, b"\0")
            return 0

        self.CFStringCreateWithCString = call("CFStringCreateWithCString", effect=create_string)
        self.CFStringGetCString = call("CFStringGetCString", effect=string_text)
        self.CFGetTypeID = call("CFGetTypeID", 7)
        self.CFStringGetTypeID = call("CFStringGetTypeID", 7)
        self.CFRelease = call("CFRelease")
        self.IOServiceMatching = call("IOServiceMatching", 5)
        self.IOServiceGetMatchingServices = call("IOServiceGetMatchingServices", effect=matching_services)
        self.IOIteratorNext = call("IOIteratorNext", effect=lambda _iterator: next(proxies))
        self.IOObjectRelease = call("IOObjectRelease", 0)
        self.IORegistryEntryCreateCFProperty = call("IORegistryEntryCreateCFProperty", effect=location_of)
        self.IOAVServiceCreateWithService = call("IOAVServiceCreateWithService", effect=lambda _a, proxy: 300 + proxy)
        self.IOAVServiceReadI2C = call("IOAVServiceReadI2C", effect=read)
        self.IOAVServiceWriteI2C = call("IOAVServiceWriteI2C", effect=write)

    def calls(self, name: str) -> list[tuple[Any, ...]]:
        return [entry[1:] for entry in self.log if entry[0] == name]


def test_iokit_opens_only_the_external_proxy_and_reads_through_it(monkeypatch):
    library = FakeLibrary()
    monkeypatch.setattr(osdless.ctypes, "CDLL", lambda path: library)
    io = osdless.IoKit()
    assert library.IOAVServiceReadI2C.argtypes[1:3] == [ctypes.c_uint32, ctypes.c_uint32]
    assert io.external_services() == [311]
    assert library.calls("IOServiceMatching") == [(b"DCPAVServiceProxy",)]
    assert library.calls("IOAVServiceCreateWithService") == [(None, 11)]
    assert library.calls("IOObjectRelease") == [(12,), (7,)], "the Embedded proxy and the iterator"
    assert len(library.calls("CFRelease")) == 3, "two Location values and the key"
    assert io.write_i2c(311, osdless.ddc_request(bytes([0x01, 0xFD]))) == 0
    assert library.written == [bytes.fromhex("82 01 fd 41")]
    assert io.read_i2c(311, 11) == (0, good_reply())
    with pytest.raises(osdless.Refused, match="does not send"):
        io.write_i2c(311, bytes.fromhex("84 03 fd 00 69 00"))
    assert len(library.written) == 1


def test_iokit_that_cannot_load_is_a_read_failure(monkeypatch):
    def missing(path: str) -> None:
        raise OSError(f"{path}: cannot open shared object file")

    monkeypatch.setattr(osdless.ctypes, "CDLL", missing)
    with pytest.raises(osdless.ReadFailed, match="cannot load IOKit"):
        osdless.IoKit()


def usb_plist(mac: Mac, monkeypatch: pytest.MonkeyPatch, *devices: tuple[int, int]) -> None:
    hub = {
        "idVendor": 0x05E3,
        "idProduct": 0x0610,
        "IORegistryEntryChildren": [{"idVendor": vendor, "idProduct": product} for vendor, product in devices],
    }
    path = mac.rig.root / "usb.plist"
    path.write_bytes(plistlib.dumps({"IORegistryEntryChildren": [hub]}))
    monkeypatch.setenv("FAKE_IOREG_USB_PLIST", str(path))


def test_require_usb_reads_the_usb_tree_from_ioreg_on_macos(mac, rig, monkeypatch):
    usb_c(mac)
    usb_plist(mac, monkeypatch, (0x31E3, 0x1322), (0x046D, 0xC548))
    code, _, err = rig.run_cli("power", "standard", "--untested", "PG39WCDM", "--require-usb", "31e3:1322")
    assert code == osdless.EXIT_OK, err
    assert len(sets(mac)) == 1
    assert any("IOUSB" in call for call in rig.helper_calls("ioreg"))


def test_require_usb_refuses_on_macos_when_the_device_is_missing(mac, rig, monkeypatch):
    usb_c(mac)
    usb_plist(mac, monkeypatch, (0x046D, 0xC548))
    code, _, err = rig.run_cli("power", "standard", "--untested", "PG39WCDM", "--require-usb", "31e3")
    assert code == osdless.EXIT_REFUSED
    assert "USB device 31e3 is not attached" in err
    assert sets(mac) == []
    assert mac.io.packets == [], "a refused write must not talk to the monitor"
