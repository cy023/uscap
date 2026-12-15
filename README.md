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
* **Full Payload Capture with Memory Guardrails**: CLI and TUI capture full Bulk/Isoc data payloads by default (backed by an 8 MB `usbmon` ring and a 128 MB byte-budget ring buffer, with optional `--snaplen N` truncation that always preserves CDB and Sense headers); MCP defaults to `snaplen=64` to protect LLM context windows.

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
        ├── setup_env.py        # Built-in kernel tracing & permission setup (`uscap setup`)
        ├── cli.py              # CLI commands (list, cap, decode, tui, mcp, setup)
        ├── tui.py              # Textual interactive TUI implementation
        └── mcp_server.py       # FastMCP / MCPServer tool definitions
```

---

## Setup & Installation

### Quick Install (Daily Use — Non-Root, Survives Reboots)

No `git clone` required. Install directly from GitHub with [`uv`](https://docs.astral.sh/uv/) or `pipx`, then run the built-in setup once:

```bash
uv tool install git+https://github.com/cy023/uscap.git   # or: pipx install git+https://github.com/cy023/uscap.git
sudo "$(command -v uscap)" setup --persist               # omit --persist to skip systemd boot persistence
newgrp uscap                                             # apply group immediately (or re-login)
```

Verify everything is ready, then start capturing:

```bash
uscap setup --status    # confirm all checks show [OK]
uscap list              # find target Bus.Dev / /dev/sgX
uscap tui               # launch interactive TUI
```

### Zero-Setup One-Off Capture (Temporary Lab Machine)

When running directly as `root`, `uscap` automatically loads `usbmon` and initializes the isolated `tracefs` instance (`/sys/kernel/tracing/instances/uscap`) without creating groups, udev rules, or systemd services:

```bash
uv tool install git+https://github.com/cy023/uscap.git
sudo "$(command -v uscap)" tui
```

### Diagnostics, Teardown & Advanced Deployment

```bash
uscap setup --status                          # read-only environment check (no root required)
sudo "$(command -v uscap)" setup --teardown   # remove tracefs instance & boot persistence unit
```

<details>
<summary><strong>System Requirements &amp; WSL 2 Compatibility</strong></summary>

* **Supported**: 64-bit Linux (`x86_64` / `aarch64`) with Python `3.10+`, `usbmon` (`CONFIG_USB_MON`), `tracefs` (`/sys/kernel/tracing`), and SCSI tracepoints (`events/scsi/*`).
* **WSL 2 (Limited)**: Only works if your WSL 2 kernel enables `CONFIG_USB_MON` (e.g., official `linux-msft-wsl-6.18.y`; older `6.6.y` disables `CONFIG_USB_MON` by default) and devices are attached via `usbipd-win`. Timings include USB/IP jitter and UASP support is limited — prefer native Linux for protocol debugging.
* **Not Supported**: 32-bit / big-endian Linux, WSL 1, native Windows, and macOS (live capture depends on 64-bit Linux `usbmon` ABI and `tracefs`).

</details>

<details>
<summary><strong>Developer Install (from cloned repo)</strong></summary>

```bash
git clone https://github.com/cy023/uscap.git && cd uscap
uv venv && uv pip install -e ".[dev]"        # or: python3 -m venv .venv && .venv/bin/pip install -e ".[dev]"
sudo .venv/bin/uscap setup --persist         # or standalone fallback: sudo ./scripts/setup_env.sh --user "$USER"

# Optional safe read-only CHECK CONDITION + SENSE verification (second terminal):
sudo .venv/bin/python tests/hardware/sg_fault_inject.py --sg /dev/sgX --mode invalid-cdb --confirm
```

</details>

<details>
<summary><strong>Offline / Air-Gapped Linux Test Machine</strong></summary>

```bash
# On a machine with internet access:
pip download -d wheelhouse git+https://github.com/cy023/uscap.git

# Copy wheelhouse/ to the target Linux machine (setup is built into the package — no extra scripts needed):
python3 -m venv .venv
.venv/bin/pip install --no-index --find-links=wheelhouse uscap
sudo .venv/bin/uscap setup --persist         # or simply: sudo .venv/bin/uscap tui
```

</details>

<details>
<summary><strong>Standalone Single-File Binary (Zero Python Required on Target)</strong></summary>

Build a self-contained single ELF executable (`dist/uscap`) via PyInstaller:

```bash
# Build locally (compatible with hosts having glibc >= build host):
.venv/bin/pip install -e ".[build]"
./scripts/build_binary.sh

# Run on target Linux machine (no Python / venv required):
chmod +x uscap
sudo ./uscap tui                             # zero-setup one-off capture
# or install system-wide with boot persistence:
sudo install -m 0755 uscap /usr/local/bin/uscap
sudo uscap setup --persist
```

> **Older Linux compatibility (e.g., Ubuntu 20.04 / Python 3.8 hosts)**: Trigger the GitHub Actions workflow `.github/workflows/build-binary.yml` (manual **Run workflow** or push a `v*` tag). It builds inside AlmaLinux 8 (`glibc 2.28`), producing a portable `uscap-linux-x86_64` binary that runs across Ubuntu 20.04–26.04, Debian 10+, RHEL 8+, and WSL 2.

</details>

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

* **Compact 1-Line Control & Filter Bars**: Mandatory device selector dropdown (no All-Bus noise), `▶ Start / ■ Stop` (`s`), `●Follow` (`f`, auto-pauses on scroll-up), `Clear` (`c`), `Export` (`.jsonl` via `x` & aligned `.txt` via `t`, `0600`), Layer toggle (`ALL`/`USB`/`SCSI` via `l`), numeric-key Phase toggles (`1`–`9`, `0`, `a`), errors-only (`e`), and hidden live search (`/` / `Esc`).
* **Packet Table & Collapsible Inspector**: 9 columns including `Tag` and auto-scaled `Time`/`Delta` (`u` toggles raw `us`), next/prev error jump (`n`/`N`) preserving context, red error highlighting, collapsible Hex+ASCII (`4 KB` instant preview; press `v` for full payload) + structured decoded Inspector (`i`), and clipboard Hex copy (`y`).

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

