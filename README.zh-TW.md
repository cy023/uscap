# `uscap`

[English](README.md) | **繁體中文**

> **專為 Linux 設計的 USB Mass Storage 雙層封包擷取與協定分析工具** —— 將 **USB 傳輸層事件（`usbmon`）** 與 **SCSI 指令／狀態追蹤（`ftrace`）** 對齊至統一單調時間軸，並提供 **CLI**、**TUI** 與 **MCP Server** 三種操作介面。

`uscap` 直接運用 Linux 原生核心追蹤機制（`usbmon` 與 `ftrace`），免除撰寫 Kernel Driver 與驅動簽章的成本，即時擷取 USB 層與 SCSI 層封包事件。所有事件皆透過 `CLOCK_MONOTONIC` 對齊，同時滿足終端機人工除錯、自動化測試腳本與 AI Coding Agent 閉環分析的需求。

> 延伸閱讀：[系統架構](docs/ARCH.md) · [設計哲學](docs/DESIGN-PHILOSOPHY.md) · [USB Mass Storage 實戰學習筆記](docs/LEARN-USB-MSC.md) · [實體硬體驗證清單](docs/HARDWARE-VALIDATION.md)

---

## 核心特性

* **USB + SCSI 雙層時間軸對齊**：在同一微秒級時間軸上對照 SCSI 指令（`CDB`、`SCSI` 狀態、`SENSE` Key/ASC/ASCQ、`ok`）與底層 USB 傳輸（`CTL`、`IN`、`OUT`、`ISOC`、`USTS`、`RESET`），並保留 BOT 與 UASP 辨識欄位。
* **單一核心、三種操作介面**：
  * **CLI 模式**：提供 `list`、`cap`、`decode` 子指令，適合自動化腳本串接與快速單筆 Hex 解碼。
  * **TUI 模式**：基於 `textual` 的互動式終端機介面，支援 Phase 即時過濾、異常狀態高亮、Hex + ASCII Dump 檢視與匯出。
  * **MCP Server 模式**：針對 LLM Context Window 最佳化的 FastMCP 工具集，將完整封包暫存於 `/tmp`，供 AI Agent 查詢摘要統計、錯誤封包與前後上下文。
* **完整封包擷取與記憶體護欄**：CLI 與 TUI 預設擷取完整 Bulk/Isoc Data Payload（搭配 8 MB `usbmon` ring 與 128 MB 位元組上限環形緩衝，亦可隨時以 `--snaplen N` 截斷，且永遠完整保留 CDB 與 Sense 標頭）；MCP 模式維持預設 `snaplen=64` 保護 LLM Context Window。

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
├── README.md                   # 英文說明文件
├── README.zh-TW.md             # 繁體中文說明文件
├── docs/                       # 系統架構、設計哲學、USB MSC 學習筆記與硬體驗證清單
├── spec/                       # 已核准之 V1 模組能力地圖與規格書
├── scripts/
│   └── setup_env.sh            # 載入 usbmon、建立隔離 tracefs (mono) 與設定權限
├── .vscode/
│   └── tasks.json              # VS Code 一鍵啟動 TUI / 裝置列舉任務
└── src/
    └── uscap/
        ├── __init__.py
        ├── models.py           # UnifiedPacket、Phase 列舉與裝置映射模型
        ├── device.py           # /sys 裝置樹掃描（VID:PID <-> Bus.Dev <-> sdX/sgX）
        ├── capture.py          # usbmon (binary) + ftrace + netlink 雙層擷取核心
        ├── parser.py           # SCSI CDB / Sense / USB errno / BOT / UASP 解碼器
        ├── formatter.py        # 欄位對齊表格排版與 JSONL 輸出器
        ├── setup_env.py        # 內建核心追蹤與權限初始化（`uscap setup`）
        ├── cli.py              # CLI 主程式與子指令入口（list, cap, decode, tui, mcp, setup）
        ├── tui.py              # Textual 互動介面實作
        └── mcp_server.py       # FastMCP / MCPServer 工具定義入口
