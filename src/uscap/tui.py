"""Textual interactive Bus Hound-style terminal monitor for uscap."""

from __future__ import annotations

import threading
import time
from collections import deque
from collections.abc import Callable
from datetime import datetime
from pathlib import Path
from typing import Literal

from rich.text import Text
from textual import events
from textual.app import App, ComposeResult
from textual.binding import Binding
from textual.containers import Horizontal, VerticalScroll
from textual.css.query import NoMatches
from textual.widgets import Button, DataTable, Footer, Header, Input, Select, Static

from uscap.capture import (
    CaptureConfig,
    CaptureError,
    CaptureSession,
    CaptureStats,
    open_secure_file,
)
from uscap.device import scan_storage_devices
from uscap.formatter import (
    JsonlFormatter,
    TableFormatter,
    format_hex_ascii_dump,
    format_hex_grouped,
)
from uscap.models import Phase, StorageDevice, UnifiedPacket

LayerFilter = Literal["ALL", "USB", "SCSI"]

FILTER_PHASES: tuple[Phase, ...] = (
    Phase.CTL,
    Phase.IN,
    Phase.OUT,
    Phase.USTS,
    Phase.RESET,
    Phase.CDB,
    Phase.SCSI,
    Phase.SENSE,
    Phase.SSTS,
    Phase.OK,
    Phase.SPSTS,
    Phase.PNP,
)

# Number keys 1..9, 0 map to the first 10 phases above
KEY_TO_PHASE: dict[str, Phase] = {
    "1": Phase.CTL,
    "2": Phase.IN,
    "3": Phase.OUT,
    "4": Phase.USTS,
    "5": Phase.RESET,
    "6": Phase.CDB,
    "7": Phase.SCSI,
    "8": Phase.SENSE,
    "9": Phase.SSTS,
    "0": Phase.OK,
}

_LAYER_CYCLE: tuple[LayerFilter, ...] = ("ALL", "USB", "SCSI")

_PHASE_LAYER: dict[Phase, Literal["USB", "SCSI", "SYS"]] = {
    Phase.CTL: "USB",
    Phase.IN: "USB",
    Phase.OUT: "USB",
    Phase.ISOC: "USB",
    Phase.USTS: "USB",
    Phase.RESET: "USB",
    Phase.CDB: "SCSI",
    Phase.SCSI: "SCSI",
    Phase.SENSE: "SCSI",
    Phase.SSTS: "SCSI",
    Phase.OK: "SCSI",
    Phase.SPSTS: "USB",
    Phase.ERRNO: "SYS",
    Phase.PNP: "SYS",
}


def format_duration_us(value_us: float, *, smart: bool = True) -> str:
    """Format microsecond timestamp/delta as human-scaled us/ms/s or raw microseconds."""
    if not smart:
        return f"{value_us:.3f}"
    abs_val = abs(value_us)
    if abs_val < 1_000.0:
        return f"{value_us:.1f}us"
    if abs_val < 1_000_000.0:
        return f"{value_us / 1_000.0:.2f}ms"
    return f"{value_us / 1_000_000.0:.3f}s"


class _PacketTable(DataTable):
    """DataTable subclass that pauses Follow immediately on upward mouse-wheel scroll."""

    def _on_mouse_scroll_up(self, event: events.MouseScrollUp) -> None:
        if not (event.ctrl or event.shift) and isinstance(self.app, UscapApp):
            self.app._pause_autoscroll()
        super()._on_mouse_scroll_up(event)


