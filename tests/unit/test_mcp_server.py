"""Unit and closed-loop tests for uscap.mcp_server."""

from __future__ import annotations

import stat
from pathlib import Path

import pytest

from uscap.capture import CaptureConfig, CaptureStats, open_secure_file
from uscap.formatter import JsonlFormatter
from uscap.mcp_server import UscapMcpService, build_mcp_server
from uscap.models import Phase, StorageDevice, UnifiedPacket


def _mock_device() -> StorageDevice:
    return StorageDevice(
        vid="0781",
        pid="5583",
        bus=1,
        addr=12,
        port_path="1-2",
        usb_speed="5000",
        manufacturer="SanDisk",
        product="Ultra Fit",
        serial="MCP001",
        protocol="BOT",
        driver="usb-storage",
        scsi_host=2,
        scsi_luns=["2:0:0:0"],
        sd_nodes=["/dev/sda"],
        sg_nodes=["/dev/sg0"],
    )


class _FakeMcpSession:
    """Writes deterministic packets to config.jsonl_path with 0600 permissions."""

    def __init__(self, config: CaptureConfig, packets: list[UnifiedPacket]) -> None:
        self.config = config
        self._packets = packets
        self.target_device = _mock_device()
        self._running = False

    def start(self) -> None:
        self._running = True
        if self.config.jsonl_path is not None:
            fmt = JsonlFormatter()
            with open_secure_file(self.config.jsonl_path) as fh:
                for pkt in self._packets:
                    fh.write(fmt.format_packet(pkt) + "\n")

    def is_running(self) -> bool:
        return self._running

    def stop(self) -> CaptureStats:
        self._running = False
        phase_counts: dict[str, int] = {}
        err_count = 0
        err_preview = []
        for pkt in self._packets:
            phase_counts[pkt.phase.value] = phase_counts.get(pkt.phase.value, 0) + 1
            if pkt.is_error:
                err_count += 1
                if len(err_preview) < 10:
                    err_preview.append(
                        {
                            "seq": pkt.seq,
                            "phase": pkt.phase.value,
                            "desc": pkt.desc,
                            "rel_us": round(pkt.rel_us, 3),
                        }
                    )
        return CaptureStats(
            total_packets=len(self._packets),
            error_count=err_count,
            dropped_packets=0,
            duration_ms=42.5,
            phase_counts=phase_counts,
            error_preview=err_preview,
        )


def _generate_300_packets() -> list[UnifiedPacket]:
    pkts: list[UnifiedPacket] = []
    for i in range(1, 301):
        if i == 150:
            pkts.append(
                UnifiedPacket(
                    seq=i,
                    ts_us=10_000 + i * 10,
                    rel_us=float(i * 10),
                    delta_us=10.0,
                    layer="USB",
                    dev="1.12",
                    ep="EP1 IN",
                    tag=99,
                    phase=Phase.USTS,
                    raw_hex="",
                    full_len=512,
                    desc="-32 EPIPE (STALL)",
                    is_error=True,
                )
            )
        elif i == 151:
            pkts.append(
                UnifiedPacket(
                    seq=i,
                    ts_us=10_000 + i * 10,
                    rel_us=float(i * 10),
                    delta_us=10.0,
                    layer="SCSI",
                    dev="2:0:0:0",
                    tag=99,
                    phase=Phase.SCSI,
                    raw_hex="02",
                    full_len=1,
                    desc="CHECK CONDITION",
                    is_error=True,
                )
            )
        elif i == 152:
            pkts.append(
                UnifiedPacket(
                    seq=i,
                    ts_us=10_000 + i * 10,
                    rel_us=float(i * 10),
                    delta_us=10.0,
                    layer="SCSI",
                    dev="2:0:0:0",
                    tag=99,
                    phase=Phase.SENSE,
                    raw_hex="70 00 05 00 00 00 00 0a 00 00 00 00 20 00",
                    full_len=18,
                    desc="ILLEGAL REQUEST / INVALID COMMAND OPERATION CODE",
                    is_error=True,
                )
            )
        else:
            pkts.append(
                UnifiedPacket(
                    seq=i,
                    ts_us=10_000 + i * 10,
                    rel_us=float(i * 10),
                    delta_us=10.0,
                    layer="SCSI",
                    dev="2:0:0:0",
                    tag=i,
                    phase=Phase.CDB if i % 2 == 1 else Phase.OK,
                    raw_hex="28 00 00 00 00 00 00 00 08 00" if i % 2 == 1 else "00",
                    full_len=10 if i % 2 == 1 else 1,
                    desc="READ(10)" if i % 2 == 1 else "GOOD",
                    is_error=False,
                )
            )
    return pkts


