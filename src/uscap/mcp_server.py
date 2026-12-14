"""FastMCP / MCPServer implementation for LLM-friendly closed-loop USB + SCSI debugging."""

from __future__ import annotations

import atexit
import json
import re
import threading
import time
import uuid
from collections import deque
from collections.abc import Callable
from pathlib import Path
from typing import Any

try:
    from mcp.server.mcpserver import MCPServer
except ImportError:  # pragma: no cover - mcp 1.x fallback
    from mcp.server.fastmcp import FastMCP as MCPServer

from uscap.capture import CaptureConfig, CaptureSession
from uscap.device import scan_storage_devices
from uscap.models import Phase, StorageDevice
from uscap.parser import auto_decode, decode_usb_errno, parse_hex_bytes

CAPTURE_ID_RE = re.compile(r"^[a-zA-Z0-9_-]{1,64}$")
DEFAULT_MAX_PACKETS = 100
HARD_MAX_PACKETS = 500
MAX_CONTEXT_LINES = 50
MAX_DURATION_SEC = 60.0


def _validate_capture_id(capture_id: str) -> str:
    if not CAPTURE_ID_RE.match(capture_id):
        raise ValueError(
            f"Invalid capture_id '{capture_id}'. "
            "Must match ^[a-zA-Z0-9_-]{1,64}$ (no path traversal allowed)."
        )
    return capture_id


def _parse_phase_list(phases: list[str] | None) -> set[Phase] | None:
    if not phases:
        return None
    lookup = {p.value.lower(): p for p in Phase}
    out: set[Phase] = set()
    for raw in phases:
        tok = raw.strip().lower()
        if not tok:
            continue
        matched = lookup.get(tok)
        if matched is None:
            valid = ", ".join(p.value for p in Phase)
            raise ValueError(f"Unknown phase '{raw}'. Valid phases: {valid}")
        out.add(matched)
    return out or None


