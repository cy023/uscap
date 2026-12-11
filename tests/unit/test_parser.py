"""Unit tests for offline SCSI, Sense, USB errno, Setup, BOT, and UASP decoders."""

from __future__ import annotations

import pytest

from uscap.parser import (
    auto_decode,
    decode_cbw,
    decode_cdb,
    decode_csw,
    decode_sense,
    decode_sense_tuple,
    decode_uasp_iu,
    decode_usb_errno,
    decode_usb_setup,
    parse_hex_bytes,
)


def test_parse_hex_bytes_handles_separators_prefixes_and_errors() -> None:
    assert parse_hex_bytes("12 00 00 00 24 00") == bytes([0x12, 0x00, 0x00, 0x00, 0x24, 0x00])
    assert parse_hex_bytes("0x12,0x00:00-24\n00") == bytes([0x12, 0x00, 0x00, 0x24, 0x00])
    assert parse_hex_bytes("55534243") == b"USBC"

    with pytest.raises(ValueError):
        parse_hex_bytes("")
    with pytest.raises(ValueError):
        parse_hex_bytes("12 ZZ 00")
    with pytest.raises(ValueError):
        parse_hex_bytes("123")


@pytest.mark.parametrize(
    ("hex_str", "expected_name", "expected_details"),
    [
        ("00 00 00 00 00 00", "TEST UNIT READY", {"opcode": "0x00"}),
        ("03 00 00 00 12 00", "REQUEST SENSE", {"alloc_len": "18"}),
        ("12 00 00 00 24 00", "INQUIRY", {"evpd": "0", "page_code": "0x00", "alloc_len": "36"}),
        ("12 01 80 00 ff 00", "INQUIRY", {"evpd": "1", "page_code": "0x80", "alloc_len": "255"}),
        ("1a 00 3f 00 c0 00", "MODE SENSE(6)", {"page_code": "0x3f", "alloc_len": "192"}),
        ("1b 00 00 00 02 00", "START STOP UNIT", {"loej": "1", "start": "0"}),
        ("25 00 00 00 00 00 00 00 00 00", "READ CAPACITY(10)", {"opcode": "0x25"}),
        ("28 00 00 00 01 00 00 00 08 00", "READ(10)", {"lba": "256", "blocks": "8"}),
        ("2a 00 00 00 00 10 00 00 04 00", "WRITE(10)", {"lba": "16", "blocks": "4"}),
        ("35 00 00 00 00 00 00 00 00 00", "SYNCHRONIZE CACHE(10)", {"lba": "0", "blocks": "0"}),
        ("42 00 00 00 00 00 00 00 18 00", "UNMAP", {"param_len": "24"}),
        (
            "5a 00 3f 00 00 00 00 00 c0 00",
            "MODE SENSE(10)",
            {"page_code": "0x3f", "alloc_len": "192"},
        ),
        (
            "88 00 00 00 00 00 00 00 02 00 00 00 00 10 00 00",
            "READ(16)",
            {"lba": "512", "blocks": "16"},
        ),
        (
            "8a 00 00 00 00 00 00 01 00 00 00 00 00 08 00 00",
            "WRITE(16)",
            {"lba": "65536", "blocks": "8"},
        ),
        (
            "9e 10 00 00 00 00 00 00 00 00 00 00 00 20 00 00",
            "READ CAPACITY(16)",
            {"service_action": "0x10", "alloc_len": "32"},
        ),
        ("a0 00 00 00 00 00 00 00 01 00 00 00", "REPORT LUNS", {"alloc_len": "256"}),
        ("a1 08 2e 00 01 00 00 00 00 ec 00 00", "ATA PASS-THROUGH(12)", {"ata_cmd": "0xec"}),
        (
            "85 08 2e 00 00 00 01 00 00 00 00 00 00 40 ec 00",
            "ATA PASS-THROUGH(16)",
            {"ata_cmd": "0xec"},
        ),
    ],
)
def test_decode_cdb_core_opcodes(
    hex_str: str,
    expected_name: str,
    expected_details: dict[str, str],
) -> None:
    info = decode_cdb(parse_hex_bytes(hex_str))
    assert info.kind == "CDB"
    assert expected_name in info.summary
    assert info.is_error is False
    for k, v in expected_details.items():
        assert info.details[k] == v