def test_mcp_closed_loop_start_stop_query_search_and_analyze(tmp_path: Path) -> None:
    packets = _generate_300_packets()
    svc = UscapMcpService(
        storage_dir=tmp_path,
        device_scanner=lambda: [_mock_device()],
        session_factory=lambda cfg: _FakeMcpSession(cfg, packets),  # type: ignore[arg-type]
    )

    # 1. List devices
    listed = svc.list_storage_devices()
    assert listed["count"] == 1
    assert listed["devices"][0]["dev_id"] == "1.12"

    # 2. Start capture (requires dev)
    started = svc.start_capture(dev="1.12", snaplen=64)
    cap_id = started["capture_id"]
    assert started["status"] == "running"
    jsonl_path = Path(started["jsonl_path"])
    assert stat.S_IMODE(jsonl_path.stat().st_mode) == 0o600

    # 3. Second concurrent start_capture rejected with active capture_id
    with pytest.raises(ValueError, match=cap_id):
        svc.start_capture(dev="1.12")

    # 4. Stop capture -> compact summary (no full packet dump)
    summary = svc.stop_capture(cap_id)
    assert summary["status"] == "stopped"
    assert summary["total_packets"] == 300
    assert summary["error_count"] == 3
    assert "packets" not in summary
    assert len(summary["error_preview"]) == 3

    # 5. Query only_errors with context_lines=3 -> hits 150..152 + context 147..149 & 153..155 = 9
    q_err = svc.query_packets(cap_id, only_errors=True, context_lines=3)
    assert q_err["total_matched_hits"] == 3
    assert q_err["total_with_context"] == 9
    assert [p["seq"] for p in q_err["packets"]] == list(range(147, 156))
    matched_seqs = [p["seq"] for p in q_err["packets"] if p["matched"]]
    assert matched_seqs == [150, 151, 152]

    # 6. Query with search="stall" (case-insensitive substring match)
    q_search = svc.query_packets(cap_id, search="stall", context_lines=1)
    assert q_search["total_matched_hits"] == 1
    assert [p["seq"] for p in q_search["packets"]] == [149, 150, 151]

    # 7. Analyze returned raw sense hex offline
    decoded = svc.analyze_scsi_cdb("70 00 05 00 00 00 00 0a 00 00 00 00 20 00")
    assert decoded["kind"] == "SENSE"
    assert decoded["is_error"] is True
    assert "INVALID COMMAND OPERATION CODE" in decoded["summary"]


def test_mcp_pagination_hard_cap_security_and_capture_traffic(tmp_path: Path) -> None:
    # Build 600 packets to verify hard cap 500
    packets = [
        UnifiedPacket(
            seq=i,
            ts_us=i * 10,
            rel_us=float(i * 10),
            delta_us=10.0,
            layer="SCSI",
            dev="2:0:0:0",
            phase=Phase.CDB,
            raw_hex="00 00 00 00 00 00",
            full_len=6,
            desc="TEST UNIT READY",
        )
        for i in range(1, 601)
    ]
    svc = UscapMcpService(
        storage_dir=tmp_path,
        device_scanner=lambda: [_mock_device()],
        session_factory=lambda cfg: _FakeMcpSession(cfg, packets),  # type: ignore[arg-type]
    )

    # Timed convenience capture_traffic
    res = svc.capture_traffic(dev="1.12", duration=0.01)
    cap_id = res["capture_id"]
    assert res["total_packets"] == 600

    # Duration bounds guard
    with pytest.raises(ValueError, match="duration"):
        svc.capture_traffic(dev="1.12", duration=120.0)

    # Pagination: offset=10, max_packets=10
    page = svc.query_packets(cap_id, max_packets=10, offset=10, context_lines=0)
    assert page["returned"] == 10
    assert page["has_more"] is True
    assert page["packets"][0]["seq"] == 11

    # Hard cap: max_packets=9999 clamped to 500
    capped = svc.query_packets(cap_id, max_packets=9999, offset=0, context_lines=0)
    assert capped["returned"] == 500
    assert capped["has_more"] is True

    # Path traversal defense on capture_id
    with pytest.raises(ValueError, match="Invalid capture_id"):
        svc.query_packets("../etc/passwd")

    # analyze_scsi_cdb supports hint="errno"
    err_res = svc.analyze_scsi_cdb("-32", hint="errno")
    assert err_res["kind"] == "USTS"
    assert err_res["details"]["bushound_equiv"] == "USBD_STATUS_STALL_PID"


async def test_build_mcp_server_registers_all_6_tools(tmp_path: Path) -> None:
    svc = UscapMcpService(storage_dir=tmp_path, device_scanner=lambda: [])
    server = build_mcp_server(svc)
    tools = await server.list_tools()
    tool_names = {t.name for t in tools}
    assert tool_names == {
        "list_storage_devices",
        "start_capture",
        "stop_capture",
        "capture_traffic",
        "query_packets",
        "analyze_scsi_cdb",
    }


def test_mcp_streaming_query_handles_overlapping_error_contexts(tmp_path: Path) -> None:
    packets = [
        UnifiedPacket(
            seq=i,
            ts_us=i * 100,
            rel_us=float(i * 100),
            delta_us=100.0,
            layer="USB",
            dev="1.12",
            ep="EP1 IN",
            phase=Phase.USTS if i in (10, 12) else Phase.IN,
            raw_hex="aa bb",
            full_len=2,
            desc="-32 EPIPE (STALL)" if i in (10, 12) else f"IN #{i}",
            is_error=i in (10, 12),
        )
        for i in range(1, 25)
    ]
    svc = UscapMcpService(
        storage_dir=tmp_path,
        device_scanner=lambda: [_mock_device()],
        session_factory=lambda cfg: _FakeMcpSession(cfg, packets),  # type: ignore[arg-type]
    )
    res = svc.capture_traffic(dev="1.12", duration=0.01)
    q = svc.query_packets(res["capture_id"], only_errors=True, context_lines=2)
    # Errors at seq 10 and 12 with +/-2 context -> seq 8..14 (7 packets total, 2 matched)
    assert q["total_matched_hits"] == 2
    assert q["total_with_context"] == 7
    assert [p["seq"] for p in q["packets"]] == [8, 9, 10, 11, 12, 13, 14]
    assert [p["seq"] for p in q["packets"] if p["matched"]] == [10, 12]

