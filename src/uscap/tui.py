"""Textual interactive Bus Hound-style terminal monitor for uscap."""

from __future__ import annotations

import threading
import time
from collections import deque
from collections.abc import Callable
from datetime import datetime
from pathlib import Path

from rich.text import Text
from textual.app import App, ComposeResult
from textual.binding import Binding
from textual.containers import Horizontal, VerticalScroll
from textual.widgets import Button, DataTable, Footer, Header, Select, Static

from uscap.capture import CaptureConfig, CaptureError, CaptureSession, open_secure_file
from uscap.device import scan_storage_devices
from uscap.formatter import (
    JsonlFormatter,
    TableFormatter,
    format_hex_ascii_dump,
    format_hex_grouped,
)
from uscap.models import Phase, StorageDevice, UnifiedPacket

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


class UscapApp(App[None]):
    """Non-blocking Textual TUI for live dual-layer USB + SCSI packet inspection."""

    TITLE = "uscap — USB + SCSI Dual-Layer Capture"
    BATCH_INTERVAL_SEC: float = 0.075
    MAX_TABLE_ROWS: int = 5_000
    MAX_BUFFER_PACKETS: int = 50_000

    CSS = """
    #control-bar {
        height: 3;
        padding: 0 1;
        align-vertical: middle;
    }
    #dev-select {
        width: 1fr;
        min-width: 34;
    }
    #control-bar Button {
        margin-left: 1;
        min-width: 10;
    }
    #phase-bar {
        height: 3;
        padding: 0 1;
        align-vertical: middle;
    }
    .phase-btn {
        min-width: 7;
        margin-right: 1;
    }
    .phase-off {
        opacity: 0.45;
    }
    #packet-table {
        height: 2fr;
        border: solid $primary;
    }
    #inspector {
        height: 1fr;
        min-height: 8;
        border: solid $secondary;
    }
    #hex-pane, #detail-pane {
        width: 1fr;
        padding: 0 1;
    }
    #hex-pane {
        border-right: solid $secondary;
    }
    #status-bar {
        height: 1;
        padding: 0 1;
        background: $surface-darken-1;
        color: $text;
    }
    """

    BINDINGS = [
        Binding("s", "toggle_capture", "Start/Stop"),
        Binding("c", "clear_packets", "Clear"),
        Binding("x", "export_jsonl", "Export JSONL"),
        Binding("t", "export_txt", "Export TXT"),
        Binding("e", "toggle_errors_only", "Errors Only"),
        Binding("a", "enable_all_phases", "All Phases"),
        Binding("f", "toggle_autoscroll", "Auto-Scroll"),
        Binding("r", "refresh_devices", "Refresh"),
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
        export_dir: Path = Path("/tmp"),
        snaplen: int = 64,
    ) -> None:
        super().__init__()
        self._session_factory = session_factory or CaptureSession
        self._device_scanner = device_scanner or scan_storage_devices
        self._initial_dev = initial_dev
        self._export_dir = export_dir
        self._snaplen = snaplen

        self._devices: list[StorageDevice] = []
        self._selected_dev: str | None = None
        self._session: CaptureSession | None = None
        self._capturing: bool = False

        self._enabled_phases: set[Phase] = set(Phase)
        self._errors_only: bool = False
        self._autoscroll: bool = True

        # Bounded thread-safe pending queue drained strictly on the 75ms timer
        self._pending_lock = threading.Lock()
        self._pending: deque[UnifiedPacket] = deque(maxlen=self.MAX_BUFFER_PACKETS)
        self._packets: deque[UnifiedPacket] = deque(maxlen=self.MAX_BUFFER_PACKETS)
        self._packets_by_seq: dict[int, UnifiedPacket] = {}
        self._table_row_keys: deque[str] = deque()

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
            yield Select([], prompt="Select USB Mass Storage device...", id="dev-select")
            yield Button("Refresh", id="btn-refresh")
            yield Button("Start", id="btn-start", variant="success", disabled=True)
            yield Button("Clear", id="btn-clear")
            yield Button("JSONL", id="btn-export-jsonl")
            yield Button("TXT", id="btn-export-txt")
        with Horizontal(id="phase-bar"):
            for phase in FILTER_PHASES:
                yield Button(
                    phase.value,
                    id=f"phase-{phase.name.lower()}",
                    classes="phase-btn",
                    variant="primary",
                )
            yield Button("ERR", id="btn-errors-only", classes="phase-btn", variant="default")
        yield DataTable(id="packet-table", cursor_type="row", zebra_stripes=True)
        with Horizontal(id="inspector"):
            with VerticalScroll(id="hex-pane"):
                yield Static("Select a packet row to inspect Hex + ASCII dump.", id="hex-inspector")
            with VerticalScroll(id="detail-pane"):
                yield Static("Decoded protocol fields will appear here.", id="detail-inspector")
        yield Static("", id="status-bar")
        yield Footer()

    def on_mount(self) -> None:
        table = self.query_one("#packet-table", DataTable)
        table.add_columns(
            "Seq", "Device", "Phase", "EP", "Data", "Description", "Time(us)", "Delta(us)"
        )
        self._refresh_devices()
        self._flush_timer = self.set_interval(self.BATCH_INTERVAL_SEC, self._flush_pending_packets)
        self._update_status_bar()

    def on_unmount(self) -> None:
        if hasattr(self, "_flush_timer") and self._flush_timer is not None:
            self._flush_timer.stop()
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

    def _refresh_devices(self) -> None:
        self._devices = self._device_scanner()
        options: list[tuple[str, str]] = []
        for d in self._devices:
            nodes = "/".join(p for p in (d.sd_node, d.sg_node) if p) or "-"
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
        if self._capturing:
            btn.label = "Stop"
            btn.variant = "error"
            btn.disabled = False
        else:
            btn.label = "Start"
            btn.variant = "success"
            btn.disabled = self._selected_dev is None

    def _packet_matches_filter(self, pkt: UnifiedPacket) -> bool:
        if self._errors_only and not pkt.is_error:
            return False
        return pkt.phase in self._enabled_phases

    def _row_cells(self, pkt: UnifiedPacket) -> tuple[object, ...]:
        style = ""
        if pkt.is_error:
            style = "bold red"
        elif pkt.phase is Phase.OK:
            style = "green"
        elif pkt.phase is Phase.CDB:
            style = "cyan"
        elif pkt.phase is Phase.CTL:
            style = "magenta"
        elif pkt.phase is Phase.PNP:
            style = "bold yellow"

        data_str = format_hex_grouped(pkt.raw_hex, max_bytes=12, full_len=pkt.full_len)
        vals = (
            str(pkt.seq),
            pkt.dev,
            pkt.phase.value,
            pkt.ep or "-",
            data_str,
            pkt.desc,
            f"{pkt.rel_us:.3f}",
            f"{pkt.delta_us:.3f}",
        )
        if style:
            return tuple(Text(v, style=style) for v in vals)
        return vals

    def _flush_pending_packets(self) -> None:
        """Periodic 75ms batch flush from pending queue into DataTable (Invariant #5)."""
        if not self.is_mounted:
            return
        batch: list[UnifiedPacket] = []
        with self._pending_lock:
            while self._pending:
                batch.append(self._pending.popleft())

        if batch:
            table = self.query_one("#packet-table", DataTable)
            added = 0
            for pkt in batch:
                if len(self._packets) == self._packets.maxlen and self._packets:
                    evicted = self._packets[0]
                    self._packets_by_seq.pop(evicted.seq, None)
                self._packets.append(pkt)
                self._packets_by_seq[pkt.seq] = pkt
                self._total_packets += 1
                self._rate_window_count += 1
                if pkt.is_error:
                    self._error_count += 1

                if self._packet_matches_filter(pkt):
                    row_key = str(pkt.seq)
                    table.add_row(*self._row_cells(pkt), key=row_key)
                    self._table_row_keys.append(row_key)
                    added += 1
                    while len(self._table_row_keys) > self.MAX_TABLE_ROWS:
                        old_key = self._table_row_keys.popleft()
                        try:
                            table.remove_row(old_key)
                        except Exception:
                            pass

            if added > 0 and self._autoscroll:
                table.move_cursor(row=max(0, table.row_count - 1))

        # Check live session stats & graceful PNP remove auto-stop
        if self._capturing and self._session is not None:
            stats = self._session.stats()
            self._dropped_packets = stats.dropped_packets
            if not self._session.is_running():
                final_stats = self._session.stop()
                self._dropped_packets = final_stats.dropped_packets
                self._session = None
                self._capturing = False
                if final_stats.stopped_by_pnp_remove:
                    self._notice = "STOPPED (target PNP remove)"
                else:
                    self._notice = "Capture stopped."
                self._sync_start_button()

        now = time.monotonic()
        elapsed = now - self._rate_window_start
        if elapsed >= 0.5:
            self._pkt_rate = self._rate_window_count / elapsed
            self._rate_window_start = now
            self._rate_window_count = 0

        self._update_status_bar()

    def _rebuild_table(self) -> None:
        table = self.query_one("#packet-table", DataTable)
        table.clear()
        self._table_row_keys.clear()
        matching = [p for p in self._packets if self._packet_matches_filter(p)]
        for pkt in matching[-self.MAX_TABLE_ROWS :]:
            row_key = str(pkt.seq)
            table.add_row(*self._row_cells(pkt), key=row_key)
            self._table_row_keys.append(row_key)
        if self._autoscroll and table.row_count > 0:
            table.move_cursor(row=table.row_count - 1)

    def _update_phase_buttons(self) -> None:
        for phase in FILTER_PHASES:
            btn = self.query_one(f"#phase-{phase.name.lower()}", Button)
            if phase in self._enabled_phases:
                btn.variant = "primary"
                btn.remove_class("phase-off")
            else:
                btn.variant = "default"
                btn.add_class("phase-off")
        err_btn = self.query_one("#btn-errors-only", Button)
        err_btn.variant = "error" if self._errors_only else "default"

    def _update_status_bar(self) -> None:
        if not self.is_mounted:
            return
        state = "CAPTURING" if self._capturing else "IDLE"
        dev = self._selected_dev or "-"
        scroll = "ON" if self._autoscroll else "OFF"
        err_mode = " | ERRORS-ONLY" if self._errors_only else ""
        bar = self.query_one("#status-bar", Static)
        bar.update(
            f"[{state}] Dev={dev} | Pkts={self._total_packets} | Err={self._error_count} | "
            f"Drop={self._dropped_packets} | Rate={self._pkt_rate:.0f} pkt/s | "
            f"Scroll={scroll}{err_mode} | {self._notice}"
        )

    def _update_inspector(self, pkt: UnifiedPacket | None) -> None:
        hex_widget = self.query_one("#hex-inspector", Static)
        detail_widget = self.query_one("#detail-inspector", Static)
        if pkt is None:
            hex_widget.update("Select a packet row to inspect Hex + ASCII dump.")
            detail_widget.update("Decoded protocol fields will appear here.")
            return

        shown_len = len(pkt.raw_hex.split()) if pkt.raw_hex else 0
        trunc_note = (
            f" (truncated to {shown_len}B by snaplen)"
            if pkt.full_len > shown_len and shown_len > 0
            else ""
        )
        dump = format_hex_ascii_dump(pkt.raw_hex)
        hex_widget.update(f"Payload ({pkt.full_len}B{trunc_note}):\n{dump}")

        tag_val = pkt.tag if pkt.tag is not None else "-"
        lines = [
            f"Seq      : {pkt.seq}",
            f"Layer    : {pkt.layer} | Phase: {pkt.phase.value} | Error: {pkt.is_error}",
            f"Device   : {pkt.dev} | EP: {pkt.ep or '-'} | Tag: {tag_val}",
            f"Time(us) : {pkt.rel_us:.3f} (Delta: {pkt.delta_us:.3f}, Mono: {pkt.ts_us})",
            f"Summary  : {pkt.desc}",
        ]
        if pkt.details:
            lines.append("--- Decoded Fields ---")
            for k, v in pkt.details.items():
                lines.append(f"{k:<16}: {v}")
        detail_widget.update("\n".join(lines))

    # --- Event Handlers & Actions ---

    def on_select_changed(self, event: Select.Changed) -> None:
        if event.select.id != "dev-select":
            return
        if event.value is Select.BLANK or event.value is None:
            self._selected_dev = None
        else:
            self._selected_dev = str(event.value)
            self._notice = f"Selected device {self._selected_dev}. Press 's' or click Start."
        self._sync_start_button()
        self._update_status_bar()

    def on_button_pressed(self, event: Button.Pressed) -> None:
        bid = event.button.id or ""
        if bid == "btn-refresh":
            self.action_refresh_devices()
        elif bid == "btn-start":
            self.action_toggle_capture()
        elif bid == "btn-clear":
            self.action_clear_packets()
        elif bid == "btn-export-jsonl":
            self.action_export_jsonl()
        elif bid == "btn-export-txt":
            self.action_export_txt()
        elif bid == "btn-errors-only":
            self.action_toggle_errors_only()
        elif bid.startswith("phase-"):
            phase_name = bid.removeprefix("phase-").upper()
            try:
                phase = Phase[phase_name]
            except KeyError:
                return
            self._toggle_phase(phase)

    def on_data_table_row_highlighted(self, event: DataTable.RowHighlighted) -> None:
        if event.row_key is None or event.row_key.value is None:
            return
        try:
            seq = int(str(event.row_key.value))
        except ValueError:
            return
        self._update_inspector(self._packets_by_seq.get(seq))

    def on_data_table_row_selected(self, event: DataTable.RowSelected) -> None:
        if event.row_key is None or event.row_key.value is None:
            return
        try:
            seq = int(str(event.row_key.value))
        except ValueError:
            return
        self._update_inspector(self._packets_by_seq.get(seq))

    def action_refresh_devices(self) -> None:
        if self._capturing:
            self._notice = "Stop capture before refreshing devices."
            self._update_status_bar()
            return
        self._refresh_devices()

    def action_toggle_capture(self) -> None:
        if self._capturing:
            if self._session is not None:
                stats = self._session.stop()
                self._dropped_packets = stats.dropped_packets
                self._session = None
            self._capturing = False
            self._notice = "Capture stopped."
            self._sync_start_button()
            self._update_status_bar()
            return

        if not self._selected_dev:
            self._notice = "Select a target device first (All-Bus is disabled)."
            self._update_status_bar()
            return

        cfg = CaptureConfig(dev=self._selected_dev, snaplen=self._snaplen)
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
        self._packets_by_seq.clear()
        self._table_row_keys.clear()
        self._total_packets = 0
        self._error_count = 0
        self.query_one("#packet-table", DataTable).clear()
        self._update_inspector(None)
        self._notice = "Cleared capture view."
        self._update_status_bar()

    def _filtered_packets(self) -> list[UnifiedPacket]:
        return [p for p in self._packets if self._packet_matches_filter(p)]

    def action_export_jsonl(self) -> None:
        ts = datetime.now().strftime("%Y%m%d_%H%M%S")
        out_path = self._export_dir / f"uscap_tui_{ts}.jsonl"
        fmt = JsonlFormatter()
        packets = self._filtered_packets()
        with open_secure_file(out_path) as fh:
            for pkt in packets:
                fh.write(fmt.format_packet(pkt) + "\n")
        self.last_export_path = out_path
        self._notice = f"Exported {len(packets)} pkts -> {out_path} (0600)"
        self._update_status_bar()

    def action_export_txt(self) -> None:
        ts = datetime.now().strftime("%Y%m%d_%H%M%S")
        out_path = self._export_dir / f"uscap_tui_{ts}.txt"
        fmt = TableFormatter(wide=True)
        packets = self._filtered_packets()
        with open_secure_file(out_path) as fh:
            fh.write(fmt.format_table(packets) + "\n")
        self.last_export_path = out_path
        self._notice = f"Exported {len(packets)} pkts -> {out_path} (0600)"
        self._update_status_bar()

    def action_toggle_errors_only(self) -> None:
        self._errors_only = not self._errors_only
        self._update_phase_buttons()
        self._rebuild_table()
        self._update_status_bar()

    def action_enable_all_phases(self) -> None:
        self._enabled_phases = set(Phase)
        self._errors_only = False
        self._update_phase_buttons()
        self._rebuild_table()
        self._notice = "All phases enabled."
        self._update_status_bar()

    def action_toggle_autoscroll(self) -> None:
        self._autoscroll = not self._autoscroll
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


def run_tui(dev: str | None = None, snaplen: int = 64) -> None:
    """Launch the interactive Textual TUI."""
    UscapApp(initial_dev=dev, snaplen=snaplen).run()
