"""Headless Textual Pilot & burst stress tests for uscap.tui."""

from __future__ import annotations

import asyncio
import json
import stat
from collections.abc import Callable
from pathlib import Path

from textual.widgets import Button, DataTable, Input, Static

from uscap.capture import CaptureConfig, CaptureStats
from uscap.formatter import JsonlFormatter
from uscap.models import Phase, StorageDevice, UnifiedPacket
from uscap.tui import UscapApp, format_duration_us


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


def test_format_duration_us_smart_and_raw_modes() -> None:
    assert format_duration_us(0.0, smart=True) == "0.0us"
    assert format_duration_us(580.9, smart=True) == "580.9us"
    assert format_duration_us(12_450.0, smart=True) == "12.45ms"
    assert format_duration_us(2_345_678.0, smart=True) == "2.346s"
    assert format_duration_us(12_450.0, smart=False) == "12450.000"


async def test_tui_v1_1_search_layer_error_jump_inspector_copy_and_replay(tmp_path: Path) -> None:
    # Prepare an offline .jsonl trace with mixed USB/SCSI rows and two error rows
    replay_file = tmp_path / "trace.jsonl"
    fmt = JsonlFormatter()
    sample_pkts = [
        UnifiedPacket(
            seq=1,
            ts_us=1_000_000,
            rel_us=0.0,
            delta_us=0.0,
            layer="SCSI",
            dev="2:0:0:0",
            tag=42,
            phase=Phase.CDB,
            raw_hex="28 00 00 00 01 00 00 00 08 00",
            full_len=10,
            desc="READ(10) (LBA=256, blocks=8)",
        ),
        UnifiedPacket(
            seq=2,
            ts_us=1_000_250,
            rel_us=250.0,
            delta_us=250.0,
            layer="USB",
            dev="2.4",
            ep="EP1 IN",
            tag=42,
            phase=Phase.USTS,
            raw_hex="de ad be ef",
            full_len=4,
            desc="-32 EPIPE (STALL)",
            details={"urb_latency_us": "80", "bushound_equiv": "USBD_STATUS_STALL_PID"},
            is_error=True,
        ),
        UnifiedPacket(
            seq=3,
            ts_us=1_005_000,
            rel_us=5_000.0,
            delta_us=4_750.0,
            layer="USB",
            dev="2.4",
            ep="EP2 OUT",
            tag=43,
            phase=Phase.OUT,
            raw_hex="55 53 42 43",
            full_len=31,
            desc="CBW REQUEST SENSE",
        ),
        UnifiedPacket(
            seq=4,
            ts_us=2_500_000,
            rel_us=1_500_000.0,
            delta_us=1_495_000.0,
            layer="SCSI",
            dev="2:0:0:0",
            tag=43,
            phase=Phase.SENSE,
            raw_hex="70 00 02 00 00 00 00 0a 00 00 00 00 3a 00",
            full_len=18,
            desc="NOT READY / MEDIUM NOT PRESENT",
            details={"late_arrival_us": "1200"},
            is_error=True,
        ),
    ]
    replay_file.write_text(
        "\n".join(fmt.format_packet(p) for p in sample_pkts) + "\n",
        encoding="utf-8",
    )

    copied: list[str] = []
    app = UscapApp(
        device_scanner=lambda: [],
        replay_path=replay_file,
        export_dir=tmp_path,
    )
    app.copy_to_clipboard = lambda text: copied.append(text)  # type: ignore[method-assign]

    async with app.run_test(size=(110, 30)) as pilot:
        await pilot.pause()

        # Replay mode: [REPLAY] in status bar, Start disabled, all 4 rows loaded, 9 columns (w/ Tag)
        status_text = str(app.query_one("#status-bar", Static).render())
        assert "[REPLAY]" in status_text
        assert app.query_one("#btn-start", Button).disabled is True

        table = app.query_one("#packet-table", DataTable)
        assert table.row_count == 4
        # Columns: Seq, Device, Phase, EP, Tag, Data, Description, Time, Delta
        assert len(table.columns) == 9

        # Smart time unit toggle ('u'): switches between smart (1.500s) and raw us (1500000.000)
        assert "1.500s" in str(table.get_row_at(3)[7])
        await pilot.press("u")
        await pilot.pause()
        assert "1500000.000" in str(table.get_row_at(3)[7])
        await pilot.press("u")
        await pilot.pause()

        # Jump next/prev error ('n' / 'N') while keeping all 4 rows visible!
        table.move_cursor(row=0)
        await pilot.pause()
        await pilot.press("n")
        await pilot.pause()
        assert table.cursor_row == 1  # seq 2 (USTS)

        # Copy hex ('y') copies selected row's raw_hex via clipboard
        await pilot.press("y")
        await pilot.pause()
        assert copied == ["de ad be ef"]

        await pilot.press("n")
        await pilot.pause()
        assert table.cursor_row == 3  # seq 4 (SENSE)
        await pilot.press("N")
        await pilot.pause()
        assert table.cursor_row == 1  # back to seq 2

        # Layer toggle ('l'): ALL -> USB (2 rows) -> SCSI (2 rows) -> ALL (4 rows)
        await pilot.press("l")
        await pilot.pause()
        assert table.row_count == 2
        await pilot.press("l")
        await pilot.pause()
        assert table.row_count == 2
        await pilot.press("l")
        await pilot.pause()
        assert table.row_count == 4

        # Live search ('/'): filter by "stall" -> 1 row, Esc clears & hides search bar
        search_bar = app.query_one("#search-input", Input)
        assert search_bar.display is False
        await pilot.press("/")
        await pilot.pause()
        assert search_bar.display is True
        search_bar.value = "stall"
        await pilot.pause()
        assert table.row_count == 1
        await pilot.press("escape")
        await pilot.pause()
        assert search_bar.display is False
        assert table.row_count == 4

        # Toggle bottom Inspector collapse/expand ('i')
        inspector = app.query_one("#inspector")
        assert inspector.display is True
        await pilot.press("i")
        await pilot.pause()
        assert inspector.display is False
        await pilot.press("i")
        await pilot.pause()
        assert inspector.display is True


