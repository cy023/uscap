# `uscap` System Architecture

## 1. Layered Pipeline Overview

```text
+-------------------------------------------------------------------------+
|                         Entrypoints Layer                               |
|   [ CLI (typer/rich) ]    [ TUI (textual) ]    [ MCP Server (FastMCP) ] |
+------------+----------------------+----------------------+--------------+
             |                      |                      |
             v                      v                      v
+-------------------------------------------------------------------------+
|                       Core Processing Engine                            |
|  1. Clock Calibration, Monotonic Merger & Delta Calculator (ts/rel/dt)  |
|  2. Protocol Decoder (CDB / Sense / USB errno / BOT CBW-CSW / UASP IU)  |
|  3. Bounded Ring Buffer & JSONL Spillover (/tmp/uscap_<id>.jsonl)       |
+--------------------------^------------------^----------------^----------+
                           |                  |                |
           +---------------+---+  +-----------+-----------+  +-+-------------+
           | USB Capture Worker|  | SCSI Capture Worker   |  | PNP Worker    |
           | /dev/usbmon<N>    |  | /sys/kernel/tracing/  |  | AF_NETLINK    |
           | (Binary ioctl)    |  | instances/uscap/      |  | KOBJECT_UEVENT|
           +-------------------+  +-----------------------+  +---------------+
```

`uscap` separates capture, normalization, and presentation into three layers so **CLI**, **TUI**, and **MCP Server** share one deterministic processing core:

1. **Entrypoints Layer**
   - **CLI (`cli.py`)**: `list`, `cap`, `decode`, `tui`, and `mcp` subcommands for scripts, pipelines, and quick inspection.
   - **TUI (`tui.py`)**: `textual` interactive monitor with required device selector, live Phase toggles, batched rendering, error highlighting, Hex/ASCII inspection, and `.jsonl`/`.txt` export (`0600`).
   - **MCP Server (`mcp_server.py`)**: FastMCP tools (`list_storage_devices`, `start_capture`, `stop_capture`, `capture_traffic`, `query_packets` with `search`/`max_packets`/`offset`, `analyze_scsi_cdb`) with `0600` `/tmp` JSONL spillover, single-active-session lock, and pagination.
2. **Core Processing Engine**
   - **Monotonic Merger & Delta Calculator**: Calibrates `usbmon` `CLOCK_REALTIME` onto `CLOCK_MONOTONIC` microseconds via paired `clock_gettime` sampling, resolves short cross-thread arrival jitter (`25 ms` reordering window with monotonic high-water guard), and computes `rel_us` and `delta_us`.
   - **Protocol Decoder (`parser.py`)**: Decodes SCSI CDBs, Sense Key/ASC/ASCQ (Fixed, Descriptor, and `ftrace` 3-tuple), negative USB `errno` codes (with Bus Hound/USB spec meaning), EP0 Setup requests, BOT `CBW`/`CSW` signatures, and UASP Information Units (big-endian `tag`).
   - **Buffer & Spillover Manager**: Keeps an in-memory bounded ring buffer for live views and writes full capture sessions (`0600`) to `/tmp/uscap_<id>.jsonl` for MCP queries or export.
3. **Kernel Capture Workers (`capture.py` & `device.py`)**
   - **Strict Dual-Layer Policy**: Target `dev` is mandatory (no All-Bus capture); both `usbmon` and `ftrace` must open cleanly (fail-fast) under a single-process `fcntl.flock`, flushing `instances/uscap/trace` and toggling `tracing_on` `1/0` across capture lifetime.
   - **USB Worker**: Reads binary `/dev/usbmon<N>` events, merges URB Submit (`S`) + Complete (`C`) into Bus Hound-style single rows (with `urb_latency_us` in `details` and orphan `S` flushed as `pending` on stop), enforces `snaplen` payload truncation while preserving headers (including BOT `REQUEST SENSE` payloads and UASP IUs), and tracks BOT transaction state.
   - **SCSI Worker**: Reads isolated `tracefs` instance `/sys/kernel/tracing/instances/uscap/trace_pipe` (`scsi_dispatch_cmd_{start,done,error,timeout}`, `scsi_eh_wakeup`), filters exact `host:channel:id:lun` on multi-LUN selectors, and maps devices via `/sys` (`VID:PID`, `Bus.Dev`, `port_path`, `usb_speed`, `sdX`, `sgX`, BOT vs. UASP).
   - **PNP Worker**: Listens on stdlib `AF_NETLINK` (`NETLINK_KOBJECT_UEVENT`) for target USB/SCSI/block `add`/`remove`/`bind`/`unbind` events (`PNP`), gracefully stopping the session upon target `PNP remove`.

