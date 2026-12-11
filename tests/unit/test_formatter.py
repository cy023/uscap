"""Unit tests for TableFormatter, JsonlFormatter, Hex/ASCII dumps, and uscap decode CLI."""

from __future__ import annotations

import json

from typer.testing import CliRunner

from uscap.cli import app
from uscap.formatter import (
    JsonlFormatter,
    TableFormatter,
    format_hex_ascii_dump,
    format_hex_grouped,
)
from uscap.models import Phase, UnifiedPacket


def _sample_packets() -> list[UnifiedPacket]:
    return [
        UnifiedPacket(
            seq=1,
            ts_us=1_000_000,
            rel_us=0.0,
            delta_us=0.0,
            layer="USB",
            dev="1.12",
            ep="EP0",
            tag=None,
            phase=Phase.CTL,
            raw_hex="80 06 00 01 00 00 12 00",
            full_len=8,
            desc="GET_DESCRIPTOR (DEVICE, len=18)",
        ),
        UnifiedPacket(
            seq=2,
            ts_us=1_000_580,
            rel_us=580.904,
            delta_us=580.904,
            layer="USB",
            dev="1.12",
            ep="EP1 IN",
            tag=1,
            phase=Phase.IN,
            raw_hex="00 80 06 02 1f 00 00 00 50 68 69 73 6f 6e 20 20",
            full_len=36,
            desc="IN (36B)",
        ),
        UnifiedPacket(
            seq=3,
            ts_us=1_001_240,
            rel_us=1240.4,
            delta_us=659.496,
            layer="SCSI",
            dev="2:0:0:0",
            ep=None,
            tag=1,
            phase=Phase.SENSE,
            raw_hex="70 00 02 00 00 00 00 0a 00 00 00 00 3a 00",
            full_len=18,
            desc="NOT READY / MEDIUM NOT PRESENT",
            is_error=True,
        ),
    ]


def test_format_hex_grouped_and_truncation_ellipsis() -> None:
    grouped = format_hex_grouped("12 00 00 00 24 00", max_bytes=16, full_len=6)
    assert grouped == "12 00 00 00  24 00"

    truncated = format_hex_grouped(
        "00 01 02 03 04 05 06 07 08 09 0a 0b",
        max_bytes=8,
        full_len=64,
    )
    assert truncated == "00 01 02 03  04 05 06 07 ..."

    # Displayed bytes == raw bytes, but original full_len was larger (snaplen truncation)
    snaplen_trunc = format_hex_grouped("00 01 02 03", max_bytes=16, full_len=512)
    assert snaplen_trunc == "00 01 02 03 ..."


def test_format_hex_ascii_dump_renders_offsets_hex_and_ascii() -> None:
    raw = "50 68 69 73 6f 6e 00 7f 41 42 43 44 45 46 47 48 31 32"
    dump = format_hex_ascii_dump(raw, width=16)
    lines = dump.splitlines()
    assert len(lines) == 2
    assert lines[0].startswith("0000:")
    assert "Phison..ABCDEFGH" in lines[0]
    assert lines[1].startswith("0010:")
    assert "12" in lines[1]


def test_table_formatter_standard_and_wide_columns() -> None:
    packets = _sample_packets()
    fmt = TableFormatter(wide=False)
    text = fmt.format_table(packets)
    lines = text.splitlines()
    assert "Device" in lines[0]
    assert "Phase" in lines[0]
    assert "Data" in lines[0]
    assert "Description" in lines[0]
    assert "Time(us)" in lines[0]
    assert "Delta(us)" in lines[0]
    assert "1240.400" in text
    assert "659.496" in text
    assert "80 06 00 01  00 00 12 00" in text

    wide_fmt = TableFormatter(wide=True)
    wide_text = wide_fmt.format_table(packets)
    assert "EP" in wide_text.splitlines()[0]
    assert "Tag" in wide_text.splitlines()[0]
    assert "EP1 IN" in wide_text


def test_jsonl_formatter_lossless_round_trip() -> None:
    fmt = JsonlFormatter()
    for pkt in _sample_packets():
        line = fmt.format_packet(pkt)
        assert "\n" not in line
        restored = fmt.parse_line(line)
        assert restored.to_dict() == pkt.to_dict()


def test_cli_decode_auto_type_json_and_invalid_hex() -> None:
    runner = CliRunner()

    # Auto-detect INQUIRY CDB
    r1 = runner.invoke(app, ["decode", "12 00 00 00 24 00"])
    assert r1.exit_code == 0, r1.output
    assert "INQUIRY" in r1.output
    assert "36" in r1.output

    # Auto-detect Fixed Sense
    r2 = runner.invoke(app, ["decode", "70 00 02 00 00 00 00 0a 00 00 00 00 3a 00"])
    assert r2.exit_code == 0, r2.output
    assert "MEDIUM NOT PRESENT" in r2.output

    # Explicit --type errno with --json
    r3 = runner.invoke(app, ["decode", "--type", "errno", "--json", "-32"])
    assert r3.exit_code == 0, r3.output
    data = json.loads(r3.output)
    assert data["kind"] == "USTS"
    assert data["is_error"] is True
    assert data["details"]["bushound_equiv"] == "USBD_STATUS_STALL_PID"

    # Explicit --type uasp
    r4 = runner.invoke(
        app,
        ["decode", "--type", "uasp", "03 00 00 05 00 00 00 00 00 00 00 00 00 00 00 00"],
    )
    assert r4.exit_code == 0, r4.output
    assert "GOOD" in r4.output

    # Invalid hex exits non-zero
    r_bad = runner.invoke(app, ["decode", "ZZ XX"])
    assert r_bad.exit_code != 0