async def test_tui_scroll_up_auto_pauses_follow_and_freezes_viewport_under_burst(
    tmp_path: Path,
) -> None:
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
    app.MAX_TABLE_ROWS = 200

    async with app.run_test(size=(120, 32)) as pilot:
        await pilot.pause()
        await pilot.press("s")
        await pilot.pause()
        sess = sessions[0]

        def _emit_range(start: int, end: int) -> None:
            for i in range(start, end):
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
                    )
                )

        # Fill table to cap (200 rows) with Follow=ON
        _emit_range(1, 201)
        await asyncio.sleep(0.12)
        await pilot.pause()
        table = app.query_one("#packet-table", DataTable)
        assert table.row_count == 200
        assert table.cursor_row == 199
        assert app._autoscroll is True

        # User scrolls up with keyboard -> Follow auto-pauses immediately
        await pilot.press("pageup")
        await pilot.pause()
        assert app._autoscroll is False
        saved_cursor = table.cursor_row
        assert saved_cursor < 199

        # Heavy burst arrives while user is reading -> cursor & viewport must NOT snap to bottom
        _emit_range(201, 1001)
        await asyncio.sleep(0.15)
        await pilot.pause()
        assert app._autoscroll is False
        assert table.cursor_row == saved_cursor
        status_text = str(app.query_one("#status-bar", Static).render())
        assert "Pkts=1000" in status_text
        assert "+800 new" in status_text

        # Press 'f' to resume Follow -> flushes latest 200 rows and jumps to bottom
        await pilot.press("f")
        await pilot.pause()
        assert app._autoscroll is True
        assert table.row_count == 200
        assert table.cursor_row == 199
        assert str(table.get_row_at(199)[0]) == "1000"