class UscapApp(App[None]):
    """Non-blocking compact Textual TUI for live dual-layer USB + SCSI inspection & replay."""

    TITLE = "uscap — USB + SCSI Dual-Layer Capture"
    BATCH_INTERVAL_SEC: float = 0.075
    OVERFLOW_REBUILD_INTERVAL_SEC: float = 0.25
    INSPECTOR_DEBOUNCE_SEC: float = 0.08
    INSPECTOR_IDLE_GAP_SEC: float = 0.20
    SEARCH_DEBOUNCE_SEC: float = 0.12
    ASYNC_EXPORT_THRESHOLD: int = 2_000
    MAX_TABLE_ROWS: int = 5_000
    LIVE_STREAM_ROWS: int = 500
    MAX_BUFFER_PACKETS: int = 50_000
    MAX_BUFFER_BYTES: int = 128 * 1024 * 1024
    INSPECTOR_PREVIEW_BYTES: int = 4_096
    SEARCH_HEX_PREFIX_BYTES: int = 256
    _SMALL_PRUNE_THRESHOLD: int = 10

    CSS = """
    #control-bar {
        height: 1;
        padding: 0 1;
        background: $surface;
        align-vertical: middle;
    }
    #dev-select {
        width: 1fr;
        min-width: 24;
    }
    #dev-select > SelectCurrent {
        background: $panel;
        color: $text;
        padding: 0 1;
    }
    #dev-select:focus > SelectCurrent {
        background: $boost;
        color: $text;
    }
    #dev-select > SelectOverlay {
        border: round $accent !important;
        background: $panel;
        padding: 0 1;
        max-height: 12;
        width: 1fr;
    }
    #control-bar Button {
        width: auto;
        min-width: 0;
        margin-left: 1;
        padding: 0;
    }
    #btn-follow.follow-on {
        background: $success-darken-1;
        color: $text;
        text-style: bold;
    }
    #btn-follow.follow-off {
        background: $surface-darken-2;
        color: $text-muted;
        text-style: dim;
    }
    #phase-bar {
        height: 1;
        padding: 0 1;
        background: $surface-darken-1;
        align-vertical: middle;
    }
    .phase-btn {
        width: auto;
        min-width: 0;
        margin-right: 1;
        padding: 0;
    }
    .phase-on {
        background: $primary;
        color: $text;
        text-style: bold;
    }
    .phase-off {
        background: $surface-darken-2;
        color: $text-muted;
        text-style: strike dim;
        opacity: 0.55;
    }
    .phase-layer-muted {
        background: $surface-darken-2;
        color: $text-disabled;
        text-style: dim;
        opacity: 0.40;
    }
    #btn-errors-only.err-on {
        background: $error;
        color: $text;
        text-style: bold;
    }
    #btn-errors-only.err-off {
        background: $surface-darken-2;
        color: $text-muted;
        text-style: dim;
    }
    #btn-layer {
        width: auto;
        min-width: 4;
        margin-right: 1;
        padding: 0;
        text-style: bold;
    }
    #btn-layer.layer-all {
        background: $warning-darken-1;
        color: $text;
    }
    #btn-layer.layer-usb {
        background: $accent;
        color: $text;
    }
    #btn-layer.layer-scsi {
        background: $success-darken-1;
        color: $text;
    }
    #search-input {
        height: 1;
        padding: 0 1;
        display: none;
    }
    #packet-table {
        height: 2fr;
        border: solid $primary;
    }
    #inspector {
        height: 1fr;
        min-height: 7;
        border: solid $secondary;
    }
    #hex-pane, #detail-pane {
        width: 1fr;
        padding: 0 1;
    }
    #hex-pane {
        border-right: solid $secondary;
    }
    #hex-inspector {
        width: auto;
    }
    #status-bar {
        height: 1;
        padding: 0 1;
        background: $surface-darken-2;
        color: $text;
    }
    """

    BINDINGS = [
        Binding("s", "toggle_capture", "Start/Stop"),
        Binding("slash", "open_search", "Search"),
        Binding("escape", "close_search", "Clear Search", show=False),
        Binding("n", "next_error", "Next Err"),
        Binding("N", "prev_error", "Prev Err", show=False),
        Binding("l", "cycle_layer", "Layer"),
        Binding("u", "toggle_time_unit", "Unit"),
        Binding("i", "toggle_inspector", "Inspector"),
        Binding("v", "toggle_full_hex", "Full Hex", show=False),
        Binding("y", "copy_hex", "Copy Hex"),
        Binding("e", "toggle_errors_only", "Err Only"),
        Binding("a", "enable_all_phases", "All", show=False),
        Binding("f", "toggle_autoscroll", "Follow"),
        Binding("c", "clear_packets", "Clear"),
        Binding("x", "export_jsonl", "JSONL"),
        Binding("t", "export_txt", "TXT"),
        Binding("r", "refresh_devices", "Refresh", show=False),
        Binding("1", "toggle_phase_key('1')", "CTL", show=False),
        Binding("2", "toggle_phase_key('2')", "IN", show=False),
        Binding("3", "toggle_phase_key('3')", "OUT", show=False),
        Binding("4", "toggle_phase_key('4')", "USTS", show=False),
        Binding("5", "toggle_phase_key('5')", "RESET", show=False),
        Binding("6", "toggle_phase_key('6')", "CDB", show=False),
        Binding("7", "toggle_phase_key('7')", "SCSI", show=False),
        Binding("8", "toggle_phase_key('8')", "SENSE", show=False),
        Binding("9", "toggle_phase_key('9')", "SSTS", show=False),
        Binding("0", "toggle_phase_key('0')", "ok", show=False),
        Binding("q", "quit", "Quit"),
    ]

    def __init__(
        self,
        *,
        session_factory: Callable[[CaptureConfig], CaptureSession] | None = None,
        device_scanner: Callable[[], list[StorageDevice]] | None = None,
        initial_dev: str | None = None,
        replay_path: Path | None = None,
        export_dir: Path = Path("/tmp"),
        snaplen: int | None = None,
    ) -> None:
        super().__init__()
        # Disable 60fps scroll/transition animation timers and tune wheel speed for large tables
        self.animation_level = "none"
        self.scroll_sensitivity_y = 5.0
        self._session_factory = session_factory or CaptureSession
        self._device_scanner = device_scanner or scan_storage_devices
        self._initial_dev = initial_dev
        self._replay_path = replay_path
        self._export_dir = export_dir
        self._snaplen = snaplen

        self._devices: list[StorageDevice] = []
        self._selected_dev: str | None = None
        self._session: CaptureSession | None = None
        self._capturing: bool = False
        self._stopping: bool = False
        self._replay_mode: bool = replay_path is not None

        self._layer_filter: LayerFilter = "ALL"
        self._enabled_phases: set[Phase] = set(Phase)
        self._errors_only: bool = False
        self._search_query: str = ""
        self._search_needle: str = ""
        self._search_timer: object | None = None
        self._last_search_input_at: float = 0.0
        self._smart_time: bool = True
        self._autoscroll: bool = True

        # Bounded thread-safe pending queue drained strictly on the 75ms timer
        self._pending_lock = threading.Lock()
        self._pending: deque[UnifiedPacket] = deque(maxlen=self.MAX_BUFFER_PACKETS)
        self._packets: deque[UnifiedPacket] = deque(maxlen=self.MAX_BUFFER_PACKETS)
        self._packets_bytes: int = 0
        self._packets_by_seq: dict[int, UnifiedPacket] = {}
        self._table_row_keys: deque[str] = deque()
        self._visible_packets: deque[UnifiedPacket] = deque()
        self._latest_matching: deque[UnifiedPacket] = deque()
        self._table_dirty: bool = False
        self._deferred_new_count: int = 0
        self._last_bulk_rebuild: float = 0.0
        self._skip_scroll_check: bool = False
        self._inspector_full_hex: bool = False
        self._selected_packet: UnifiedPacket | None = None
        self._pending_inspector_pkt: UnifiedPacket | None = None
        self._inspector_timer: object | None = None
        self._last_highlight_at: float = 0.0
        self._last_status_text: str = ""

        self._total_packets = 0
        self._error_count = 0
        self._dropped_packets = 0
        self._rate_window_start = time.monotonic()
        self._rate_window_count = 0
        self._pkt_rate = 0.0
        self._notice = "Select a USB Mass Storage device to begin."
        self.last_export_path: Path | None = None

    def compose(self) -> ComposeResult:
        yield Header()
        with Horizontal(id="control-bar"):
            yield Select(
                [],
                prompt="Select USB Mass Storage device...",
                id="dev-select",
                compact=True,
            )
            yield Button("Refresh", id="btn-refresh", compact=True)
            yield Button("▶ Start", id="btn-start", variant="success", disabled=True, compact=True)
            yield Button("●Follow", id="btn-follow", classes="follow-on", compact=True)
            yield Button("Clear", id="btn-clear", compact=True)
            yield Button("JSONL", id="btn-export-jsonl", compact=True)
            yield Button("TXT", id="btn-export-txt", compact=True)
        with Horizontal(id="phase-bar"):
            yield Button("ALL", id="btn-layer", classes="layer-all", compact=True)
            for phase in FILTER_PHASES:
                yield Button(
                    phase.value,
                    id=f"phase-{phase.name.lower()}",
                    classes="phase-btn phase-on",
                    compact=True,
                )
            yield Button(
                "ERR", id="btn-errors-only", classes="phase-btn err-off", compact=True
            )
        yield Input(
            placeholder="Filter packets (desc / hex / tag / ep) — Enter to browse, Esc to clear",
            id="search-input",
            compact=True,
            disabled=True,
        )
        yield _PacketTable(id="packet-table", cursor_type="row", zebra_stripes=True)
        with Horizontal(id="inspector"):
            with VerticalScroll(id="hex-pane"):
                yield Static(
                    "Select a packet row to inspect Hex + ASCII dump.",
                    id="hex-inspector",
                    markup=False,
                )
            with VerticalScroll(id="detail-pane"):
                yield Static(
                    "Decoded protocol fields will appear here.",
                    id="detail-inspector",
                    markup=False,
                )
        yield Static("", id="status-bar")
        yield Footer()

    def on_mount(self) -> None:
        table = self.query_one("#packet-table", DataTable)
        table.add_columns(
            "Seq", "Device", "Phase", "EP", "Tag", "Data", "Description", "Time", "Delta"
        )
        if self._replay_path is not None:
            self._load_replay_file(self._replay_path)
        else:
            self._refresh_devices()
        self._update_phase_buttons()
        self._sync_follow_button()
        table.focus()
        self._flush_timer = self.set_interval(self.BATCH_INTERVAL_SEC, self._flush_pending_packets)
        self._update_status_bar()

    def on_unmount(self) -> None:
        if hasattr(self, "_flush_timer") and self._flush_timer is not None:
            self._flush_timer.stop()
        if self._inspector_timer is not None:
            try:
                self._inspector_timer.stop()  # type: ignore[attr-defined]
            except Exception:
                pass
            self._inspector_timer = None
        if self._search_timer is not None:
            try:
                self._search_timer.stop()  # type: ignore[attr-defined]
            except Exception:
                pass
            self._search_timer = None
        if self._session is not None:
            try:
                self._session.stop()
            except Exception:
                pass
            self._session = None

    def enqueue_packet(self, pkt: UnifiedPacket) -> None:
        """Thread-safe packet ingestion callback (never mutates widgets directly)."""
        with self._pending_lock:
            self._pending.append(pkt)

    def _append_packet_to_ring(self, pkt: UnifiedPacket) -> None:
        """Append packet into bounded count + byte-budget ring buffer (O(1) amortized)."""
        weight = len(pkt.raw_hex) + len(pkt.desc) + 256
        if len(self._packets) == self._packets.maxlen and self._packets:
            evicted = self._packets[0]
            self._packets_bytes -= len(evicted.raw_hex) + len(evicted.desc) + 256
            self._packets_by_seq.pop(evicted.seq, None)
        self._packets.append(pkt)
        self._packets_bytes += weight
        self._packets_by_seq[pkt.seq] = pkt
        while (
            self.MAX_BUFFER_BYTES > 0
            and self._packets_bytes > self.MAX_BUFFER_BYTES
            and len(self._packets) > 1
        ):
            evicted = self._packets.popleft()
            self._packets_bytes -= len(evicted.raw_hex) + len(evicted.desc) + 256
            self._packets_by_seq.pop(evicted.seq, None)

    def _load_replay_file(self, path: Path) -> None:
        self._replay_mode = True
        self._autoscroll = False
        self.query_one("#dev-select", Select).disabled = True
        self.query_one("#btn-refresh", Button).disabled = True
        self._sync_start_button()

        if not path.is_file():
            self._notice = f"Replay file not found: {path}"
            return

        fmt = JsonlFormatter()
        loaded = 0
        try:
            with open(path, encoding="utf-8") as fh:
                for line in fh:
                    line = line.strip()
                    if not line:
                        continue
                    pkt = fmt.parse_line(line)
                    self._append_packet_to_ring(pkt)
                    self._total_packets += 1
                    if pkt.is_error:
                        self._error_count += 1
                    loaded += 1
        except Exception as exc:
            self._notice = f"Failed to load replay file: {exc}"
            return

        self._rebuild_table()
        if self._visible_packets:
            self._update_inspector(self._visible_packets[0])
        self._notice = f"Loaded {loaded} packets from {path.name} (offline replay)."

    def _refresh_devices(self) -> None:
        self._devices = self._device_scanner()
        options: list[tuple[str, str]] = []
        for d in self._devices:
            short_nodes = [Path(p).name for p in (d.sd_node, d.sg_node) if p]
            nodes = "/".join(short_nodes) or "-"
            label = f"{d.dev_id} | {d.vid_pid} | {d.protocol} | {nodes}"
            options.append((label, d.dev_id))

        select = self.query_one("#dev-select", Select)
        select.set_options(options)

        matched_val: str | None = None
        if self._initial_dev:
            for d in self._devices:
                if self._initial_dev in (d.dev_id, d.vid_pid, *d.sd_nodes, *d.sg_nodes):
                    matched_val = d.dev_id
                    break
            self._initial_dev = None
        elif self._selected_dev and any(d.dev_id == self._selected_dev for d in self._devices):
            matched_val = self._selected_dev

        if matched_val is not None:
            select.value = matched_val
            self._selected_dev = matched_val
        else:
            self._selected_dev = None

        self._sync_start_button()
        if not self._devices:
            self._notice = "No USB Mass Storage devices detected. Plug in a drive and press 'r'."
        self._update_status_bar()

    def _sync_start_button(self) -> None:
        btn = self.query_one("#btn-start", Button)
        if self._replay_mode:
            btn.label = "Replay"
            btn.variant = "default"
            btn.disabled = True
        elif self._stopping:
            btn.label = "Stopping..."
            btn.variant = "warning"
            btn.disabled = True
        elif self._capturing:
            btn.label = "■ Stop"
            btn.variant = "error"
            btn.disabled = False
        else:
            btn.label = "▶ Start"
            btn.variant = "success"
            btn.disabled = self._selected_dev is None

    def _sync_follow_button(self) -> None:
        if not self.is_mounted:
            return
        btn = self.query_one("#btn-follow", Button)
        btn.remove_class("follow-on", "follow-off")
        if self._autoscroll:
            btn.label = "●Follow"
            btn.add_class("follow-on")
        else:
            btn.label = "○Follow"
            btn.add_class("follow-off")

    def _packet_matches_filter(self, pkt: UnifiedPacket) -> bool:
        if self._errors_only and not pkt.is_error:
            return False
        if self._layer_filter != "ALL" and pkt.layer != self._layer_filter:
            return False
        if pkt.phase not in self._enabled_phases:
            return False
        if self._search_needle:
            needle = self._search_needle
            if needle in pkt.desc.lower():
                return True
            hex_prefix = pkt.raw_hex[: self.SEARCH_HEX_PREFIX_BYTES * 3]
            if needle in hex_prefix:
                return True
            haystack = (
                f"{pkt.ep or ''} {pkt.tag if pkt.tag is not None else ''} "
                f"{pkt.phase.value} {pkt.dev}"
            ).lower()
            if needle not in haystack:
                return False
        return True

    def _row_cells(self, pkt: UnifiedPacket) -> tuple[object, ...]:
        data_str = format_hex_grouped(pkt.raw_hex, max_bytes=12, full_len=pkt.full_len)
        tag_str = str(pkt.tag) if pkt.tag is not None else "-"
        time_str = format_duration_us(pkt.rel_us, smart=self._smart_time)
        delta_str = format_duration_us(pkt.delta_us, smart=self._smart_time)

        # High-contrast red for error rows; calm scannable phase-badge tint for normal rows
        if pkt.is_error:
            vals = (
                str(pkt.seq),
                pkt.dev,
                pkt.phase.value,
                pkt.ep or "-",
                tag_str,
                data_str,
                pkt.desc,
                time_str,
                delta_str,
            )
            return tuple(Text(v, style="bold red") for v in vals)

        phase_style = ""
        if pkt.phase is Phase.OK:
            phase_style = "bold green"
        elif pkt.phase is Phase.CDB:
            phase_style = "bold cyan"
        elif pkt.phase is Phase.CTL:
            phase_style = "bold magenta"
        elif pkt.phase is Phase.PNP:
            phase_style = "bold yellow"
        elif pkt.phase in (Phase.IN, Phase.OUT):
            phase_style = "bold blue"

        return (
            str(pkt.seq),
            pkt.dev,
            Text(pkt.phase.value, style=phase_style) if phase_style else pkt.phase.value,
            pkt.ep or "-",
            tag_str,
            data_str,
            pkt.desc,
            time_str,
            delta_str,
        )

    def _render_latest_window(self, table: DataTable, *, max_rows: int | None = None) -> None:
        """Replace DataTable contents with the bounded latest matching window in one pass."""
        cap = self.MAX_TABLE_ROWS if max_rows is None else min(self.MAX_TABLE_ROWS, max_rows)
        window = list(self._latest_matching)[-cap:]
        table.clear()
        self._table_row_keys.clear()
        self._visible_packets = deque(window)
        for pkt in window:
            row_key = str(pkt.seq)
            table.add_row(*self._row_cells(pkt), key=row_key)
            self._table_row_keys.append(row_key)
        self._table_dirty = False
        self._deferred_new_count = 0
        self._last_bulk_rebuild = time.monotonic()

    def _follow_bottom(self, table: DataTable) -> None:
        if table.row_count > 0:
            self._skip_scroll_check = True
            table.move_cursor(row=table.row_count - 1, animate=False, scroll=True)
            table.scroll_end(animate=False, immediate=True)

    def _pause_autoscroll(self) -> None:
        if not self._autoscroll:
            return
        self._autoscroll = False
        self._sync_follow_button()
        self._notice = "Follow paused while scrolling (press 'f' to resume)."
        self._update_status_bar()

    def _start_async_stop(self, session: CaptureSession, *, reason: str) -> None:
        """Stop CaptureSession off the Textual event loop so thread joins never freeze UI."""
        self._session = None
        self._capturing = False
        self._stopping = True
        self._notice = "Stopping capture..."
        self._sync_start_button()
        self._update_status_bar()

        def _worker() -> None:
            try:
                final_stats = session.stop()
            except Exception:
                final_stats = CaptureStats()
            try:
                self.call_from_thread(self._on_session_stopped, final_stats, reason)
            except RuntimeError:
                pass

        threading.Thread(target=_worker, name="uscap-tui-stop", daemon=True).start()

    def _on_session_stopped(self, final_stats: CaptureStats, reason: str) -> None:
        if not self.is_mounted:
            return
        self._dropped_packets = final_stats.dropped_packets
        self._stopping = False
        if final_stats.stopped_by_pnp_remove:
            self._notice = "STOPPED (target PNP remove)"
        else:
            self._notice = reason
        self._sync_start_button()
        # Flush any trailing packets (e.g. orphan pending submits) emitted during stop()
        self._flush_pending_packets()
        # Expand live-stream tail window back to full MAX_TABLE_ROWS (5,000) for post-capture browse
        try:
            table = self.query_one("#packet-table", DataTable)
        except NoMatches:
            return
        if len(self._latest_matching) > table.row_count:
            self._render_latest_window(table)
            if self._autoscroll:
                self._follow_bottom(table)
            self._update_status_bar()

    def _flush_pending_packets(self) -> None:
        """Periodic 75ms batch flush from pending queue into DataTable (Invariant #5)."""
        if not self.is_mounted:
            return
        try:
            table = self.query_one("#packet-table", DataTable)
        except NoMatches:
            return
        batch: list[UnifiedPacket] = []
        with self._pending_lock:
            while self._pending:
                batch.append(self._pending.popleft())

        now = time.monotonic()

        # Detect manual scrollbar drag upward between ticks before appending new rows
        if self._skip_scroll_check:
            self._skip_scroll_check = False
        elif (
            self._autoscroll
            and table.max_scroll_y > 0
            and table.scroll_y < table.max_scroll_y - 1
        ):
            self._pause_autoscroll()

        if batch:
            matched: list[UnifiedPacket] = []
            for pkt in batch:
                self._append_packet_to_ring(pkt)
                self._total_packets += 1
                self._rate_window_count += 1
                if pkt.is_error:
                    self._error_count += 1

                if self._packet_matches_filter(pkt):
                    matched.append(pkt)
                    self._latest_matching.append(pkt)
                    while len(self._latest_matching) > self.MAX_TABLE_ROWS:
                        self._latest_matching.popleft()

            if matched:
                if self._capturing and not self._autoscroll:
                    # Keep the user's scrolled viewport 100% frozen & zero-CPU while paused
                    self._table_dirty = True
                    self._deferred_new_count += len(matched)
                else:
                    # During live high-rate capture with Follow=ON, cap live table rebuilds to
                    # LIVE_STREAM_ROWS (500 -> ~13ms vs 5000 -> ~300ms); stopping expands to 5,000.
                    active_cap = (
                        min(self.MAX_TABLE_ROWS, self.LIVE_STREAM_ROWS)
                        if self._capturing
                        else self.MAX_TABLE_ROWS
                    )
                    projected = table.row_count + len(matched)
                    excess = projected - active_cap
                    if excess <= 0:
                        for pkt in matched:
                            row_key = str(pkt.seq)
                            table.add_row(*self._row_cells(pkt), key=row_key)
                            self._table_row_keys.append(row_key)
                            self._visible_packets.append(pkt)
                        if self._autoscroll:
                            self._follow_bottom(table)
                    elif (
                        excess <= self._SMALL_PRUNE_THRESHOLD
                        and len(matched) <= self._SMALL_PRUNE_THRESHOLD
                    ):
                        for pkt in matched:
                            row_key = str(pkt.seq)
                            table.add_row(*self._row_cells(pkt), key=row_key)
                            self._table_row_keys.append(row_key)
                            self._visible_packets.append(pkt)
                        while len(self._table_row_keys) > active_cap:
                            old_key = self._table_row_keys.popleft()
                            if self._visible_packets:
                                self._visible_packets.popleft()
                            try:
                                table.remove_row(old_key)
                            except Exception:
                                pass
                        self._follow_bottom(table)
                    elif now - self._last_bulk_rebuild >= self.OVERFLOW_REBUILD_INTERVAL_SEC:
                        # Avoid O(N^2) per-row remove_row() storms under heavy USB bursts
                        self._render_latest_window(table, max_rows=active_cap)
                        self._follow_bottom(table)
                    else:
                        self._table_dirty = True
                        self._deferred_new_count += len(matched)
        elif (
            self._table_dirty
            and self._autoscroll
            and (now - self._last_bulk_rebuild >= self.OVERFLOW_REBUILD_INTERVAL_SEC)
        ):
            active_cap = (
                min(self.MAX_TABLE_ROWS, self.LIVE_STREAM_ROWS)
                if self._capturing
                else self.MAX_TABLE_ROWS
            )
            self._render_latest_window(table, max_rows=active_cap)
            self._follow_bottom(table)

        # Lock-free, ioctl-free live session check (NEVER call ioctl on the UI thread)
        if self._capturing and self._session is not None:
            self._dropped_packets = getattr(
                self._session, "dropped_packets", self._dropped_packets
            )
            if not self._session.is_running():
                self._start_async_stop(self._session, reason="Capture stopped.")

        elapsed = now - self._rate_window_start
        if elapsed >= 0.5:
            self._pkt_rate = self._rate_window_count / elapsed
            self._rate_window_start = now
            self._rate_window_count = 0

        self._update_status_bar()

    def _rebuild_table(self) -> None:
        table = self.query_one("#packet-table", DataTable)
        matching = [p for p in self._packets if self._packet_matches_filter(p)]
        window = matching[-self.MAX_TABLE_ROWS :]
        self._latest_matching = deque(window)
        self._render_latest_window(table)
        if self._autoscroll:
            self._follow_bottom(table)

    def _update_phase_buttons(self) -> None:
        layer_btn = self.query_one("#btn-layer", Button)
        layer_btn.label = self._layer_filter
        layer_btn.remove_class("layer-all", "layer-usb", "layer-scsi")
        layer_btn.add_class(f"layer-{self._layer_filter.lower()}")

        for phase in FILTER_PHASES:
            btn = self.query_one(f"#phase-{phase.name.lower()}", Button)
            btn.remove_class("phase-on", "phase-off", "phase-layer-muted")
            phase_layer = _PHASE_LAYER.get(phase, "SYS")
            excluded_by_layer = (
                self._layer_filter != "ALL" and phase_layer != self._layer_filter
            )
            if phase not in self._enabled_phases:
                btn.add_class("phase-off")
            elif excluded_by_layer:
                btn.add_class("phase-layer-muted")
            else:
                btn.add_class("phase-on")

        err_btn = self.query_one("#btn-errors-only", Button)
        err_btn.remove_class("err-on", "err-off")
        if self._errors_only:
            err_btn.label = "●ERR"
            err_btn.add_class("err-on")
        else:
            err_btn.label = "ERR"
            err_btn.add_class("err-off")

    def _update_status_bar(self) -> None:
        if not self.is_mounted:
            return
        if self._replay_mode:
            state = "REPLAY"
            target = self._replay_path.name if self._replay_path else "-"
        elif self._stopping:
            state = "STOPPING"
            target = self._selected_dev or "-"
        else:
            state = "CAPTURING" if self._capturing else "IDLE"
            target = self._selected_dev or "-"
        scroll = "ON" if self._autoscroll else "OFF"
        deferred_tag = (
            f" (+{self._deferred_new_count} new)"
            if (not self._autoscroll and self._deferred_new_count > 0)
            else ""
        )
        unit = "auto" if self._smart_time else "us"
        err_mode = " | ERR-ONLY" if self._errors_only else ""
        search_tag = f" | /={self._search_query}" if self._search_query else ""
        status_str = (
            f"[{state}] {target} | Layer={self._layer_filter} | Unit={unit} | "
            f"Pkts={self._total_packets} | Err={self._error_count} | "
            f"Drop={self._dropped_packets} | {self._pkt_rate:.0f}/s | "
            f"Follow={scroll}{deferred_tag}{err_mode}{search_tag} | {self._notice}"
        )
        if status_str == self._last_status_text:
            return
        try:
            bar = self.query_one("#status-bar", Static)
        except NoMatches:
            return
        self._last_status_text = status_str
        bar.update(Text(status_str))

    def _schedule_inspector_update(self, pkt: UnifiedPacket | None) -> None:
        """Instant on idle single move; pure trailing debounce during sustained scrolling."""
        if pkt is not self._selected_packet:
            self._inspector_full_hex = False
        self._selected_packet = pkt
        self._pending_inspector_pkt = pkt

        now = time.monotonic()
        gap = now - self._last_highlight_at
        self._last_highlight_at = now

        inspector = self.query_one("#inspector")
        if not inspector.display:
            return

        high_rate_follow = self._capturing and self._autoscroll and self._pkt_rate >= 100.0
        if (
            not high_rate_follow
            and gap >= self.INSPECTOR_IDLE_GAP_SEC
            and self._inspector_timer is None
        ):
            self._update_inspector(pkt)
            return

        if self._inspector_timer is not None:
            try:
                self._inspector_timer.stop()  # type: ignore[attr-defined]
            except Exception:
                pass
        self._inspector_timer = self.set_timer(
            self.INSPECTOR_DEBOUNCE_SEC, self._flush_deferred_inspector
        )

    def _flush_deferred_inspector(self) -> None:
        self._inspector_timer = None
        if not self.is_mounted or not self.query_one("#inspector").display:
            return
        self._update_inspector(self._pending_inspector_pkt)

    def _update_inspector(self, pkt: UnifiedPacket | None) -> None:
        if pkt is not self._selected_packet:
            self._inspector_full_hex = False
        self._selected_packet = pkt
        hex_widget = self.query_one("#hex-inspector", Static)
        detail_widget = self.query_one("#detail-inspector", Static)
        if pkt is None:
            hex_widget.update("Select a packet row to inspect Hex + ASCII dump.")
            detail_widget.update("Decoded protocol fields will appear here.")
            return

        stripped_hex = pkt.raw_hex.strip()
        shown_len = (len(stripped_hex) + 1) // 3 if stripped_hex else 0
        is_preview = (
            shown_len > self.INSPECTOR_PREVIEW_BYTES and not self._inspector_full_hex
        )

        hex_text = Text(no_wrap=True)
        hex_text.append("Payload", style="bold cyan")
        hex_text.append(f" ({pkt.full_len}B)")
        if pkt.full_len > shown_len and shown_len > 0:
            hex_text.append(f" (captured {shown_len}B/{pkt.full_len}B)", style="yellow")
        if is_preview:
            hex_text.append(
                f" (preview {self.INSPECTOR_PREVIEW_BYTES}B/{shown_len}B — v: full)",
                style="yellow",
            )
            dump = format_hex_ascii_dump(pkt.raw_hex, max_bytes=self.INSPECTOR_PREVIEW_BYTES)
        else:
            if shown_len > self.INSPECTOR_PREVIEW_BYTES:
                hex_text.append(" (full — v: preview)", style="green")
            dump = format_hex_ascii_dump(pkt.raw_hex)
        hex_text.append("  (y: copy)\n", style="dim")
        hex_text.append(dump)
        hex_widget.update(hex_text)

        tag_val = str(pkt.tag) if pkt.tag is not None else "-"
        rel_str = format_duration_us(pkt.rel_us, smart=self._smart_time)
        delta_str = format_duration_us(pkt.delta_us, smart=self._smart_time)

        detail_text = Text(no_wrap=True)
        detail_text.append("Packet\n", style="bold cyan")
        detail_text.append(f"  Seq: {pkt.seq} | Layer: {pkt.layer} | Phase: ")
        detail_text.append(pkt.phase.value, style="bold red" if pkt.is_error else "bold green")
        detail_text.append(f"\n  Dev: {pkt.dev} | EP: {pkt.ep or '-'} | Tag: {tag_val}\n")
        detail_text.append("  Summary: ")
        detail_text.append(pkt.desc, style="bold")
        detail_text.append("\n")
        detail_text.append("Timing\n", style="bold cyan")
        detail_text.append(f"  Time: {rel_str} | Delta: {delta_str} | Mono: {pkt.ts_us}us")
        if "urb_latency_us" in pkt.details:
            detail_text.append("\n  URB Latency: ")
            detail_text.append(f"{pkt.details['urb_latency_us']} us", style="bold cyan")
        if "late_arrival_us" in pkt.details:
            detail_text.append(
                f"\n  Late Arrival Lag: {pkt.details['late_arrival_us']} us",
                style="bold yellow",
            )

        extra_fields = {
            k: v
            for k, v in pkt.details.items()
            if k not in ("urb_latency_us", "late_arrival_us")
        }
        if extra_fields:
            detail_text.append("\n")
            detail_text.append("Decoded Fields", style="bold cyan")
            for k, v in extra_fields.items():
                detail_text.append(f"\n  {k:<16}: ")
                if k in ("bushound_equiv", "sense_key", "asc_desc") and pkt.is_error:
                    detail_text.append(v, style="bold red")
                else:
                    detail_text.append(v)
        detail_widget.update(detail_text)

    # --- Event Handlers & Actions ---

    def on_select_changed(self, event: Select.Changed) -> None:
        if event.select.id != "dev-select":
            return
        if event.value is Select.BLANK or event.value is None:
            self._selected_dev = None
        else:
            self._selected_dev = str(event.value)
            self._notice = f"Selected device {self._selected_dev}. Press 's' or click Start."
            self.query_one("#packet-table", DataTable).focus()
        self._sync_start_button()
        self._update_status_bar()

    def _apply_search_filter(self) -> None:
        self._search_timer = None
        if not self.is_mounted:
            return
        self._rebuild_table()
        self._update_status_bar()

    def on_input_changed(self, event: Input.Changed) -> None:
        if event.input.id != "search-input":
            return
        self._search_query = event.value.strip()
        self._search_needle = self._search_query.lower()
        now = time.monotonic()
        gap = now - self._last_search_input_at
        self._last_search_input_at = now

        if self._search_timer is not None:
            try:
                self._search_timer.stop()  # type: ignore[attr-defined]
            except Exception:
                pass
            self._search_timer = None

        if len(self._packets) < 500 or gap >= self.INSPECTOR_IDLE_GAP_SEC:
            self._apply_search_filter()
        else:
            self._search_timer = self.set_timer(
                self.SEARCH_DEBOUNCE_SEC, self._apply_search_filter
            )

    def on_input_submitted(self, event: Input.Submitted) -> None:
        if event.input.id != "search-input":
            return
        if self._search_timer is not None:
            try:
                self._search_timer.stop()  # type: ignore[attr-defined]
            except Exception:
                pass
            self._apply_search_filter()
        # Keep filter active and move focus back to packet table for browsing
        self.query_one("#packet-table", DataTable).focus()

    def on_button_pressed(self, event: Button.Pressed) -> None:
        bid = event.button.id or ""
        if bid == "btn-refresh":
            self.action_refresh_devices()
        elif bid == "btn-start":
            self.action_toggle_capture()
        elif bid == "btn-follow":
            self.action_toggle_autoscroll()
        elif bid == "btn-clear":
            self.action_clear_packets()
        elif bid == "btn-export-jsonl":
            self.action_export_jsonl()
        elif bid == "btn-export-txt":
            self.action_export_txt()
        elif bid == "btn-layer":
            self.action_cycle_layer()
        elif bid == "btn-errors-only":
            self.action_toggle_errors_only()
        elif bid.startswith("phase-"):
            phase_name = bid.removeprefix("phase-").upper()
            try:
                phase = Phase[phase_name]
            except KeyError:
                return
            self._toggle_phase(phase)
        # Return focus to table so button :focus highlight never masks new toggle state
        # and arrow/PgUp/PgDn keys keep scrolling immediately.
        self.query_one("#packet-table", DataTable).focus()

    def on_key(self, event: events.Key) -> None:
        if not self._autoscroll:
            return
        if event.key in ("up", "pageup", "home"):
            table = self.query_one("#packet-table", DataTable)
            if self.focused is table and table.row_count > 1:
                self._pause_autoscroll()

    def on_data_table_row_highlighted(self, event: DataTable.RowHighlighted) -> None:
        if event.row_key is None or event.row_key.value is None:
            return
        try:
            seq = int(str(event.row_key.value))
        except ValueError:
            return
        self._schedule_inspector_update(self._packets_by_seq.get(seq))

    def on_data_table_row_selected(self, event: DataTable.RowSelected) -> None:
        if event.row_key is None or event.row_key.value is None:
            return
        table = self.query_one("#packet-table", DataTable)
        if self._autoscroll and event.cursor_row < table.row_count - 1:
            self._pause_autoscroll()
        try:
            seq = int(str(event.row_key.value))
        except ValueError:
            return
        self._update_inspector(self._packets_by_seq.get(seq))

    def action_open_search(self) -> None:
        search = self.query_one("#search-input", Input)
        search.disabled = False
        search.display = True
        search.focus()

    def action_close_search(self) -> None:
        search = self.query_one("#search-input", Input)
        if not search.display and not self._search_query:
            return
        search.value = ""
        self._search_query = ""
        self._search_needle = ""
        if self._search_timer is not None:
            try:
                self._search_timer.stop()  # type: ignore[attr-defined]
            except Exception:
                pass
            self._search_timer = None
        search.display = False
        search.disabled = True
        self._rebuild_table()
        self.query_one("#packet-table", DataTable).focus()
        self._notice = "Search cleared."
        self._update_status_bar()

    def _jump_error(self, *, direction: int) -> None:
        table = self.query_one("#packet-table", DataTable)
        error_rows = [idx for idx, pkt in enumerate(self._visible_packets) if pkt.is_error]
        if not error_rows:
            self._notice = "No error packets in current view."
            self._update_status_bar()
            return

        cur = table.cursor_row
        if direction > 0:
            candidates = [idx for idx in error_rows if idx > cur]
            target_row = candidates[0] if candidates else error_rows[0]
        else:
            candidates = [idx for idx in error_rows if idx < cur]
            target_row = candidates[-1] if candidates else error_rows[-1]

        if self._autoscroll:
            self._autoscroll = False
            self._sync_follow_button()
        table.move_cursor(row=target_row, animate=False, scroll=True)
        pkt = self._visible_packets[target_row]
        self._update_inspector(pkt)
        self._notice = f"Jumped to error seq={pkt.seq} ({pkt.phase.value})."
        self._update_status_bar()

    def action_next_error(self) -> None:
        self._jump_error(direction=1)

    def action_prev_error(self) -> None:
        self._jump_error(direction=-1)

    def action_cycle_layer(self) -> None:
        idx = _LAYER_CYCLE.index(self._layer_filter)
        self._layer_filter = _LAYER_CYCLE[(idx + 1) % len(_LAYER_CYCLE)]
        self._update_phase_buttons()
        self._rebuild_table()
        self._notice = f"Layer filter: {self._layer_filter}"
        self._update_status_bar()

    def action_toggle_time_unit(self) -> None:
        self._smart_time = not self._smart_time
        self._rebuild_table()
        if self._selected_packet is not None:
            self._update_inspector(self._selected_packet)
        self._notice = "Time unit: auto (us/ms/s)" if self._smart_time else "Time unit: raw us"
        self._update_status_bar()

    def action_toggle_inspector(self) -> None:
        inspector = self.query_one("#inspector")
        inspector.display = not inspector.display
        if inspector.display and self._selected_packet is not None:
            self._update_inspector(self._selected_packet)
        self._notice = "Inspector shown." if inspector.display else "Inspector collapsed."
        self._update_status_bar()

    def action_toggle_full_hex(self) -> None:
        if self._selected_packet is None:
            return
        self._inspector_full_hex = not self._inspector_full_hex
        self._update_inspector(self._selected_packet)
        self._notice = (
            "Inspector showing full hex payload."
            if self._inspector_full_hex
            else f"Inspector showing {self.INSPECTOR_PREVIEW_BYTES}B preview."
        )
        self._update_status_bar()

    def action_copy_hex(self) -> None:
        pkt = self._selected_packet
        if pkt is None:
            table = self.query_one("#packet-table", DataTable)
            if 0 <= table.cursor_row < len(self._visible_packets):
                pkt = self._visible_packets[table.cursor_row]
        if pkt is None:
            self._notice = "No packet selected to copy."
            self._update_status_bar()
            return
        text = pkt.raw_hex or pkt.desc
        self.copy_to_clipboard(text)
        self._notice = f"Copied seq={pkt.seq} hex to clipboard ({len(text)} chars)."
        self._update_status_bar()

    def action_refresh_devices(self) -> None:
        if self._replay_mode:
            return
        if self._capturing or self._stopping:
            self._notice = "Stop capture before refreshing devices."
            self.notify(self._notice, severity="warning", timeout=2.0)
            self._update_status_bar()
            return
        self._refresh_devices()
        count = len(self._devices)
        if count:
            self.notify(f"Found {count} USB Mass Storage device(s).", timeout=2.0)
        else:
            self.notify("No USB Mass Storage devices detected.", severity="warning", timeout=2.0)

    def action_toggle_capture(self) -> None:
        if self._replay_mode:
            self._notice = "Offline replay mode — live capture is disabled."
            self._update_status_bar()
            return
        if self._stopping:
            return

        if self._capturing:
            if self._session is not None:
                self._start_async_stop(self._session, reason="Capture stopped.")
                return
            self._capturing = False
            self._notice = "Capture stopped."
            self._sync_start_button()
            self._update_status_bar()
            return

        if not self._selected_dev:
            self._notice = "Select a target device first (All-Bus is disabled)."
            self._update_status_bar()
            return

        # TUI maintains its own 128 MB ring buffer, so CaptureSession doesn't need
        # a duplicate packet buffer (pressing Clear in TUI immediately frees memory).
        cfg = CaptureConfig(dev=self._selected_dev, snaplen=self._snaplen, max_buffer=0)
        session = self._session_factory(cfg)
        session.subscribe(self.enqueue_packet)
        try:
            session.start()
        except CaptureError as exc:
            self._notice = f"Start failed: {exc}"
            self._update_status_bar()
            return

        self._session = session
        self._capturing = True
        self._notice = f"Capturing {self._selected_dev}..."
        self._sync_start_button()
        self._update_status_bar()

    def action_clear_packets(self) -> None:
        with self._pending_lock:
            self._pending.clear()
        self._packets.clear()
        self._packets_bytes = 0
        self._packets_by_seq.clear()
        self._table_row_keys.clear()
        self._visible_packets.clear()
        self._latest_matching.clear()
        self._table_dirty = False
        self._deferred_new_count = 0
        self._total_packets = 0
        self._error_count = 0
        self.query_one("#packet-table", DataTable).clear()
        self._update_inspector(None)
        self._notice = "Cleared capture view."
        self.notify(self._notice, timeout=1.5)
        self._update_status_bar()

    def _filtered_packets(self) -> list[UnifiedPacket]:
        return [p for p in self._packets if self._packet_matches_filter(p)]

    def _finish_export(self, out_path: Path, count: int, error: str | None = None) -> None:
        if not self.is_mounted:
            return
        if error is not None:
            self._notice = f"Export failed: {error}"
            self.notify(self._notice, severity="error", timeout=3.0)
        else:
            self.last_export_path = out_path
            self._notice = f"Exported {count} pkts -> {out_path} (0600)"
            self.notify(f"Exported {count} pkts -> {out_path.name}", timeout=2.5)
        self._update_status_bar()

    def _run_export(
        self,
        out_path: Path,
        packets: list[UnifiedPacket],
        writer: Callable[[Path, list[UnifiedPacket]], None],
    ) -> None:
        if len(packets) <= self.ASYNC_EXPORT_THRESHOLD:
            try:
                writer(out_path, packets)
            except Exception as exc:
                self._finish_export(out_path, 0, error=str(exc))
                return
            self._finish_export(out_path, len(packets))
            return

        self._notice = f"Exporting {len(packets)} pkts -> {out_path.name}..."
        self.notify(self._notice, timeout=1.5)
        self._update_status_bar()

        def _worker() -> None:
            err: str | None = None
            try:
                writer(out_path, packets)
            except Exception as exc:
                err = str(exc)
            try:
                self.call_from_thread(self._finish_export, out_path, len(packets), err)
            except RuntimeError:
                pass

        threading.Thread(target=_worker, name="uscap-tui-export", daemon=True).start()

    def action_export_jsonl(self) -> None:
        ts = datetime.now().strftime("%Y%m%d_%H%M%S")
        out_path = self._export_dir / f"uscap_tui_{ts}.jsonl"
        packets = self._filtered_packets()

        def _write(path: Path, pkts: list[UnifiedPacket]) -> None:
            fmt = JsonlFormatter()
            with open_secure_file(path) as fh:
                for pkt in pkts:
                    fh.write(fmt.format_packet(pkt) + "\n")

        self._run_export(out_path, packets, _write)

    def action_export_txt(self) -> None:
        ts = datetime.now().strftime("%Y%m%d_%H%M%S")
        out_path = self._export_dir / f"uscap_tui_{ts}.txt"
        packets = self._filtered_packets()

        def _write(path: Path, pkts: list[UnifiedPacket]) -> None:
            fmt = TableFormatter(wide=True)
            with open_secure_file(path) as fh:
                fh.write(fmt.format_table(pkts) + "\n")

        self._run_export(out_path, packets, _write)

    def action_toggle_errors_only(self) -> None:
        self._errors_only = not self._errors_only
        self._update_phase_buttons()
        self._rebuild_table()
        self._update_status_bar()

    def action_enable_all_phases(self) -> None:
        self._layer_filter = "ALL"
        self._enabled_phases = set(Phase)
        self._errors_only = False
        self._update_phase_buttons()
        self._rebuild_table()
        self._notice = "All layers & phases enabled."
        self._update_status_bar()

    def action_toggle_autoscroll(self) -> None:
        self._autoscroll = not self._autoscroll
        self._sync_follow_button()
        if self._autoscroll:
            table = self.query_one("#packet-table", DataTable)
            if self._table_dirty:
                cap = (
                    min(self.MAX_TABLE_ROWS, self.LIVE_STREAM_ROWS)
                    if self._capturing
                    else self.MAX_TABLE_ROWS
                )
                self._render_latest_window(table, max_rows=cap)
            self._follow_bottom(table)
            self._notice = "Follow resumed."
        else:
            self._notice = "Follow paused (press 'f' to resume)."
        self._update_status_bar()

    def action_toggle_phase_key(self, key: str) -> None:
        phase = KEY_TO_PHASE.get(key)
        if phase is not None:
            self._toggle_phase(phase)

    def _toggle_phase(self, phase: Phase) -> None:
        if phase in self._enabled_phases:
            self._enabled_phases.remove(phase)
        else:
            self._enabled_phases.add(phase)
        self._update_phase_buttons()
        self._rebuild_table()
        self._update_status_bar()


def run_tui(
    dev: str | None = None,
    snaplen: int | None = None,
    open_path: Path | None = None,
) -> None:
    """Launch the interactive Textual TUI (live capture or offline .jsonl replay)."""
    UscapApp(initial_dev=dev, snaplen=snaplen, replay_path=open_path).run()