```

---

## 安裝與環境設定

### 快速安裝（日常開發 — 免 Root、支援重開機自動恢復）

不需 `git clone`，直接透過 [`uv`](https://docs.astral.sh/uv/) 或 `pipx` 從 GitHub 安裝，再執行一次內建初始化即可：

```bash
uv tool install git+https://github.com/cy023/uscap.git   # 或：pipx install git+https://github.com/cy023/uscap.git
sudo "$(command -v uscap)" setup --persist               # 若不希望安裝 systemd 開機恢復，省略 --persist 即可
newgrp uscap                                             # 立即套用群組權限（或重新登入）
```

確認環境就緒後即可開始擷取：

```bash
uscap setup --status    # 確認所有項目皆為 [OK]
uscap list              # 查出目標 Bus.Dev 與 /dev/sgX
uscap tui               # 啟動互動式 TUI
```

### 臨時測試機零設定模式（免建群組、即裝即抓）

直接以 `root` 執行時，`uscap` 會自動載入 `usbmon` 並建立隔離 `tracefs` instance（`/sys/kernel/tracing/instances/uscap`），不會新增使用者群組、udev 規則或 systemd 服務：

```bash
uv tool install git+https://github.com/cy023/uscap.git
sudo "$(command -v uscap)" tui
```

### 環境診斷、移除與進階部署

```bash
uscap setup --status                          # 唯讀環境狀態檢查（免 root）
sudo "$(command -v uscap)" setup --teardown   # 移除隔離 tracefs instance 與開機恢復服務
```

<details>
<summary><strong>系統需求與 WSL 2 相容性</strong></summary>

* **完整支援**：64-bit Linux（`x86_64` / `aarch64`）、Python `3.10+`，核心需具備 `usbmon`（`CONFIG_USB_MON`）、`tracefs`（`/sys/kernel/tracing`）與 SCSI tracepoints（`events/scsi/*`），主流桌面與伺服器發行版多已預設內建。
* **WSL 2（有限度可用）**：需核心啟用 `CONFIG_USB_MON`（微軟官方 `linux-msft-wsl-6.18.y` 已預設開啟；舊版 `6.6.y` 預設未開，可在 WSL 內執行 `zgrep CONFIG_USB_MON /proc/config.gz` 確認）並透過 `usbipd-win` 掛載裝置；因經過 USB/IP 封裝，延遲會混入虛擬網路抖動且 UASP 支援有限，實務除錯仍建議使用原生 Linux。
* **不支援**：32-bit / Big-Endian Linux、WSL 1、原生 Windows 與 macOS（即時抓包依賴 64-bit Linux `usbmon` ABI 與 `tracefs`）。

</details>

<details>
<summary><strong>開發者安裝（從專案目錄）</strong></summary>

```bash
git clone https://github.com/cy023/uscap.git && cd uscap
uv venv && uv pip install -e ".[dev]"        # 或：python3 -m venv .venv && .venv/bin/pip install -e ".[dev]"
sudo .venv/bin/uscap setup --persist         # 或獨立備用腳本：sudo ./scripts/setup_env.sh --user "$USER"

# 選用（第二個終端機）：送出安全唯讀無效指令，驗證 CHECK CONDITION + SENSE 完整鏈路
sudo .venv/bin/python tests/hardware/sg_fault_inject.py --sg /dev/sgX --mode invalid-cdb --confirm
```

</details>

<details>
<summary><strong>離線／無外網 Linux 測試機部署</strong></summary>

```bash
# 在有網路的機器打包 wheel 與相依套件：
pip download -d wheelhouse git+https://github.com/cy023/uscap.git

# 將 wheelhouse/ 複製到目標 Linux 機器即可（初始化已內建於套件，不需額外複製腳本）：
python3 -m venv .venv
.venv/bin/pip install --no-index --find-links=wheelhouse uscap
sudo .venv/bin/uscap setup --persist         # 或直接：sudo .venv/bin/uscap tui
```

</details>

<details>
<summary><strong>獨立單一執行檔打包（目標機免安裝 Python）</strong></summary>

透過 PyInstaller 打包成單一 ELF 執行檔（`dist/uscap`）：

```bash
# 本機打包（相容於 glibc 版本 >= 打包機的同架構 Linux）：
.venv/bin/pip install -e ".[build]"
./scripts/build_binary.sh

# 複製到目標 Linux 機器直接執行（免 Python、免 venv）：
chmod +x uscap
sudo ./uscap tui                             # 臨時測試機零設定直接抓包
# 或安裝至系統路徑並啟用開機持久化：
sudo install -m 0755 uscap /usr/local/bin/uscap
sudo uscap setup --persist
```

> **舊版 Linux 相容性（如 Ubuntu 20.04 / 系統 Python 3.8 機器）**：執行 GitHub Actions 工作流程 `.github/workflows/build-binary.yml`（手動點 **Run workflow** 或推送 `v*` tag），系統會在 AlmaLinux 8（`glibc 2.28`）容器內編譯出 `uscap-linux-x86_64`，可直接相容 Ubuntu 20.04～26.04、Debian 10+、RHEL 8+ 與 WSL 2。

</details>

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
uscap tui --dev 1.12
uscap tui --open /tmp/uscap_cap_a1b2c3d4.jsonl   # 離線回放既有抓包檔（免 root）
```

* **緊湊 1 行控制列與過濾列**：必選目標裝置下拉選單、`▶ Start / ■ Stop`（`s`）、`●Follow`（`f`，往上滾動自動暫停）、`Clear`（`c`）、雙格式 `0600` 匯出（`x` `.jsonl`、`t` 對齊 `.txt`）、Layer 切換（`l`：`ALL`/`USB`/`SCSI`）、數字鍵 Phase 過濾（`1`–`9`/`0`/`a`）、僅看錯誤（`e`）與隱藏式即時搜尋列（`/`、`Esc` 清除）。
* **封包表格與可收合詳情面板**：9 欄位（含 `Tag` 與 `u` 鍵智慧縮放／純 `us` 時間）、保留上下文跳轉錯誤列（`n`/`N`）、錯誤紅字高亮、可按 `i` 收合／展開的 Hex+ASCII（預設 `4 KB` 即時預覽，按 `v` 展開完整 Payload）與分區高亮 Inspector，以及 `y` 一鍵複製 Hex。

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

---

## 貢獻者

* **[@cy023](https://github.com/cy023)** — 作者與維護者
* **Antigravity (Google DeepMind)** — AI 協作開發者（架構審視、核心實作、單元測試與文件撰寫）