async def test_tui_mouse_wheel_up_pauses_follow_and_slow_pnp_stop_stays_responsive(
    tmp_path: Path,
) -> None:
    import time as _time

    class _SlowStopSession(_MockSession):
        def stop(self) -> CaptureStats:
            _time.sleep(0.12)
            # Emit a trailing orphan pending submit right before returning
            self.emit(
                UnifiedPacket(
                    seq=999,
                    ts_us=99_000,
                    rel_us=99_000.0,
                    delta_us=10.0,
                    layer="USB",
                    dev="1.12",
                    ep="EP1 IN",
                    phase=Phase.USTS,
                    raw_hex="",
                    full_len=512,
                    desc="[PENDING] URB incomplete on stop",
                    is_error=True,
                )
            )
            return super().stop()

    sessions: list[_SlowStopSession] = []

    def factory(cfg: CaptureConfig) -> _SlowStopSession:
        sess = _SlowStopSession(cfg)
        sessions.append(sess)
        return sess

    app = UscapApp(
        session_factory=factory,  # type: ignore[arg-type]
        device_scanner=lambda: [_mock_device()],
        initial_dev="1.12",
        export_dir=tmp_path,
    )
    app.MAX_TABLE_ROWS = 500

    async with app.run_test(size=(120, 32)) as pilot:
        await pilot.pause()
        await pilot.press("s")
        await pilot.pause()
        sess = sessions[0]

        # Sustained 10,000-packet flood must not freeze TUI
        t0 = _time.perf_counter()
        for i in range(1, 10_001):
            sess.emit(
                UnifiedPacket(
                    seq=i,
                    ts_us=i * 10,
                    rel_us=float(i * 10),
                    delta_us=10.0,
                    layer="USB",
                    dev="1.12",
                    ep="EP1 IN",
                    phase=Phase.IN,
                    raw_hex="01 02 03 04",
                    full_len=512,
                    desc="IN (512B)",
                )
            )
        await asyncio.sleep(0.32)
        await pilot.pause()
        elapsed = _time.perf_counter() - t0
        assert elapsed < 3.0

        table = app.query_one("#packet-table", DataTable)
        assert table.row_count == 500
        assert str(table.get_row_at(499)[0]) == "10000"

        # Mouse wheel scroll up on packet table pauses Follow immediately
        await pilot.hover("#packet-table")
        from textual import events

        table.post_message(
            events.MouseScrollUp(
                table,
                x=10,
                y=5,
                delta_x=0,
                delta_y=-1,
                button=0,
                shift=False,
                meta=False,
                ctrl=False,
            )
        )
        await pilot.pause()
        assert app._autoscroll is False

        # Trigger PNP remove with slow stop() -> UI finishes cleanly and flushes trailing packet
        sess.trigger_pnp_remove()
        await asyncio.sleep(0.35)
        await pilot.pause()
        status_text = str(app.query_one("#status-bar", Static).render())
        assert "PNP remove" in status_text
        assert app._stopping is False
        assert 999 in app._packets_by_seq


async def test_tui_dropdown_overlay_has_border_and_buttons_show_clear_states(
    tmp_path: Path,
) -> None:
    from textual.widgets import Select

    app = UscapApp(
        device_scanner=lambda: [_mock_device()],
        export_dir=tmp_path,
    )
    async with app.run_test(size=(110, 24)) as pilot:
        await pilot.pause()
        table = app.query_one("#packet-table", DataTable)

        # Expanded SelectOverlay must preserve a visible rounded border (no borderless overlap)
        sel = app.query_one("#dev-select", Select)
        sel.action_show_overlay()
        await pilot.pause()
        overlay = sel.query_one("SelectOverlay")
        assert overlay.styles.border.top[0] == "round"
        assert overlay.styles.border.left[0] == "round"
        sel.expanded = False
        await pilot.pause()

        # Clicking a phase button toggles phase-on -> phase-off and returns focus to table
        ctl_btn = app.query_one("#phase-ctl", Button)
        assert ctl_btn.has_class("phase-on")
        await pilot.click("#phase-ctl")
        await pilot.pause()
        assert ctl_btn.has_class("phase-off")
        assert app.focused is table

        # Cycling Layer to USB dims SCSI phases (phase-layer-muted) while keeping USB phases on
        in_btn = app.query_one("#phase-in", Button)
        cdb_btn = app.query_one("#phase-cdb", Button)
        layer_btn = app.query_one("#btn-layer", Button)
        await pilot.click("#btn-layer")
        await pilot.pause()
        assert str(layer_btn.label) == "USB"
        assert layer_btn.has_class("layer-usb")
        assert in_btn.has_class("phase-on")
        assert cdb_btn.has_class("phase-layer-muted")
        assert app.focused is table

        # Clicking ERR toggles ERR (err-off) <-> ●ERR (err-on)
        err_btn = app.query_one("#btn-errors-only", Button)
        assert str(err_btn.label) == "ERR" and err_btn.has_class("err-off")
        await pilot.click("#btn-errors-only")
        await pilot.pause()
        assert str(err_btn.label) == "●ERR" and err_btn.has_class("err-on")
        assert app.focused is table

        # Clicking Follow toggles ●Follow (follow-on) <-> ○Follow (follow-off)
        follow_btn = app.query_one("#btn-follow", Button)
        assert str(follow_btn.label) == "●Follow" and follow_btn.has_class("follow-on")
        await pilot.click("#btn-follow")
        await pilot.pause()
        assert str(follow_btn.label) == "○Follow" and follow_btn.has_class("follow-off")
        assert app.focused is table


