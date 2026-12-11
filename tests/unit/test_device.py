"""Unit tests for /sys USB↔SCSI topology scanner and selector resolver."""

from __future__ import annotations

import json
from pathlib import Path

import pytest
from typer.testing import CliRunner

from uscap.cli import app
from uscap.device import DeviceResolutionError, resolve_device_selector, scan_storage_devices


def _write_text(path: Path, text: str) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(text, encoding="utf-8")


def _create_mock_usb_storage_device(
    sysfs: Path,
    *,
    port_path: str,
    bus: int,
    addr: int,
    vid: str,
    pid: str,
    speed: str = "5000",
    manufacturer: str = "Vendor",
    product: str = "USB Drive",
    serial: str = "SER001",
    iface_num: str = "1.0",
    iface_class: str = "08",
    iface_subclass: str = "06",
    iface_protocol: str = "50",
    driver: str = "usb-storage",
    scsi_host: int | None = 2,
    luns: list[tuple[str, str, str]] | None = None,
) -> None:
    """Create a realistic mock /sys/bus/usb/devices/<port_path> tree."""
    usb_dev = sysfs / "bus" / "usb" / "devices" / port_path
    _write_text(usb_dev / "idVendor", f"{vid}\n")
    _write_text(usb_dev / "idProduct", f"{pid}\n")
    _write_text(usb_dev / "busnum", f"{bus}\n")
    _write_text(usb_dev / "devnum", f"{addr}\n")
    _write_text(usb_dev / "speed", f"{speed}\n")
    _write_text(usb_dev / "manufacturer", f"{manufacturer}\n")
    _write_text(usb_dev / "product", f"{product}\n")
    _write_text(usb_dev / "serial", f"{serial}\n")

    iface_dir = usb_dev / f"{port_path}:{iface_num}"
    _write_text(iface_dir / "bInterfaceClass", f"{iface_class}\n")
    _write_text(iface_dir / "bInterfaceSubClass", f"{iface_subclass}\n")
    _write_text(iface_dir / "bInterfaceProtocol", f"{iface_protocol}\n")

    if driver:
        drv_target = sysfs / "bus" / "usb" / "drivers" / driver
        drv_target.mkdir(parents=True, exist_ok=True)
        (iface_dir / "driver").symlink_to(drv_target)

    if scsi_host is not None:
        host_dir = iface_dir / f"host{scsi_host}"
        host_dir.mkdir(parents=True, exist_ok=True)
        for lun_id, sd_name, sg_name in luns or []:
            parts = lun_id.split(":")
            target_dir = host_dir / f"target{parts[0]}:{parts[1]}:{parts[2]}"
            lun_dir = target_dir / lun_id
            if sd_name:
                (lun_dir / "block" / sd_name).mkdir(parents=True, exist_ok=True)
            if sg_name:
                (lun_dir / "scsi_generic" / sg_name).mkdir(parents=True, exist_ok=True)


def test_scan_detects_bot_uasp_multi_lun_and_excludes_non_storage(tmp_path: Path) -> None:
    sysfs = tmp_path / "sys"

    # 1. BOT USB 2.0 flash drive
    _create_mock_usb_storage_device(
        sysfs,
        port_path="1-2",
        bus=1,
        addr=4,
        vid="0781",
        pid="5583",
        speed="480",
        manufacturer="SanDisk",
        product="Ultra Fit",
        serial="BOT001",
        iface_protocol="50",
        driver="usb-storage",
        scsi_host=2,
        luns=[("2:0:0:0", "sda", "sg0")],
    )

    # 2. UASP USB 3.1 NVMe enclosure
    _create_mock_usb_storage_device(
        sysfs,
        port_path="2-1.1",
        bus=2,
        addr=7,
        vid="0bda",
        pid="9210",
        speed="10000",
        manufacturer="Realtek",
        product="RTL9210 NVMe",
        serial="UASP002",
        iface_protocol="62",
        driver="uas",
        scsi_host=3,
        luns=[("3:0:0:0", "sdb", "sg1")],
    )

    # 3. Multi-LUN USB card reader (2 LUNs under one USB device)
    _create_mock_usb_storage_device(
        sysfs,
        port_path="1-4",
        bus=1,
        addr=9,
        vid="058f",
        pid="6366",
        speed="480",
        manufacturer="Alcor",
        product="Dual Card Reader",
        serial="MULTI003",
        iface_protocol="50",
        driver="usb-storage",
        scsi_host=4,
        luns=[
            ("4:0:0:0", "sdc", "sg2"),
            ("4:0:0:1", "sdd", "sg3"),
        ],
    )

    # 4. Non-storage HID keyboard (must be excluded)
    _create_mock_usb_storage_device(
        sysfs,
        port_path="1-1",
        bus=1,
        addr=2,
        vid="046d",
        pid="c52b",
        speed="12",
        manufacturer="Logitech",
        product="Unifying Receiver",
        serial="HID999",
        iface_class="03",
        iface_subclass="01",
        iface_protocol="01",
        driver="usbhid",
        scsi_host=None,
    )

    devices = scan_storage_devices(sysfs_root=sysfs)
    assert len(devices) == 3

    by_id = {d.dev_id: d for d in devices}
    assert set(by_id.keys()) == {"1.4", "1.9", "2.7"}

    bot = by_id["1.4"]
    assert bot.protocol == "BOT"
    assert bot.driver == "usb-storage"
    assert bot.usb_speed == "480"
    assert bot.scsi_host == 2
    assert bot.sd_nodes == ["/dev/sda"]
    assert bot.sg_nodes == ["/dev/sg0"]

    uasp = by_id["2.7"]
    assert uasp.protocol == "UASP"
    assert uasp.driver == "uas"
    assert uasp.usb_speed == "10000"
    assert uasp.interface_protocol == "62"
    assert uasp.sd_node == "/dev/sdb"
    assert uasp.sg_node == "/dev/sg1"

    reader = by_id["1.9"]
    assert reader.protocol == "BOT"
    assert reader.scsi_luns == ["4:0:0:0", "4:0:0:1"]
    assert reader.sd_nodes == ["/dev/sdc", "/dev/sdd"]
    assert reader.sg_nodes == ["/dev/sg2", "/dev/sg3"]