class UscapMcpService:
    """Core service backing the 6 uscap MCP tools with strict single-active-session guard."""

    def __init__(
        self,
        *,
        storage_dir: Path = Path("/tmp"),
        device_scanner: Callable[[], list[StorageDevice]] = scan_storage_devices,
        session_factory: Callable[[CaptureConfig], CaptureSession] = CaptureSession,
    ) -> None:
        self.storage_dir = storage_dir
        self._scanner = device_scanner
        self._session_factory = session_factory
        self._lock = threading.Lock()
        self._active_id: str | None = None
        self._active_session: CaptureSession | None = None
        self._active_path: Path | None = None

    def shutdown(self) -> None:
        with self._lock:
            sess = self._active_session
            self._active_session = None
            self._active_id = None
            self._active_path = None
        if sess is not None:
            try:
                sess.stop()
            except Exception:
                pass

    def _jsonl_path_for(self, capture_id: str) -> Path:
        cid = _validate_capture_id(capture_id)
        return self.storage_dir / f"uscap_{cid}.jsonl"

    def list_storage_devices(self) -> dict[str, Any]:
        devices = self._scanner()
        return {
            "count": len(devices),
            "devices": [d.to_dict() for d in devices],
        }

    def start_capture(
        self,
        dev: str,
        snaplen: int = 64,
        phases: list[str] | None = None,
    ) -> dict[str, Any]:
        if not dev or not dev.strip():
            raise ValueError("Parameter 'dev' is required (e.g. '1.12', '/dev/sda', 'VID:PID').")
        phase_set = _parse_phase_list(phases)
        capture_id = f"cap_{uuid.uuid4().hex[:8]}"
        jsonl_path = self._jsonl_path_for(capture_id)

        with self._lock:
            if self._active_session is not None and self._active_id is not None:
                raise ValueError(
                    f"Another capture session is already active: '{self._active_id}'. "
                    "Call stop_capture(capture_id) first."
                )

            cfg = CaptureConfig(
                dev=dev.strip(),
                phases=phase_set,
                snaplen=max(0, int(snaplen)),
                jsonl_path=jsonl_path,
            )
            session = self._session_factory(cfg)
            session.start()
            self._active_id = capture_id
            self._active_session = session
            self._active_path = jsonl_path
            target_dev = session.target_device

        target_info: dict[str, Any] = {"dev": dev.strip()}
        if target_dev is not None:
            target_info.update(
                {
                    "dev_id": target_dev.dev_id,
                    "bus": target_dev.bus,
                    "addr": target_dev.addr,
                    "protocol": target_dev.protocol,
                    "vid_pid": target_dev.vid_pid,
                }
            )
        return {
            "capture_id": capture_id,
            "jsonl_path": str(jsonl_path),
            "target": target_info,
            "snaplen": max(0, int(snaplen)),
            "status": "running",
        }

    def stop_capture(self, capture_id: str) -> dict[str, Any]:
        cid = _validate_capture_id(capture_id)
        with self._lock:
            if self._active_id != cid or self._active_session is None:
                raise ValueError(
                    f"No active capture session with capture_id '{cid}'."
                )
            session = self._active_session
            jsonl_path = self._active_path or self._jsonl_path_for(cid)
            self._active_id = None
            self._active_session = None
            self._active_path = None

        stats = session.stop()
        return {
            "capture_id": cid,
            "jsonl_path": str(jsonl_path),
            "status": "stopped",
            "duration_ms": stats.duration_ms,
            "total_packets": stats.total_packets,
            "error_count": stats.error_count,
            "dropped_packets": stats.dropped_packets,
            "phase_counts": stats.phase_counts,
            "error_preview": stats.error_preview,
            "stopped_by_pnp_remove": stats.stopped_by_pnp_remove,
        }

    def capture_traffic(
        self,
        dev: str,
        duration: float = 5.0,
        snaplen: int = 64,
        phases: list[str] | None = None,
    ) -> dict[str, Any]:
        if duration <= 0 or duration > MAX_DURATION_SEC:
            raise ValueError(
                f"Invalid duration {duration}. Must be > 0 and <= {MAX_DURATION_SEC} seconds."
            )
        started = self.start_capture(dev=dev, snaplen=snaplen, phases=phases)
        cid = started["capture_id"]
        try:
            time.sleep(duration)
        finally:
            summary = self.stop_capture(cid)
        return summary

    def query_packets(
        self,
        capture_id: str,
        phases: list[str] | None = None,
        only_errors: bool = False,
        search: str | None = None,
        context_lines: int = 5,
        max_packets: int = DEFAULT_MAX_PACKETS,
        offset: int = 0,
    ) -> dict[str, Any]:
        cid = _validate_capture_id(capture_id)
        jsonl_path = self._jsonl_path_for(cid)
        if not jsonl_path.is_file():
            raise ValueError(f"Capture trace for '{cid}' not found.")

        phase_filter = {p.value for p in (_parse_phase_list(phases) or set())} or None
        needle = search.strip().lower() if search and search.strip() else None
        ctx = max(0, min(int(context_lines), MAX_CONTEXT_LINES))
        limit = max(1, min(int(max_packets), HARD_MAX_PACKETS))
        start_offset = max(0, int(offset))

        # Single-pass streaming with bounded pre-context window: skips json.loads() on
        # lines ruled out by fast raw-text pre-checks and keeps only matched ± context in RAM.
        pre_buf: deque[tuple[int, str]] = deque(maxlen=ctx)
        kept: dict[int, dict[str, Any]] = {}
        matched_indices: set[int] = set()
        post_remaining = 0
        line_idx = 0

        with open(jsonl_path, encoding="utf-8") as fh:
            for raw_line in fh:
                line = raw_line.strip()
                if not line:
                    continue
                idx = line_idx
                line_idx += 1

                # Fast lossless pre-checks before paying json.loads() cost
                might_match = True
                if only_errors and "true" not in line:
                    might_match = False
                elif phase_filter is not None and not any(p in line for p in phase_filter):
                    might_match = False

                is_match = False
                obj: dict[str, Any] | None = None
                if might_match:
                    obj = json.loads(line)
                    is_match = True
                    if only_errors and not obj.get("is_error", False):
                        is_match = False
                    elif phase_filter is not None and obj.get("phase") not in phase_filter:
                        is_match = False
                    elif needle is not None:
                        haystack = f"{obj.get('desc', '')} {obj.get('raw_hex', '')}".lower()
                        if needle not in haystack:
                            is_match = False

                if is_match:
                    assert obj is not None
                    matched_indices.add(idx)
                    # Materialize pre-context lines around this match
                    for prev_idx, prev_raw in pre_buf:
                        if prev_idx not in kept:
                            kept[prev_idx] = json.loads(prev_raw)
                    kept[idx] = obj
                    post_remaining = ctx
                elif post_remaining > 0:
                    if idx not in kept:
                        kept[idx] = obj if obj is not None else json.loads(line)
                    post_remaining -= 1

                if ctx > 0:
                    pre_buf.append((idx, line))

        ordered = sorted(kept)
        page_indices = ordered[start_offset : start_offset + limit]
        page_packets = [
            {**kept[i], "matched": i in matched_indices}
            for i in page_indices
        ]

        return {
            "capture_id": cid,
            "total_matched_hits": len(matched_indices),
            "total_with_context": len(ordered),
            "offset": start_offset,
            "returned": len(page_packets),
            "has_more": (start_offset + len(page_packets)) < len(ordered),
            "packets": page_packets,
        }

    def analyze_scsi_cdb(self, hex_str: str, hint: str | None = None) -> dict[str, Any]:
        norm_hint = hint.strip().lower() if hint else None
        raw_hex = ""
        if norm_hint == "errno":
            code = int(hex_str.strip(), 0)
            info = decode_usb_errno(code)
        else:
            raw_bytes = parse_hex_bytes(hex_str)
            raw_hex = raw_bytes.hex(" ")
            info = auto_decode(raw_bytes, hint=norm_hint)
        return {
            "kind": info.kind,
            "summary": info.summary,
            "is_error": info.is_error,
            "tag": info.tag,
            "raw_hex": raw_hex,
            "details": info.details,
        }