def test_decode_cdb_handles_unknown_and_truncated_bytes_safely() -> None:
    empty = decode_cdb(b"")
    assert empty.kind == "CDB"
    assert "EMPTY" in empty.summary

    unknown = decode_cdb(bytes([0xFF, 0x00, 0x00]))
    assert "UNKNOWN_CMD (0xff)" in unknown.summary

    truncated_read10 = decode_cdb(bytes([0x28, 0x00, 0x01]))
    assert "READ(10)" in truncated_read10.summary
    assert "truncated" in truncated_read10.details


def test_decode_sense_fixed_descriptor_and_ftrace_tuple() -> None:
    # Fixed format (0x70): NOT READY / MEDIUM NOT PRESENT (02/3A/00)
    fixed = parse_hex_bytes("70 00 02 00 00 00 00 0a 00 00 00 00 3a 00 00 00 00 00")
    info = decode_sense(fixed)
    assert info.kind == "SENSE"
    assert info.is_error is True
    assert "NOT READY" in info.summary
    assert "MEDIUM NOT PRESENT" in info.summary
    assert info.details["format"] == "Fixed (current)"
    assert info.details["sense_key"] == "0x02 (NOT READY)"
    assert info.details["asc_ascq"] == "0x3a/0x00"

    # Descriptor format (0x72): ILLEGAL REQUEST / LBA OUT OF RANGE (05/21/00)
    desc = parse_hex_bytes("72 05 21 00 00 00 00 00")
    info_desc = decode_sense(desc)
    assert info_desc.is_error is True
    assert "ILLEGAL REQUEST" in info_desc.summary
    assert "LOGICAL BLOCK ADDRESS OUT OF RANGE" in info_desc.summary
    assert info_desc.details["format"] == "Descriptor (current)"

    # ftrace 3-tuple helper matches decoded meaning
    tup = decode_sense_tuple(0x02, 0x3A, 0x00)
    assert tup.kind == "SENSE"
    assert tup.is_error is True
    assert "MEDIUM NOT PRESENT" in tup.summary
    assert tup.details["sense_key"] == "0x02 (NOT READY)"

    # NO SENSE (0x00) is not error
    no_sense = decode_sense_tuple(0x00, 0x00, 0x00)
    assert no_sense.is_error is False

    # Short/malformed sense buffer does not raise
    short = decode_sense(bytes([0x70, 0x00, 0x05]))
    assert short.kind == "SENSE"
    assert "ILLEGAL REQUEST" in short.summary


@pytest.mark.parametrize(
    ("status", "expected_sub", "expected_bh", "is_err"),
    [
        (0, "OK", "USBD_STATUS_SUCCESS", False),
        (-32, "EPIPE (STALL)", "USBD_STATUS_STALL_PID", True),
        (-110, "ETIMEDOUT", "USBD_STATUS_TIMEOUT", True),
        (-71, "EPROTO", "USBD_STATUS_XACT_ERROR", True),
        (-84, "EILSEQ", "USBD_STATUS_CRC", True),
        (-75, "EOVERFLOW", "USBD_STATUS_BABBLE_DETECTED", True),
        (-104, "ECONNRESET", "USBD_STATUS_CANCELED", True),
        (-2, "ENOENT", "USBD_STATUS_CANCELED", True),
        (-108, "ESHUTDOWN", "STATUS_DEVICE_NOT_CONNECTED", True),
        (-19, "ENODEV", "STATUS_DEVICE_NOT_CONNECTED", True),
        (-121, "EREMOTEIO", "SHORT_PACKET", False),
        (-115, "EINPROGRESS", "PENDING", False),
    ],
)
def test_decode_usb_errno_with_bushound_equivalents(
    status: int,
    expected_sub: str,
    expected_bh: str,
    is_err: bool,
) -> None:
    info = decode_usb_errno(status)
    assert info.kind == "USTS"
    assert expected_sub in info.summary
    assert info.details["bushound_equiv"] == expected_bh
    assert "usb_meaning" in info.details
    assert info.is_error is is_err


