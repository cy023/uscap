"""Headless Textual Pilot & burst stress tests for uscap.tui."""

from __future__ import annotations

import asyncio
import json
import stat
from collections.abc import Callable
from pathlib import Path

from textual.widgets import Button, DataTable, Static

from uscap.capture import CaptureConfig, CaptureStats
from uscap.models import Phase, StorageDevice, UnifiedPacket
from uscap.tui import UscapApp


class _MockSession:
    """In-memory CaptureSession double for deterministic headless TUI testing."""

    def __init__(self, config: CaptureConfig, *, pnp_remove_after: bool = False) -> None:
        self.config = config
        self._pnp_remove_after = pnp_remove_after
        self._subs: list[Callable[[UnifiedPacket], None]] = []
        self._running = False
        self._stopped_by_pnp = False
        self.started_count = 0
        self.stopped_count = 0

    def subscribe(self, cb: Callable[[UnifiedPacket], None]) -> None:
        self._subs.append(cb)

    def start(self) -> None:
        self._running = True
        self.started_count += 1

    def emit(self, pkt: UnifiedPacket) -> None:
        for cb in list(self._subs):
            cb(pkt)

    def trigger_pnp_remove(self) -> None:
        self._stopped_by_pnp = True
        self._running = False

    def is_running(self) -> bool:
        return self._running

    def stats(self) -> CaptureStats:
        return CaptureStats(
            dropped_packets=0,
            stopped_by_pnp_remove=self._stopped_by_pnp,
        )

    def stop(self) -> CaptureStats:
        self._running = False
        self.stopped_count += 1
        return CaptureStats(
            dropped_packets=0,
            stopped_by_pnp_remove=self._stopped_by_pnp,
        )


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
        serial="TUI001",
        protocol="BOT",
        driver="usb-storage",
        scsi_host=2,
        scsi_luns=["2:0:0:0"],
        sd_nodes=["/dev/sda"],
        sg_nodes=["/dev/sg0"],
    )