def test_resolve_device_selector_supports_all_formats_and_multi_lun(tmp_path: Path) -> None:
    sysfs = tmp_path / "sys"
    _create_mock_usb_storage_device(
        sysfs,
        port_path="1-4",
        bus=1,
        addr=9,
        vid="058f",
        pid="6366",
        serial="MULTI003",
        iface_protocol="50",
        driver="usb-storage",
        scsi_host=4,
        luns=[
            ("4:0:0:0", "sdc", "sg2"),
            ("4:0:0:1", "sdd", "sg3"),
        ],
    )
    devices = scan_storage_devices(sysfs_root=sysfs)

    # By Bus.Addr
    res = resolve_device_selector("1.9", devices)
    assert res.device.dev_id == "1.9"
    assert res.target_lun is None

    # By VID:PID (case-insensitive)
    res = resolve_device_selector("058F:6366", devices)
    assert res.device.dev_id == "1.9"
    assert res.target_lun is None

    # By specific /dev/sdX on multi-LUN device -> resolves exact target_lun
    res = resolve_device_selector("/dev/sdd", devices)
    assert res.device.dev_id == "1.9"
    assert res.target_lun == "4:0:0:1"

    # By bare sgX or /dev/sgX -> resolves exact target_lun
    res = resolve_device_selector("sg2", devices)
    assert res.device.dev_id == "1.9"
    assert res.target_lun == "4:0:0:0"


def test_resolve_multi_lun_with_empty_first_slot_maps_exact_lun(tmp_path: Path) -> None:
    sysfs = tmp_path / "sys"
    _create_mock_usb_storage_device(
        sysfs,
        port_path="1-5",
        bus=1,
        addr=10,
        vid="058f",
        pid="6366",
        scsi_host=6,
        luns=[
            ("6:0:0:0", "", "sg4"),      # Empty slot (no block device)
            ("6:0:0:1", "sde", "sg5"),   # Card inserted in slot 1
        ],
    )
    devices = scan_storage_devices(sysfs_root=sysfs)
    res = resolve_device_selector("/dev/sde", devices)
    assert res.target_lun == "6:0:0:1"


def test_resolve_device_selector_fails_fast_on_duplicate_vid_pid(tmp_path: Path) -> None:
    sysfs = tmp_path / "sys"
    for addr, serial, sd, sg, host in [
        (4, "SER-AAA", "sda", "sg0", 2),
        (5, "SER-BBB", "sdb", "sg1", 3),
    ]:
        _create_mock_usb_storage_device(
            sysfs,
            port_path=f"1-{addr}",
            bus=1,
            addr=addr,
            vid="0781",
            pid="5583",
            serial=serial,
            scsi_host=host,
            luns=[(f"{host}:0:0:0", sd, sg)],
        )

    devices = scan_storage_devices(sysfs_root=sysfs)
    with pytest.raises(DeviceResolutionError) as exc_info:
        resolve_device_selector("0781:5583", devices)

    msg = str(exc_info.value)
    assert "1.4" in msg
    assert "1.5" in msg
    assert "SER-AAA" in msg
    assert "SER-BBB" in msg


def test_resolve_device_selector_not_found_raises(tmp_path: Path) -> None:
    with pytest.raises(DeviceResolutionError, match="not found"):
        resolve_device_selector("9.99", [])


def test_cli_list_table_and_json(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    sysfs = tmp_path / "sys"
    _create_mock_usb_storage_device(
        sysfs,
        port_path="2-1",
        bus=2,
        addr=3,
        vid="0bda",
        pid="9210",
        speed="10000",
        manufacturer="Realtek",
        product="NVMe Bridge",
        serial="XYZ789",
        iface_protocol="62",
        driver="uas",
        scsi_host=5,
        luns=[("5:0:0:0", "sda", "sg0")],
    )
    monkeypatch.setattr(
        "uscap.cli.scan_storage_devices",
        lambda: scan_storage_devices(sysfs_root=sysfs),
    )

    runner = CliRunner()
    res_json = runner.invoke(app, ["list", "--json"])
    assert res_json.exit_code == 0, res_json.output
    payload = json.loads(res_json.output)
    assert len(payload) == 1
    assert payload[0]["dev_id"] == "2.3"
    assert payload[0]["protocol"] == "UASP"

    res_table = runner.invoke(app, ["list"])
    assert res_table.exit_code == 0, res_table.output
    assert "2.3" in res_table.output
    assert "0bda:9210" in res_table.output
    assert "UASP" in res_table.output
    assert "/dev/sda" in res_table.output


def test_cli_list_empty_prints_friendly_message(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr("uscap.cli.scan_storage_devices", lambda: [])
    runner = CliRunner()
    res = runner.invoke(app, ["list"])
    assert res.exit_code == 0
    assert "No USB Mass Storage devices" in res.output
