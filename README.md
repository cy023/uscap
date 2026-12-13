# `uscap`

**English** | [繁體中文](README.zh-TW.md)

> **Dual-Layer Packet Capture & Protocol Analyzer for USB Mass Storage on Linux** — correlating **USB transport events (`usbmon`)** and **SCSI command/status traces (`ftrace`)** onto a unified monotonic timeline, with **CLI**, **TUI**, and **MCP Server** interfaces.

`uscap` uses native Linux kernel tracing facilities (`usbmon` and `ftrace`) to capture both USB-layer and SCSI-layer events in real time without writing custom kernel modules or dealing with driver signing. Events are aligned via `CLOCK_MONOTONIC` and formatted for human inspection, automated pipelines, and AI coding agents.

> Further reading: [System Architecture](docs/ARCH.md) · [Design Philosophy](docs/DESIGN-PHILOSOPHY.md) · [USB Mass Storage Learning Guide](docs/LEARN-USB-MSC.md) · [Hardware Validation Checklist](docs/HARDWARE-VALIDATION.md)

---

## Key Features

* **USB + SCSI Dual-Layer Correlation**: Aligns SCSI commands (`CDB`, `SCSI` status, `SENSE` Key/ASC/ASCQ, `ok`) with underlying USB transfers (`CTL`, `IN`, `OUT`, `ISOC`, `USTS`, `RESET`) on a single microsecond timeline, supporting both BOT and UASP identifiers.
* **Single Core, Three Interfaces**:
  * **CLI**: Scriptable subcommands (`list`, `cap`, `decode`) for automation pipelines and quick hex decoding.
  * **TUI**: Interactive terminal interface built with `textual`, featuring live Phase toggles, error highlighting, Hex + ASCII dump inspection, and export.
  * **MCP Server**: Context-window-friendly FastMCP tools that save full captures to `/tmp` and let AI agents query summaries, errors, and surrounding packet context.
* **Controlled Payload Capture & Output**: Configurable `snaplen` truncation (defaulting to 64 bytes of data payload while preserving full CDB and Sense headers), aligned table output, and structured JSONL export.

---

## Supported Phases

| Layer | Source | Phases | Details |
| :--- | :--- | :--- | :--- |
| **USB** | `usbmon` (`/dev/usbmon<N>`) | `CTL`, `IN`, `OUT`, `ISOC`, `USTS`, `RESET` | Control setup, Bulk/Isoch transfers, negative USB `errno` translation, port resets, and endpoint/pipe metadata |
| **SCSI** | `ftrace` (`events/scsi/*`) | `CDB`, `SCSI`, `SENSE`, `SSTS`, `SPSTS`, `ok` | Full CDB hex, SCSI status, auto-sense decoding (Key/ASC/ASCQ), host/driver status, and normal completion |
| **System** | `errno` / `netlink` | `ERRNO` (Linux equiv. of `NTSTATUS`), `PNP` | System-level error mapping and device disconnect / re-enumeration events (`AF_NETLINK` uevent) |

---

## Project Structure

```text
uscap/
├── pyproject.toml              # Project metadata, dependencies, and uscap entrypoint
├── README.md                   # English documentation
├── README.zh-TW.md             # Traditional Chinese documentation
├── docs/                       # Architecture, design philosophy, learning guide, and hardware checklist
├── spec/                       # Approved V1 capability map and per-module specs
├── scripts/
│   └── setup_env.sh            # Loads usbmon, sets isolated tracefs (mono), configures permissions
├── .vscode/
│   └── tasks.json              # VS Code tasks for launching TUI / listing devices
└── src/
    └── uscap/
        ├── __init__.py
        ├── models.py           # UnifiedPacket, Phase enums, and device mapping models
        ├── device.py           # /sys device tree scanner (VID:PID <-> Bus.Dev <-> sdX/sgX)
        ├── capture.py          # Dual-layer reader for usbmon (binary) + ftrace + netlink
        ├── parser.py           # SCSI CDB / Sense / USB errno / BOT / UASP decoders
        ├── formatter.py        # Aligned table formatter and JSONL serializer
        ├── cli.py              # CLI commands (list, cap, decode, tui, mcp)
        ├── tui.py              # Textual interactive TUI implementation
        └── mcp_server.py       # FastMCP / MCPServer tool definitions
```

---

## Setup & Installation

### System Requirements & Environment Compatibility

* **Supported**: 64-bit Linux (`x86_64` / `aarch64`) with Python `3.10+`, `usbmon` (`CONFIG_USB_MON`), `tracefs` (`/sys/kernel/tracing`), and SCSI tracepoints (`events/scsi/*`).
* **WSL 2 (Limited)**: Only works if your WSL 2 kernel enables `CONFIG_USB_MON` (e.g., official `linux-msft-wsl-6.18.y`; older `6.6.y` disables `CONFIG_USB_MON` by default) and devices are attached via `usbipd-win`. Timings include USB/IP jitter and UASP support is limited — prefer native Linux for protocol debugging.
* **Not Supported**: 32-bit / big-endian Linux, WSL 1, native Windows, and macOS (live capture depends on 64-bit Linux `usbmon` ABI and `tracefs`).

### 1. Kernel Tracing & Permissions

Run `scripts/setup_env.sh` to load `usbmon`, create an isolated `tracefs` instance (`/sys/kernel/tracing/instances/uscap`) on `mono` clock with `buffer_percent=0`, enable SCSI tracepoints, and grant non-root `uscap` group access to that instance and `/dev/usbmon*`:

```bash
sudo ./scripts/setup_env.sh --user "$USER"
newgrp uscap                        # Apply group membership immediately (or re-login)
./scripts/setup_env.sh --status     # Verify all checks show [OK]
```