---

## 2. Dual-Layer Correlation Semantics

* **USB Layer (`usbmon`)**: Captures URB-level transfers and bus/status events (`CTL`, `IN`, `OUT`, `ISOC`, `USTS`, `SPSTS`, `RESET`).
  * Under **BOT (Bulk-Only Transport 1.0)**, every command executes sequentially as a 31-byte Bulk-OUT `USBC` (`CBW`) → optional Bulk Data stage (which may STALL with `USTS -32 EPIPE`, followed by EP0 `CLEAR_FEATURE(ENDPOINT_HALT)`) → 13-byte Bulk-IN `USBS` (`CSW`). When `bCSWStatus == 0x01 (Command Failed)`, Linux `usb-storage` automatically issues a follow-up `REQUEST SENSE` BOT transaction to fetch raw Sense bytes before completing the original SCSI command; `bCSWStatus == 0x02 (Phase Error)` triggers `BULK_ONLY_MASS_STORAGE_RESET` (`RESET`).
  * Under **UASP (USB Attached SCSI)**, 4 dedicated pipes (Command, Status, Data-In, Data-Out) and USB 3.x streams carry concurrent tagged Information Units (big-endian 16-bit `tag`): `Command IU (0x01)`, `Sense IU (0x03)` (`status == 0x00, sense_len == 0` is normal `GOOD` completion; non-zero carries inline Sense data), `Response IU (0x04)`, and `Task Management IU (0x05)`.
* **SCSI Layer (`ftrace`)**: Captures SCSI command dispatch, completion (including normalized `sense=(key/asc/ascq)` on Linux 7.0+), timeout, error, and error-handler wakeup events (`CDB`, `SCSI`, `SENSE`, `SSTS`, `RESET`, `ok`).
* **Timeline Alignment**: `ftrace` runs on `CLOCK_MONOTONIC` (`trace_clock=mono` in `/sys/kernel/tracing/instances/uscap`). Because Linux `usbmon` binary timestamps originate from `ktime_get_real_ts64()` (`CLOCK_REALTIME`), `capture.py` performs paired `CLOCK_MONOTONIC`/`CLOCK_REALTIME` sandwich calibration (re-anchored if NTP steps > `500 µs`) to map `usbmon` timestamps onto `CLOCK_MONOTONIC`. A short reordering window (`25 ms`) with a monotonic high-water guard sorts cross-thread arrivals before calculating non-negative `rel_us` and `delta_us`.

---

## 3. Data Model Contract (`UnifiedPacket`)

| Field | Type | Description |
| :--- | :--- | :--- |
| `seq` | `int` | Monotonic sequence number within the capture session. |
| `ts_us` | `int` | Raw `CLOCK_MONOTONIC` timestamp in microseconds. |
| `rel_us` | `float` | Microseconds elapsed since the first packet in the session (`0.000` baseline). |
| `delta_us` | `float` | Microseconds elapsed since the previous emitted packet. |
| `layer` | `"USB" \| "SCSI" \| "SYS"` | Protocol source layer. |
| `dev` | `str` | `Bus.Addr` (e.g., `1.12`) for USB events or `Host:Lun` / mapped device ID for SCSI events. |
| `ep` | `str \| None` | Endpoint address and direction (e.g., `EP1 IN`, `EP2 OUT`) for USB packets. |
| `tag` | `int \| None` | UASP stream/tag ID or decoded BOT `dCBWTag` when present. |
| `phase` | `Phase` | `CTL`, `IN`, `OUT`, `ISOC`, `USTS`, `RESET`, `CDB`, `SCSI`, `SENSE`, `SSTS`, `SPSTS`, `ok`, `ERRNO`, or `PNP`. |
| `raw_hex` | `str` | Space-separated hex bytes (`snaplen` truncates bulk data payloads only; headers stay intact). |
| `full_len` | `int` | Original byte length before `snaplen` truncation. |
| `desc` | `str` | Decoded command/status/sense summary or ASCII preview. |
| `details` | `dict[str, str]` | Key-value field breakdown for the TUI inspector and MCP queries. |
| `is_error` | `bool` | `True` for non-zero `USTS`, `SCSI != 0x00`, `SENSE`, `RESET`, or `ERRNO` events. |