def build_mcp_server(service: UscapMcpService | None = None) -> MCPServer:
    """Create and wire the MCPServer instance exposing all 6 uscap tools."""
    svc = service or UscapMcpService()
    atexit.register(svc.shutdown)
    server = MCPServer("uscap")

    @server.tool()
    def list_storage_devices() -> dict[str, Any]:
        """List connected USB Mass Storage devices (Bus.Addr, VID:PID, BOT/UASP, sdX, sgX)."""
        return svc.list_storage_devices()

    @server.tool()
    def start_capture(
        dev: str,
        snaplen: int = 64,
        phases: list[str] | None = None,
    ) -> dict[str, Any]:
        """Start a non-blocking dual-layer USB+SCSI capture for a target device (0600 JSONL)."""
        return svc.start_capture(dev=dev, snaplen=snaplen, phases=phases)

    @server.tool()
    def stop_capture(capture_id: str) -> dict[str, Any]:
        """Stop the active capture session and return compact summary statistics."""
        return svc.stop_capture(capture_id=capture_id)

    @server.tool()
    def capture_traffic(
        dev: str,
        duration: float = 5.0,
        snaplen: int = 64,
        phases: list[str] | None = None,
    ) -> dict[str, Any]:
        """Run a timed dual-layer capture for a target device and return compact statistics."""
        return svc.capture_traffic(dev=dev, duration=duration, snaplen=snaplen, phases=phases)

    @server.tool()
    def query_packets(
        capture_id: str,
        phases: list[str] | None = None,
        only_errors: bool = False,
        search: str | None = None,
        context_lines: int = 5,
        max_packets: int = DEFAULT_MAX_PACKETS,
        offset: int = 0,
    ) -> dict[str, Any]:
        """Query captured packets with pagination, error/phase/search filtering, and context."""
        return svc.query_packets(
            capture_id=capture_id,
            phases=phases,
            only_errors=only_errors,
            search=search,
            context_lines=context_lines,
            max_packets=max_packets,
            offset=offset,
        )

    @server.tool()
    def analyze_scsi_cdb(hex_str: str, hint: str | None = None) -> dict[str, Any]:
        """Decode SCSI CDB, Sense, BOT CBW/CSW, UASP IU, EP0 Setup, or USB errno offline."""
        return svc.analyze_scsi_cdb(hex_str=hex_str, hint=hint)

    return server


def run_mcp_server() -> None:
    """Start the uscap MCP server over stdio transport."""
    server = build_mcp_server()
    server.run(transport="stdio")