async def test_tui_full_payload_inspector_preview_toggle_and_byte_budget(
    tmp_path: Path,
) -> None:
    sessions: list[_MockSession] = []

    def factory(cfg: CaptureConfig) -> _MockSession:
        sess = _MockSession(cfg)
        sessions.append(sess)
        return sess

    copied: list[str] = []
    app = UscapApp(
        session_factory=factory,  # type: ignore[arg-type]
        device_scanner=lambda: [_mock_device()],
        initial_dev="1.12",
        export_dir=tmp_path,
    )
    assert app._snaplen is None  # Default is full payload
    app.INSPECTOR_PREVIEW_BYTES = 256
    app.MAX_BUFFER_BYTES = 12_000
    app.copy_to_clipboard = lambda text: copied.append(text)  # type: ignore[method-assign]

    async with app.run_test(size=(120, 30)) as pilot:
        await pilot.pause()
        await pilot.press("s")
        await pilot.pause()
        sess = sessions[0]
        assert sess.config.snaplen is None

        # Emit 6 packets of 1024 bytes each (~3071 chars raw_hex -> ~3.3KB each; budget keeps <= 3)
        big_hex = bytes(i & 0xFF for i in range(1024)).hex(" ")
        for i in range(1, 7):
            sess.emit(
                UnifiedPacket(
                    seq=i,
                    ts_us=1_000 + i * 100,
                    rel_us=float(i * 100),
                    delta_us=100.0,
                    layer="USB",
                    dev="1.12",
                    ep="EP1 IN",
                    phase=Phase.IN,
                    raw_hex=big_hex,
                    full_len=1024,
                    desc="IN (1024B)",
                )
            )

        await asyncio.sleep(0.12)
        await pilot.pause()

        # Byte-budget ring buffer evicted oldest packets cleanly
        assert len(app._packets) <= 3
        assert 6 in app._packets_by_seq
        assert 1 not in app._packets_by_seq

        # Inspector defaults to 256B preview (offset 00f0 present, 03f0 omitted)
        hex_text = str(app.query_one("#hex-inspector", Static).render())
        assert "preview 256B/1024B" in hex_text
        assert "00f0:" in hex_text
        assert "03f0:" not in hex_text

        # Press 'v' -> expands full 1024B hex dump (offset 03f0 now visible)
        await pilot.press("v")
        await pilot.pause()
        full_hex_text = str(app.query_one("#hex-inspector", Static).render())
        assert "full — v: preview" in full_hex_text
        assert "03f0:" in full_hex_text

        # Press 'y' -> copies full 1024B raw_hex to clipboard
        await pilot.press("y")
        await pilot.pause()
        assert copied == [big_hex]


async def test_tui_debounces_inspector_during_rapid_scroll_and_dedups_status_bar(
    tmp_path: Path,
) -> None:
    app = UscapApp(device_scanner=lambda: [], export_dir=tmp_path)
    inspector_renders = 0
    orig_update = app._update_inspector

    def _counted_update(pkt: UnifiedPacket | None) -> None:
        nonlocal inspector_renders
        inspector_renders += 1
        orig_update(pkt)

    app._update_inspector = _counted_update  # type: ignore[method-assign]

    async with app.run_test(size=(120, 30)) as pilot:
        await pilot.pause()
        for i in range(1, 51):
            app.enqueue_packet(
                UnifiedPacket(
                    seq=i,
                    ts_us=i * 100,
                    rel_us=float(i * 100),
                    delta_us=100.0,
                    layer="USB",
                    dev="1.12",
                    ep="EP1 IN",
                    phase=Phase.IN,
                    raw_hex="aa bb cc dd",
                    full_len=4,
                    desc=f"IN #{i}",
                )
            )
        app._flush_pending_packets()
        await pilot.pause()

        # Verify status bar deduplication skips redundant bar.update() when unchanged
        bar = app.query_one("#status-bar", Static)
        bar_updates = 0
        orig_bar_update = bar.update

        def _counted_bar(content: object) -> None:
            nonlocal bar_updates
            bar_updates += 1
            orig_bar_update(content)  # type: ignore[arg-type]

        bar.update = _counted_bar  # type: ignore[method-assign]
        app._update_status_bar()
        app._update_status_bar()
        assert bar_updates == 0

        # Rapid cursor moves at ~25ms intervals coalesce into <= 1 render during scroll
        # and settle on the exact final row after debounce window
        inspector_renders = 0
        table = app.query_one("#packet-table", DataTable)
        for _ in range(10):
            table.action_cursor_up()
            await asyncio.sleep(0.02)
        renders_during_scroll = inspector_renders
        assert renders_during_scroll <= 1

        await asyncio.sleep(0.14)
        await pilot.pause()
        assert app._selected_packet is not None
        assert app._selected_packet.seq == 40
        assert inspector_renders <= 2


