# `uscap`

**English** | [繁體中文](#繁體中文)

> **Dual-Layer Packet Capture & Protocol Analyzer for USB Mass Storage on Linux** — correlating **USB transport events (`usbmon`)** and **SCSI command/status traces (`ftrace`)** onto a unified monotonic timeline, with **CLI**, **TUI**, and **MCP Server** interfaces.

`uscap` uses native Linux kernel tracing facilities (`usbmon` and `ftrace`) to capture both USB-layer and SCSI-layer events in real time without writing custom kernel modules or dealing with driver signing. Events are aligned via `CLOCK_MONOTONIC` and formatted for human inspection, automated pipelines, and AI coding agents.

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
├── README.md                   # Bilingual documentation (EN / ZH-TW)
├── scripts/
│   └── setup_env.sh            # Loads usbmon, sets trace_clock=mono, configures permissions
├── .vscode/
│   └── tasks.json              # VS Code tasks for launching TUI / viewing exports
└── src/
    └── uscap/
        ├── __init__.py
        ├── models.py           # UnifiedPacket, Phase enums, and device mapping models
        ├── device.py           # /sys device tree scanner (VID:PID <-> Bus.Dev <-> sdX/sgX)
        ├── capture.py          # Async dual-layer reader for usbmon (binary) + ftrace
        ├── parser.py           # SCSI CDB / Sense / USB errno protocol decoders
        ├── formatter.py        # Aligned table formatter and JSONL serializer
        ├── cli.py              # CLI commands (list, cap, decode, tui, mcp)
        ├── tui.py              # Textual interactive TUI implementation
        └── mcp_server.py       # FastMCP server tool definitions
```

---

## Setup & Installation

### 1. Kernel Tracing & Permissions

Run `scripts/setup_env.sh` to load the `usbmon` kernel module, create an isolated `tracefs` instance (`/sys/kernel/tracing/instances/uscap`) on `mono` clock, enable SCSI tracepoints, and grant non-root `uscap` group read access to that instance and `/dev/usbmon*`:

```bash
sudo ./scripts/setup_env.sh
```

> If the script configures a dedicated group or `udev` rule, re-login or replug the target USB device so permissions take effect.

### 2. Install Package (`uv` or standard `venv`)

```bash
# With uv
uv venv && uv pip install -e ".[dev]"

# Or with standard Python venv + pip
python3 -m venv .venv && .venv/bin/pip install -e ".[dev]"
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
```

* **Top Control Bar**: Mandatory device selector dropdown (no All-Bus noise), `Start / Stop` capture toggle, `Clear`, and `Export` (`.jsonl` & aligned `.txt`, `0600`).
* **Phase Filter Bar**: Toggle individual Phases on/off in real time (with number-key shortcuts).
* **Packet Table & Inspector**: Highlights error rows (`SENSE`, `USTS`, `SCSI != 00`) and displays full Hex + ASCII dump alongside decoded protocol fields for any selected packet.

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
---

# 繁體中文

[English](#uscap) | **繁體中文**

> **專為 Linux 設計的 USB Mass Storage 雙層封包擷取與協定分析工具** —— 將 **USB 傳輸層事件（`usbmon`）** 與 **SCSI 指令／狀態追蹤（`ftrace`）** 對齊至統一單調時間軸，並提供 **CLI**、**TUI** 與 **MCP Server** 三種操作介面。

`uscap` 直接運用 Linux 原生核心追蹤機制（`usbmon` 與 `ftrace`），免除撰寫 Kernel Driver 與驅動簽章的成本，即時擷取 USB 層與 SCSI 層封包事件。所有事件皆透過 `CLOCK_MONOTONIC` 對齊，同時滿足終端機人工除錯、自動化測試腳本與 AI Coding Agent 閉環分析的需求。

---

## 核心特性

* **USB + SCSI 雙層時間軸對齊**：在同一微秒級時間軸上對照 SCSI 指令（`CDB`、`SCSI` 狀態、`SENSE` Key/ASC/ASCQ、`ok`）與底層 USB 傳輸（`CTL`、`IN`、`OUT`、`ISOC`、`USTS`、`RESET`），並保留 BOT 與 UASP 辨識欄位。
* **單一核心、三種操作介面**：
  * **CLI 模式**：提供 `list`、`cap`、`decode` 子指令，適合自動化腳本串接與快速單筆 Hex 解碼。
  * **TUI 模式**：基於 `textual` 的互動式終端機介面，支援 Phase 即時過濾、異常狀態高亮、Hex + ASCII Dump 檢視與匯出。
  * **MCP Server 模式**：針對 LLM Context Window 最佳化的 FastMCP 工具集，將完整封包暫存於 `/tmp`，供 AI Agent 查詢摘要統計、錯誤封包與前後上下文。
* **可控擷取與雙格式輸出**：支援 `snaplen` Data Payload 截斷（預設保留前 64 Bytes，完整保留 CDB 與 Sense 標頭）、對齊表格排版與單行 JSONL 輸出。

---

## 支援擷取之協定階段（Phases）

| 協定層級 | 資料來源 | 支援 Phase | 說明與對應欄位 |
| :--- | :--- | :--- | :--- |
| **USB 層** | `usbmon` (`/dev/usbmon<N>`) | `CTL`, `IN`, `OUT`, `ISOC`, `USTS`, `RESET` | Control Setup、Bulk/Isoch 傳輸、USB 負數錯誤碼轉譯、Port 重置與 Endpoint/Pipe 編號 |
| **SCSI 層** | `ftrace` (`events/scsi/*`) | `CDB`, `SCSI`, `SENSE`, `SSTS`, `SPSTS`, `ok` | 完整 CDB Hex、SCSI Status、Auto-Sense 解碼（Key/ASC/ASCQ）、Host/Driver 狀態與正常完成標記 |
| **系統層** | `errno` / `netlink` | `ERRNO`（對應 Windows `NTSTATUS`）, `PNP` | 系統級錯誤碼對照及裝置斷線重新列舉（`AF_NETLINK` uevent）事件 |

---

## 專案目錄結構

```text
uscap/
├── pyproject.toml              # 專案依賴與 uscap 進入點設定
├── README.md                   # 中英雙語說明文件
├── scripts/
│   └── setup_env.sh            # 載入 usbmon、設定 trace_clock=mono 與權限
├── .vscode/
│   └── tasks.json              # VS Code 一鍵啟動 TUI / 匯出檢視任務
└── src/
    └── uscap/
        ├── __init__.py
        ├── models.py           # UnifiedPacket、Phase 列舉與裝置映射模型
        ├── device.py           # /sys 裝置樹掃描（VID:PID <-> Bus.Dev <-> sdX/sgX）
        ├── capture.py          # usbmon (binary) + ftrace 雙層非同步擷取核心
        ├── parser.py           # SCSI CDB / Sense / USB errno 協定解碼器
        ├── formatter.py        # 欄位對齊表格排版與 JSONL 輸出器
        ├── cli.py              # CLI 主程式與子指令入口
        ├── tui.py              # Textual 互動介面實作
        └── mcp_server.py       # FastMCP Server 工具定義入口
```

---

## 環境準備與安裝

### 1. 系統核心與權限初始化

執行 `scripts/setup_env.sh` 載入 `usbmon` 核心模組、建立獨立 `tracefs` instance（`/sys/kernel/tracing/instances/uscap`）並將時鐘切換為 `mono`、啟用 SCSI 追蹤事件，以及設定該 instance 與 `/dev/usbmon*` 的非 `root` `uscap` 群組讀取權限：

```bash
sudo ./scripts/setup_env.sh
```

> 若腳本建立專屬群組或更新 `udev` 規則，請重新登入或重新插拔目標 USB 裝置使權限生效。

### 2. 安裝套件（`uv` 或標準 `venv`）

```bash
# 使用 uv
uv venv && uv pip install -e ".[dev]"

# 或使用標準 Python venv + pip
python3 -m venv .venv && .venv/bin/pip install -e ".[dev]"
```

---

## 使用方式

### CLI 模式

```bash
# 列出目前連接的 USB Mass Storage 裝置與 sdX / sgX 節點對應
uscap list

# 即時擷取指定裝置的雙層封包（表格輸出）
uscap cap --dev 1.12 --phases CDB,IN,OUT,SENSE,USTS --format table

# 擷取並匯出為結構化 JSONL 檔案
uscap cap --dev 1.12 --format jsonl --output /tmp/cap_1_12.jsonl

# 快速解碼單筆 CDB 或 Sense Hex 字串
uscap decode "12 00 00 00 24 00"
uscap decode "70 00 02 00 00 00 00 0a 00 00 00 00 3a 00"
```

### TUI 模式

啟動互動式終端機介面（支援純 SSH 與 VS Code Terminal 滑鼠點擊與快捷鍵操作）：

```bash
uscap tui
```

* **頂部控制列**：必選目標裝置下拉選單（不提供 All-Bus 避免雜訊洗版）、`Start / Stop` 錄製開關、`Clear` 清除畫面、`Export` 雙格式匯出（`.jsonl` 與對齊 `.txt`，`0600` 權限）。
* **Phase 快速過濾列**：即時切換顯示或隱藏特定 Phase（支援數字鍵快捷切換）。
* **主封包表格與詳情面板**：異常狀態（`SENSE`、`USTS`、`SCSI != 00`）自動高亮標記；選取任一封包可展開完整 Hex + ASCII Dump 與解碼後的欄位說明。

### MCP Server 模式

啟動 FastMCP Server 供 AI Coding Agent 呼叫：

```bash
uscap mcp
```

提供之 MCP 工具：

1. `list_storage_devices()`：回傳目標儲存裝置的 `Bus.Dev` / `sdX` / `sgX` 映射資訊。
2. `start_capture(dev, snaplen = 64, phases)` / `stop_capture(capture_id)`：針對指定裝置啟動單一活躍非阻塞背景抓包，將完整封包以 `0600` 權限寫入 `/tmp/uscap_<id>.jsonl`，方便 Agent 在抓包期間執行測試腳本，停止時回傳精簡統計。
3. `capture_traffic(dev, duration = 5.0, snaplen = 64, phases)`：針對指定裝置執行便利型定時抓包，回傳相同摘要統計。
4. `query_packets(capture_id, phases, only_errors, search, context_lines = 5, max_packets = 100, offset = 0)`：具備關鍵字搜尋與分頁上限的查詢介面，精準撈取目標／異常封包及其前後上下文。
5. `analyze_scsi_cdb(hex_str, hint)`：離線解碼 CDB、Sense、BOT CBW/CSW、UASP IU 或 USB `errno` 為可讀規格定義。

---

## 輸出格式範例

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
