# AGENTS.md — `uscap` Engineering & Collaboration Guide

## Project Identity
- **Name**: `uscap` (USB + SCSI Capture)
- **Purpose**: Dual-layer USB Mass Storage packet capture and protocol analyzer on Linux, correlating USB transport (`usbmon`) and SCSI command/status traces (`ftrace`) onto a unified `CLOCK_MONOTONIC` timeline across **CLI**, **TUI**, and **MCP Server** interfaces.
- **Tech Stack**: Python 3.10+, `uv`, `typer`, `rich`, `textual`, `mcp` (FastMCP).

## Architectural Invariants (DO NOT VIOLATE)
1. **Single Source of Truth (`models.py`)**:
   - Freeze `UnifiedPacket`, `Phase`, and `StorageDevice` in `src/uscap/models.py` first.
   - All entrypoints (`cli.py`, `tui.py`, `mcp_server.py`) MUST consume `UnifiedPacket` streams/buffers from `core` (`capture.py` + `parser.py`)—never parse raw `usbmon` or `ftrace` strings inside UI or MCP layers.
2. **Timestamp Alignment**:
   - Always normalize events onto `CLOCK_MONOTONIC` (`trace_clock=mono` inside isolated `tracefs` instance `/sys/kernel/tracing/instances/uscap` for `ftrace`; paired `CLOCK_REALTIME ↔ CLOCK_MONOTONIC` sandwich calibration for `usbmon` binary `ts_sec`/`ts_usec`).
   - Compute raw monotonic timestamp (`ts_us`), relative timeline offset (`rel_us`), and inter-packet delta (`delta_us`).
3. **Header Preservation over Payload**:
   - `snaplen` (CLI/TUI default `None` = full payload with `128 MB` byte-budget ring buffer and `8 MB` usbmon ring; MCP default `64` bytes to protect LLM context) applies ONLY to bulk/isoc data payloads (`IN`/`OUT`/`ISOC` data stages).
   - Never truncate SCSI `CDB`, `SENSE` buffers (including BOT `REQUEST SENSE` data-IN payloads), `CTL` setup packets, BOT `CBW` (31B) / `CSW` (13B) headers, or UASP Command/Sense/Response/Task-Mgmt IUs.
4. **LLM Context Window Protection (`mcp_server.py`)**:
   - `start_capture`/`stop_capture` and `capture_traffic` MUST require a target `dev` (no all-bus capture), enforce single active capture via `flock`, write full JSONL traces to `/tmp/uscap_<id>.jsonl` with `0600` permissions, and return only compact statistics.
   - `query_packets` MUST enforce `max_packets` (default `100`, hard cap `500`) and `offset` pagination, support optional `search`, and validate `capture_id`.
5. **TUI Non-Blocking Rendering (`tui.py`)**:
   - Never call `DataTable.add_row()` per packet during high-throughput I/O. Batch-flush incoming packets every `50–100 ms` from a bounded ring buffer.
6. **Strict Dual-Layer & Single-Consumer Capture (`capture.py`)**:
   - Capturing requires an explicit target `dev` and BOTH `/dev/usbmon<N>` and `/sys/kernel/tracing/instances/uscap/trace_pipe` (fail-fast if either is unavailable; no single-layer partial mode).
   - Acquire `fcntl.flock` (`/tmp/uscap_ftrace.lock`), clear `instances/uscap/trace` and set `tracing_on=1` on `start()`, and set `tracing_on=0` on `stop()`; gracefully stop on target `PNP remove`.

## Directory Layout
- `spec/`: Approved V1 capability map (`capability-map.md`) and per-module specs (`SPEC-*.md`).
- `scripts/setup_env.sh`: Standalone bash fallback for kernel tracing setup (packaged entrypoint is `uscap setup` in `src/uscap/setup_env.py`).
- `src/uscap/setup_env.py`: Packaged `uscap setup` (`--status`, `--teardown`, opt-in `--persist`) and root auto-bootstrap helper.
- `src/uscap/models.py`: Core data contracts (`UnifiedPacket`, `Phase`, `StorageDevice`).
- `src/uscap/device.py`: `/sys/bus/usb/devices` & `/sys/class/scsi_generic` topology mapper.
- `src/uscap/capture.py`: Async/threaded dual-layer reader (`/dev/usbmon<N>` binary ioctl + `trace_pipe`).
- `src/uscap/parser.py`: SCSI CDB, Sense Key/ASC/ASCQ, USB `errno`, BOT `CBW`/`CSW`, and UASP tag decoder.
- `src/uscap/formatter.py`: Bus Hound-inspired aligned table formatter (with `Δt`) and JSONL serializer.
- `src/uscap/cli.py`: `uscap list | cap | decode | tui | mcp | setup`.
- `src/uscap/tui.py`: Textual interactive monitor.
- `src/uscap/mcp_server.py`: FastMCP server tools.
- `tests/`: Unit tests (mock binary `usbmon` & `ftrace` fixtures) + `SG_IO` fault-injection test script.

## Coding Conventions & Verification
- Run unit tests via `.venv/bin/pytest` (or `uv run pytest`); every parser rule (CDB, Sense, `USTS`, `CBW`/`CSW`, UASP IU) must have fixture-based tests.
- Prefer explicit `ctypes` / `struct` definitions for `usbmon` binary packets (`usbmon_packet`) rather than fragile text parsing of `/sys/kernel/debug/usb/usbmon/<N>u`.
- When modifying `models.py`, update `formatter.py`, `tui.py`, `mcp_server.py`, and tests in the same commit.

## Git & Documentation Version Control
General rules (drafts, history rewrite, anti-drift, bilingual README, attribution, pre-commit, real-world data) live in the global `AGENTS.md`. Project-specific details:

- **Draft paths to keep ignored**: `tasks/`, `docs/PLAN.md`, `.norn/`, `.agents/`, `.archify/`.
- **Commit scopes**: `foundation`, `codec`, `capture`, `tui`, `mcp`, `docs`. AI-assisted commits carry `Co-authored-by: Antigravity <antigravity@google.com>`.
- **Constants to keep in sync across `README*.md`, `docs/`, `spec/`, `src/`**: `reorder_window_ms` `25 ms`, TUI flush `75 ms`, `snaplen` CLI/TUI `None` (full) / MCP `64`, byte budget `128 MB`, TUI Inspector preview `4096 B`, `max_packets` `100`/`500`, NTP step `500 µs`, TUI row cap `5000`. Behavior changes also update the matching `spec/SPEC-*.md` and its version.
- **Pre-commit commands**: `.venv/bin/pytest tests/unit/` and `.venv/bin/ruff check src/ tests/`; scan tracked files for `/home/`, `cy023`, device serials, and API keys.
- **Real captures**: never commit `*.jsonl` or `uscap_*.txt`; `docs/HARDWARE-VALIDATION.md` and examples use placeholder IDs only (e.g. `125f:dc1a`).