def test_decode_usb_errno_unknown_negative_code() -> None:
    info = decode_usb_errno(-999)
    assert info.is_error is True
    assert "-999" in info.summary


def test_decode_usb_setup_standard_and_bot_class_requests() -> None:
    # GET_DESCRIPTOR (Device, len=18)
    get_desc = decode_usb_setup(parse_hex_bytes("80 06 00 01 00 00 12 00"))
    assert "GET_DESCRIPTOR" in get_desc.summary
    assert get_desc.details["descriptor_type"] == "DEVICE (0x01)"
    assert get_desc.is_error is False

    # CLEAR_FEATURE(ENDPOINT_HALT) on EP 0x81 (EP1 IN)
    clear_halt = decode_usb_setup(parse_hex_bytes("02 01 00 00 81 00 00 00"))
    assert "CLEAR_FEATURE(ENDPOINT_HALT)" in clear_halt.summary
    assert "EP1 IN" in clear_halt.summary
    assert clear_halt.is_error is False

    # SET_INTERFACE (altsetting 1 -> e.g. switch to UASP)
    set_iface = decode_usb_setup(parse_hex_bytes("01 0b 01 00 00 00 00 00"))
    assert "SET_INTERFACE" in set_iface.summary
    assert set_iface.details["alt_setting"] == "1"

    # Hub SET_FEATURE(PORT_RESET)
    port_reset = decode_usb_setup(parse_hex_bytes("23 03 04 00 01 00 00 00"))
    assert "PORT_RESET" in port_reset.summary
    assert port_reset.is_error is True

    # BOT BULK_ONLY_MASS_STORAGE_RESET (0x21, 0xFF)
    bot_reset = decode_usb_setup(parse_hex_bytes("21 ff 00 00 00 00 00 00"))
    assert "BULK_ONLY_MASS_STORAGE_RESET" in bot_reset.summary
    assert bot_reset.is_error is True

    # BOT GET_MAX_LUN (0xA1, 0xFE)
    max_lun = decode_usb_setup(parse_hex_bytes("a1 fe 00 00 00 00 01 00"))
    assert "GET_MAX_LUN" in max_lun.summary
    assert max_lun.is_error is False


def test_decode_bot_cbw_and_csw() -> None:
    # 31-byte CBW: tag=0x0000002a (42 LE), len=4096, dir=IN(0x80), lun=0, cdb_len=10, READ(10)
    cbw_bytes = parse_hex_bytes(
        "55 53 42 43 2a 00 00 00 00 10 00 00 80 00 0a "
        "28 00 00 00 01 00 00 00 08 00 00 00 00 00 00 00"
    )
    cbw = decode_cbw(cbw_bytes)
    assert cbw is not None
    assert cbw.kind == "CBW"
    assert cbw.tag == 42
    assert "READ(10)" in cbw.summary
    assert cbw.details["direction"] == "IN"
    assert cbw.details["transfer_len"] == "4096"
    assert cbw.details["lun"] == "0"
    assert cbw.details["cdb_opcode"] == "0x28"
    assert cbw.is_error is False

    # Non-CBW payload returns None
    assert decode_cbw(b"\x00" * 31) is None

    # 13-byte CSW Passed
    csw_ok = decode_csw(parse_hex_bytes("55 53 42 53 2a 00 00 00 00 00 00 00 00"))
    assert csw_ok is not None
    assert csw_ok.tag == 42
    assert csw_ok.is_error is False
    assert "Command Passed" in csw_ok.summary

    # 13-byte CSW Command Failed with residue=4096
    csw_fail = decode_csw(parse_hex_bytes("55 53 42 53 2a 00 00 00 00 10 00 00 01"))
    assert csw_fail is not None
    assert csw_fail.is_error is True
    assert "Command Failed" in csw_fail.summary
    assert csw_fail.details["residue"] == "4096"

    # 13-byte CSW Phase Error (0x02)
    csw_phase = decode_csw(parse_hex_bytes("55 53 42 53 2a 00 00 00 00 00 00 00 02"))
    assert csw_phase is not None
    assert csw_phase.is_error is True
    assert "Phase Error" in csw_phase.summary