async def test_tui_requires_device_before_start_and_inspects_export_clear(tmp_path: Path) -> None:
    created: list[_MockSession] = []

    def factory(cfg: CaptureConfig) -> _MockSession:
        sess = _MockSession(cfg)
        created.append(sess)
        return sess

    # 1. Start without initial_dev -> Start button MUST be disabled (no All-Bus)
    app_no_dev = UscapApp(
        session_factory=factory,  # type: ignore[arg-type]
        device_scanner=lambda: [_mock_device()],
        export_dir=tmp_path,
    )
    async with app_no_dev.run_test(size=(120, 32)) as pilot:
        await pilot.pause()
        start_btn = app_no_dev.query_one("#btn-start", Button)
        assert start_btn.disabled is True

    # 2. Pre-selected device -> Start enabled, capture + filter + inspect + 0600 export
    app = UscapApp(
        session_factory=factory,  # type: ignore[arg-type]
        device_scanner=lambda: [_mock_device()],
        initial_dev="1.12",
        export_dir=tmp_path,
    )
    async with app.run_test(size=(120, 32)) as pilot:
        await pilot.pause()
        start_btn = app.query_one("#btn-start", Button)
        assert start_btn.disabled is False

        await pilot.press("s")
        await pilot.pause()
        assert len(created) == 1
        sess = created[0]

        sess.emit(
            UnifiedPacket(
                seq=1,
                ts_us=1000,
                rel_us=0.0,
                delta_us=0.0,
                layer="SCSI",
                dev="2:0:0:0",
                tag=1,
                phase=Phase.CDB,
                raw_hex="28 00 00 00 01 00 00 00 08 00",
                full_len=10,
                desc="READ(10) (LBA=256, blocks=8)",
                details={"lba": "256", "blocks": "8"},
            )
        )
        sess.emit(
            UnifiedPacket(
                seq=2,
                ts_us=1250,
                rel_us=250.0,
                delta_us=250.0,
                layer="USB",
                dev="1.12",
                ep="EP1 IN",
                tag=1,
                phase=Phase.USTS,
                raw_hex="",
                full_len=4096,
                desc="-32 EPIPE (STALL)",
                details={"urb_latency_us": "80", "bushound_equiv": "USBD_STATUS_STALL_PID"},
                is_error=True,
            )
        )

        # Wait one 75ms batch flush tick
        await asyncio.sleep(0.12)
        await pilot.pause()

        table = app.query_one("#packet-table", DataTable)
        assert table.row_count == 2

        # Inspector reflects currently highlighted row (seq 2 error row)
        detail_text = str(app.query_one("#detail-inspector", Static).render())
        assert "USBD_STATUS_STALL_PID" in detail_text
        assert "80" in detail_text

        # Toggle errors-only ('e') -> only seq 2 shown
        await pilot.press("e")
        await pilot.pause()
        assert table.row_count == 1

        # Restore all phases ('a') -> both rows shown
        await pilot.press("a")
        await pilot.pause()
        assert table.row_count == 2

        # Export JSONL ('x') -> 0600 valid JSONL
        await pilot.press("x")
        await pilot.pause()
        jsonl_path = app.last_export_path
        assert jsonl_path is not None and jsonl_path.suffix == ".jsonl"
        assert stat.S_IMODE(jsonl_path.stat().st_mode) == 0o600
        lines = jsonl_path.read_text(encoding="utf-8").splitlines()
        assert len(lines) == 2
        assert json.loads(lines[1])["phase"] == "USTS"

        # Export TXT ('t') -> 0600 aligned Bus Hound table
        await pilot.press("t")
        await pilot.pause()
        txt_path = app.last_export_path
        assert txt_path is not None and txt_path.suffix == ".txt"
        assert stat.S_IMODE(txt_path.stat().st_mode) == 0o600
        txt_content = txt_path.read_text(encoding="utf-8")
        assert "Delta(us)" in txt_content
        assert "EPIPE (STALL)" in txt_content

        # Simulate target PNP remove -> status bar reports graceful stop
        sess.trigger_pnp_remove()
        await asyncio.sleep(0.12)
        await pilot.pause()
        status_text = str(app.query_one("#status-bar", Static).render())
        assert "PNP remove" in status_text

        # Clear ('c') empties table
        await pilot.press("c")
        await pilot.pause()
        assert table.row_count == 0


async def test_tui_handles_2000_packet_burst_via_batched_flush(tmp_path: Path) -> None:
    sessions: list[_MockSession] = []

    def factory(cfg: CaptureConfig) -> _MockSession:
        sess = _MockSession(cfg)
        sessions.append(sess)
        return sess

    app = UscapApp(
        session_factory=factory,  # type: ignore[arg-type]
        device_scanner=lambda: [_mock_device()],
        initial_dev="1.12",
        export_dir=tmp_path,
    )
    app.MAX_TABLE_ROWS = 500  # Exercise row pruning deterministically

    async with app.run_test(size=(120, 32)) as pilot:
        await pilot.pause()
        await pilot.press("s")
        await pilot.pause()

        sess = sessions[0]
        for i in range(1, 2001):
            sess.emit(
                UnifiedPacket(
                    seq=i,
                    ts_us=10_000 + i * 10,
                    rel_us=float(i * 10),
                    delta_us=10.0,
                    layer="USB",
                    dev="1.12",
                    ep="EP1 IN",
                    phase=Phase.IN,
                    raw_hex="aa bb cc dd",
                    full_len=512,
                    desc="IN (512B)",
                    is_error=(i % 500 == 0),
                )
            )

        await asyncio.sleep(0.15)
        await pilot.pause()

        table = app.query_one("#packet-table", DataTable)
        assert table.row_count == 500
        status_text = str(app.query_one("#status-bar", Static).render())
        assert "Pkts=2000" in status_text
        assert "Err=4" in status_text

        # Responsive key press after burst
        await pilot.press("e")
        await pilot.pause()
        assert table.row_count == 4