> **Reboot note**: `/sys/kernel/tracing/instances/uscap` lives on virtual `tracefs` and is cleared on reboot (no systemd service is installed). Re-run `sudo ./scripts/setup_env.sh` after a reboot when needed, or run `sudo ./scripts/setup_env.sh --teardown` to remove the instance.

### 2. Install & Run on Any Linux Machine

**Option A — Standard Python `venv` or `uv` (from cloned repo):**

```bash
# With standard Python venv + pip
python3 -m venv .venv && .venv/bin/pip install -e ".[dev]"

# Or with uv
uv venv && uv pip install -e ".[dev]"
```

**Option B — Global CLI install (`uv tool` / `pipx`):**

```bash
uv tool install /path/to/uscap
# or
pipx install /path/to/uscap
```

**Option C — Offline / Air-Gapped Linux Test Machine:**

```bash
# On a machine with internet access:
pip download -d wheelhouse .

# Copy wheelhouse/ and scripts/setup_env.sh to the target Linux machine, then:
python3 -m venv .venv
.venv/bin/pip install --no-index --find-links=wheelhouse uscap
```

### 3. Quick Hardware Verification

```bash
# 1. Identify target USB Mass Storage device (Bus.Dev and /dev/sgX)
.venv/bin/uscap list

# 2. Launch interactive TUI (or CLI: .venv/bin/uscap cap --dev <Bus.Dev> --wide)
.venv/bin/uscap tui --dev <Bus.Dev>

# 3. Optional (second terminal): trigger safe read-only CHECK CONDITION + SENSE
sudo .venv/bin/python tests/hardware/sg_fault_inject.py --sg /dev/sgX --mode invalid-cdb --confirm
```

---

## Usage

### CLI Mode

```bash
# List connected USB Mass Storage devices and mapped sdX / sgX nodes
uscap list

# Capture live dual-layer traffic for a target device (table format)
uscap cap --dev 1.12 --phases CDB,IN,OUT,SENSE,USTS --format table

# Capture and export structured JSONL
uscap cap --dev 1.12 --format jsonl --output /tmp/cap_1_12.jsonl

# Decode a single CDB or Sense hex string
uscap decode "12 00 00 00 24 00"
uscap decode "70 00 02 00 00 00 00 0a 00 00 00 00 3a 00"
```

### TUI Mode

Launch the interactive terminal monitor (supports mouse clicks and keyboard shortcuts over SSH or VS Code Terminal):

```bash
uscap tui
uscap tui --dev 1.12
uscap tui --open /tmp/uscap_cap_a1b2c3d4.jsonl   # Offline replay (no root required)
```

* **Compact 1-Line Control & Filter Bars**: Mandatory device selector dropdown (no All-Bus noise), `Start / Stop` (`s`), `Clear` (`c`), `Export` (`.jsonl` via `x` & aligned `.txt` via `t`, `0600`), Layer toggle (`ALL`/`USB`/`SCSI` via `l`), numeric-key Phase toggles (`1`–`9`, `0`, `a`), errors-only (`e`), and hidden live search (`/` / `Esc`).
* **Packet Table & Collapsible Inspector**: 9 columns including `Tag` and auto-scaled `Time`/`Delta` (`u` toggles raw `us`), next/prev error jump (`n`/`N`) preserving context, red error highlighting, collapsible Hex+ASCII + structured decoded Inspector (`i`), and clipboard Hex copy (`y`).

### MCP Server Mode

Start the FastMCP server for AI coding agents:

```bash
uscap mcp
```

Exposed MCP tools:

1. `list_storage_devices()` — Returns connected storage devices and `Bus.Dev` / `sdX` / `sgX` mappings.
2. `start_capture(dev, snaplen = 64, phases)` / `stop_capture(capture_id)` — Non-blocking single-active background capture session for a target device, writing full packets (`0600`) to `/tmp/uscap_<id>.jsonl` and returning a compact summary on stop.
3. `capture_traffic(dev, duration = 5.0, snaplen = 64, phases)` — Convenience timed capture for a target device returning the same compact summary.
4. `query_packets(capture_id, phases, only_errors, search, context_lines = 5, max_packets = 100, offset = 0)` — Paginated retrieval of matching/error packets (with optional substring search) and surrounding context lines.
5. `analyze_scsi_cdb(hex_str, hint)` — Decodes raw CDB, Sense, BOT CBW/CSW, UASP IU, or USB `errno` into human-readable definitions.

---

## Sample Output

```text
Device  Phase  Data                                              Description       Time(us)  Delta(us)
------  -----  ------------------------------------------------  ----------------  --------  ---------
  1.12  CTL    80 06 00 01  00 00 12 00                          GET DESCRIPTOR       0.000      0.000
  1.12  IN     12 01 00 02  00 00 00 40  fe 13 00 52 ...        ........           124.510    124.510
  2:0   CDB    12 00 00 00  24 00                                INQUIRY            450.112    325.602
  2:0   IN     00 80 06 02  1f 00 00 00  50 68 69 73 ...        ....Phis...        580.904    130.792
  2:0   ok     00                                                GOOD               581.020      0.116
  2:0   CDB    28 00 00 00  00 00 00 00  08 00                  READ(10)          1020.300    439.280
  2:0   SCSI   02                                                CHECK CONDITION   1240.115    219.815
  2:0   SENSE  70 00 02 00  00 00 00 0a  00 00 00 00  3a 00 ...  MEDIUM NOT PRES.  1240.400      0.285
```

---

## Contributors

* **[@cy023](https://github.com/cy023)** — Author & Maintainer
* **Antigravity (Google DeepMind)** — AI Co-Developer (architecture refinement, implementation, test suite, and documentation)