def test_decode_uasp_ius_big_endian_tags_and_good_sense_iu() -> None:
    # 1. Command IU (0x01), tag=0x0015 (21 BE), READ(10) LBA=256 blocks=8
    cmd_iu = parse_hex_bytes(
        "01 00 00 15 00 00 00 00 "
        "00 00 00 00 00 00 00 00 "
        "28 00 00 00 01 00 00 00 08 00 00 00 00 00 00 00"
    )
    info_cmd = decode_uasp_iu(cmd_iu)
    assert info_cmd is not None
    assert info_cmd.kind == "UASP"
    assert info_cmd.tag == 21
    assert "Command IU" in info_cmd.summary
    assert "READ(10)" in info_cmd.summary
    assert info_cmd.is_error is False

    # 2. Normal GOOD Sense IU (0x03): status=0x00, sense_len=0 -> MUST NOT be error!
    sense_good = parse_hex_bytes("03 00 00 15 00 00 00 00 00 00 00 00 00 00 00 00")
    info_good = decode_uasp_iu(sense_good)
    assert info_good is not None
    assert info_good.tag == 21
    assert info_good.is_error is False
    assert "GOOD" in info_good.summary

    # 3. Failing Sense IU (0x03): status=0x02 (CHECK CONDITION), sense_len=18 (BE 0x0012)
    sense_err = parse_hex_bytes(
        "03 00 00 15 00 00 02 00 00 00 00 00 00 00 00 12 "
        "70 00 05 00 00 00 00 0a 00 00 00 00 20 00 00 00 00 00"
    )
    info_err = decode_uasp_iu(sense_err)
    assert info_err is not None
    assert info_err.tag == 21
    assert info_err.is_error is True
    assert "CHECK CONDITION" in info_err.summary
    assert "INVALID COMMAND OPERATION CODE" in info_err.summary

    # 4. Response IU (0x04): RC_OVERLAPPED_TAG (0x0A) -> error
    resp_err = parse_hex_bytes("04 00 00 15 00 00 00 0a")
    info_resp = decode_uasp_iu(resp_err)
    assert info_resp is not None
    assert info_resp.is_error is True
    assert "OVERLAPPED_TAG" in info_resp.summary

    # 5. Task Management IU (0x05): LOGICAL_UNIT_RESET (0x08)
    tmf_reset = parse_hex_bytes("05 00 00 16 08 00 00 15 00 00 00 00 00 00 00 00")
    info_tmf = decode_uasp_iu(tmf_reset)
    assert info_tmf is not None
    assert info_tmf.tag == 22
    assert info_tmf.is_error is True
    assert "LOGICAL_UNIT_RESET" in info_tmf.summary


def test_auto_decode_detection_and_explicit_hints() -> None:
    cbw = parse_hex_bytes(
        "55 53 42 43 01 00 00 00 24 00 00 00 80 00 06 "
        "12 00 00 00 24 00 00 00 00 00 00 00 00 00 00 00"
    )
    assert auto_decode(cbw).kind == "CBW"
    assert auto_decode(parse_hex_bytes("55 53 42 53 01 00 00 00 00 00 00 00 00")).kind == "CSW"
    assert auto_decode(parse_hex_bytes("70 00 02 00 00 00 00 0a 00 00 00 00 3a 00")).kind == "SENSE"
    assert auto_decode(parse_hex_bytes("12 00 00 00 24 00")).kind == "CDB"
    assert auto_decode(parse_hex_bytes("80 06 00 01 00 00 12 00"), hint="setup").kind == "CTL"

