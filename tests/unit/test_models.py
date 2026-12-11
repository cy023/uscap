"""Unit tests for frozen core data contracts in uscap.models."""

from __future__ import annotations

import pytest

from uscap.models import Phase, StorageDevice, UnifiedPacket


def test_phase_enum_contains_all_14_frozen_values() -> None:
    expected = {
        "CTL",
        "IN",
        "OUT",
        "ISOC",
        "USTS",
        "RESET",
        "CDB",
        "SCSI",
        "SENSE",
        "SSTS",
        "SPSTS",
        "ok",
        "ERRNO",
        "PNP",
    }
    actual = {p.value for p in Phase}
    assert actual == expected
    assert len(Phase) == 14
    assert str(Phase.OK) == "ok"
    assert Phase("SENSE") is Phase.SENSE


def test_unified_packet_round_trip_with_defaults_and_details() -> None:
    pkt = UnifiedPacket(
        seq=7,
        ts_us=1_700_000_123,
        rel_us=1240.1156,
        delta_us=219.8154,
        layer="SCSI",
        dev="2:0:0:0",
        phase=Phase.SENSE,
        raw_hex="70 00 02 00 00 00 00 0a 00 00 00 00 3a 00",
        full_len=18,
        desc="NOT READY / MEDIUM NOT PRESENT",
        ep=None,
        tag=42,
        details={"sense_key": "0x02", "asc": "0x3a", "ascq": "0x00"},
        is_error=True,
    )

    as_dict = pkt.to_dict()
    assert as_dict == {
        "seq": 7,
        "ts_us": 1_700_000_123,
        "rel_us": 1240.116,
        "delta_us": 219.815,
        "layer": "SCSI",
        "dev": "2:0:0:0",
        "ep": None,
        "tag": 42,
        "phase": "SENSE",
        "raw_hex": "70 00 02 00 00 00 00 0a 00 00 00 00 3a 00",
        "full_len": 18,
        "desc": "NOT READY / MEDIUM NOT PRESENT",
        "details": {"sense_key": "0x02", "asc": "0x3a", "ascq": "0x00"},
        "is_error": True,
    }

    restored = UnifiedPacket.from_dict(as_dict)
    assert restored.seq == pkt.seq
    assert restored.ts_us == pkt.ts_us
    assert restored.rel_us == 1240.116
    assert restored.delta_us == 219.815
    assert restored.layer == "SCSI"
    assert restored.dev == "2:0:0:0"
    assert restored.ep is None
    assert restored.tag == 42
    assert restored.phase is Phase.SENSE
    assert restored.raw_hex == pkt.raw_hex
    assert restored.full_len == 18
    assert restored.desc == pkt.desc
    assert restored.details == pkt.details
    assert restored.is_error is True


def test_unified_packet_uses_slots_and_default_factories() -> None:
    pkt_a = UnifiedPacket(
        seq=1,
        ts_us=100,
        rel_us=0.0,
        delta_us=0.0,
        layer="USB",
        dev="1.12",
        phase=Phase.CTL,
        raw_hex="80 06 00 01 00 00 12 00",
        full_len=8,
        desc="GET DESCRIPTOR",
    )
    pkt_b = UnifiedPacket(
        seq=2,
        ts_us=200,
        rel_us=100.0,
        delta_us=100.0,
        layer="USB",
        dev="1.12",
        phase=Phase.IN,
        raw_hex="12 01 00 02",
        full_len=18,
        desc="IN",
    )

    pkt_a.details["k"] = "v"
    assert pkt_b.details == {}
    assert pkt_a.is_error is False
    with pytest.raises(AttributeError):
        pkt_a.unexpected_attr = 123  # type: ignore[attr-defined]


def test_storage_device_derived_properties_single_and_multi_lun() -> None:
    dev = StorageDevice(
        vid="0781",
        pid="5583",
        bus=2,
        addr=5,
        port_path="2-1.3",
        usb_speed="5000",
        manufacturer="SanDisk",
        product="Ultra Fit",
        serial="ABC123",
        interface_subclass="06",
        interface_protocol="62",
        driver="uas",
        protocol="UASP",
        scsi_host=4,
        scsi_luns=["4:0:0:0", "4:0:0:1"],
        sd_nodes=["/dev/sda", "/dev/sdb"],
        sg_nodes=["/dev/sg0", "/dev/sg1"],
    )

    assert dev.vid_pid == "0781:5583"
    assert dev.dev_id == "2.5"
    assert dev.sd_node == "/dev/sda"
    assert dev.sg_node == "/dev/sg0"

    d = dev.to_dict()
    assert d["vid_pid"] == "0781:5583"
    assert d["dev_id"] == "2.5"
    assert d["protocol"] == "UASP"
    assert d["usb_speed"] == "5000"
    assert d["scsi_luns"] == ["4:0:0:0", "4:0:0:1"]
    assert d["sd_nodes"] == ["/dev/sda", "/dev/sdb"]
    assert d["sg_nodes"] == ["/dev/sg0", "/dev/sg1"]


def test_storage_device_empty_nodes_return_none() -> None:
    dev = StorageDevice(
        vid="1234",
        pid="5678",
        bus=1,
        addr=3,
        port_path="1-1",
    )
    assert dev.sd_node is None
    assert dev.sg_node is None
    assert dev.protocol == "UNKNOWN"