async def test_tui_async_export_and_zero_duplicate_session_buffer(tmp_path: Path) -> None:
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
    app.ASYNC_EXPORT_THRESHOLD = 5

    async with app.run_test(size=(120, 30)) as pilot:
        await pilot.pause()
        await pilot.press("s")
        await pilot.pause()
        # CaptureSession uses max_buffer=0 so TUI Clear immediately frees memory
        assert sessions[0].config.max_buffer == 0

        for i in range(1, 11):
            sessions[0].emit(
                UnifiedPacket(
                    seq=i,
                    ts_us=i * 100,
                    rel_us=float(i * 100),
                    delta_us=100.0,
                    layer="USB",
                    dev="1.12",
                    ep="EP1 IN",
                    phase=Phase.IN,
                    raw_hex="aa bb cc dd",
                    full_len=4,
                    desc=f"IN #{i}",
                )
            )
        await asyncio.sleep(0.12)
        await pilot.pause()

        # Exceeds ASYNC_EXPORT_THRESHOLD (5) -> writes on background thread cleanly
        await pilot.press("x")
        await asyncio.sleep(0.15)
        await pilot.pause()
        assert app.last_export_path is not None
        assert app.last_export_path.is_file()
        assert len(app.last_export_path.read_text(encoding="utf-8").splitlines()) == 10


async def test_tui_live_capture_never_calls_blocking_stats_and_expands_on_stop(
    tmp_path: Path,
) -> None:
    class _NoMainThreadStatsSession(_MockSession):
        def __init__(self, config: CaptureConfig) -> None:
            super().__init__(config)
            self.dropped_packets = 7
            self.stats_calls = 0

        def stats(self) -> CaptureStats:
            self.stats_calls += 1
            return super().stats()

    sessions: list[_NoMainThreadStatsSession] = []

    def factory(cfg: CaptureConfig) -> _NoMainThreadStatsSession:
        sess = _NoMainThreadStatsSession(cfg)
        sessions.append(sess)
        return sess

    app = UscapApp(
        session_factory=factory,  # type: ignore[arg-type]
        device_scanner=lambda: [_mock_device()],
        initial_dev="1.12",
        export_dir=tmp_path,
    )
    app.LIVE_STREAM_ROWS = 50
    app.MAX_TABLE_ROWS = 200

    async with app.run_test(size=(120, 30)) as pilot:
        await pilot.pause()
        await pilot.press("s")
        await pilot.pause()
        sess = sessions[0]

        for i in range(1, 151):
            sess.emit(
                UnifiedPacket(
                    seq=i,
                    ts_us=i * 100,
                    rel_us=float(i * 100),
                    delta_us=100.0,
                    layer="USB",
                    dev="1.12",
                    ep="EP1 IN",
                    phase=Phase.IN,
                    raw_hex="aa bb cc dd",
                    full_len=4,
                    desc=f"IN #{i}",
                )
            )

        await asyncio.sleep(0.20)
        await pilot.pause()

        # Live UI tick must read lock-free dropped_packets, NEVER call blocking stats()/ioctl
        assert sess.stats_calls == 0
        assert app._dropped_packets == 7
        table = app.query_one("#packet-table", DataTable)
        # During live streaming, table is capped at LIVE_STREAM_ROWS (50) for low CPU
        assert table.row_count == 50

        # Stopping expands table cleanly to all 150 (up to MAX_TABLE_ROWS=200)
        await pilot.press("s")
        await asyncio.sleep(0.15)
        await pilot.pause()
        assert table.row_count == 150






