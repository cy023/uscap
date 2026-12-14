# `uscap` 實機驗證檢核手冊（Bus Hound 使用者視角）

> 本手冊專為平常習慣使用 Windows **Bus Hound** 觀測封包、但尚未完整研讀 USB MSC / SCSI 規範的工程師設計。  
> 核心驗證策略不靠背誦協定條文，而是透過**「黃金真值交叉比對（Cross-Check）」＋「情境清單打勾」**，逐項確認 `uscap` 在 Linux 實機上的正確性與可靠度。
>
> 相關文件：[README.md](../README.md) ｜ [LEARN-USB-MSC.md](./LEARN-USB-MSC.md) ｜ [ARCH.md](./ARCH.md)

---

## 0. 開始前準備（Pre-flight Check）

- [ ] **環境初始化正常**：執行 `./scripts/setup_env.sh --status`，確認 `usbmon`、`/dev/usbmon*`、`uscap` 群組、獨立 `tracefs` instance（`/sys/kernel/tracing/instances/uscap`）與 `trace_pipe` 權限皆為 `[OK]`。
- [ ] **自動化單元測試底線通過**：
  ```bash
  .venv/bin/pytest
  ```
- [ ] **確認受測裝置節點（切勿對系統碟操作）**：
  ```bash
  .venv/bin/uscap list
  ```
  記下目標 USB 隨身碟／外接盒的：
  - `Bus.Dev`（例如 `2.5`）
  - `VID:PID`（例如 `125f:dc1a`）
  - `Proto`（`BOT` 或 `UASP`）
  - `sdX` / `sgX`（例如 `/dev/sda`、`/dev/sg0`）
- [ ] **實機 Smoke Test 通過**：
  ```bash
  USCAP_TEST_DEV=<Bus.Dev> .venv/bin/pytest -m hardware tests/hardware/
  ```

---

## 1. 建立信任基準：Bus Hound 視角對照與「黃金真值」比對法

不熟 MSC 細節時，最穩妥的做法是拿**同一筆操作**對照已知真值工具，確認 `uscap` 沒有漏包、欄位錯位或時間軸錯亂：

| 你想驗證的項目 | 黃金真值來源（Oracle） | 對照做法 |
| :--- | :--- | :--- |
| **USB 層封包完整性**（Raw Hex、EP、Tag、`STALL`、筆數） | Linux `tshark -i usbmon<N>` 或 Wireshark | 同步開 `tshark` 與 `uscap cap --dev <Bus.Dev>`，做 1 次讀取與 1 次錯誤注入，逐筆核對 CBW/CSW/STALL/EP0 封包 |
| **SCSI 層指令與內容正確性**（LBA、長度、Data Hex、Sense） | `dd ... iflag=direct \| hexdump -C`、`sg_inq`、`sg_fault_inject.py` stdout | 比對 `dd` 讀出的前 64B 與 `uscap` `IN` payload；比對 `sg_fault_inject.py` 印出的 Sense Hex 與 `uscap` `SENSE` 欄位 |
| **Phase 語意與操作習慣** | Windows **Bus Hound**（同一顆隨身碟） | 在 Windows 與 Linux 做相同動作（讀取、錯誤指令、插拔），對照 Phase 順序與錯誤碼對應（對照表見 [LEARN-USB-MSC.md](./LEARN-USB-MSC.md) 第 5 節） |

### Bus Hound 常見觀測項目 ↔ `uscap` 對應速查

| Bus Hound 欄位 / 階段 | `uscap` 對應位置 | 驗收重點 |
| :--- | :--- | :--- |
| `CDB` | `Layer=SCSI`, `Phase=CDB` | 完整保留 CDB Hex（不受 `snaplen` 截斷），解碼出指令名稱／LBA／區塊數 |
| `IN` / `OUT` | `Layer=USB`, `Phase=IN` / `OUT` | 顯示 EP（如 `EP1 OUT` / `EP2 IN`）、BOT CBW/CSW 摘要與 `Tag`；Data 階段預設保留完整資料（可用 `--snaplen N` 截斷） |
| `CTL` | `Layer=USB`, `Phase=CTL` | 保留完整 8B Setup Packet（例如 `CLEAR_FEATURE(ENDPOINT_HALT)`、`GET DESCRIPTOR`） |
| `USTS`（如 `STALL_PID`） | `Layer=USB`, `Phase=USTS` | Linux 負數 `errno`（如 `-32 EPIPE (STALL)`）正確轉譯並標記紅字錯誤 |
| `SENSE` / `CHECK CONDITION` | `Phase=SENSE`（USB + SCSI 雙層）、`Phase=SCSI` | 完整保留 Sense Buffer，解碼出 Sense Key / ASC / ASCQ（如 `05/21/00`） |
| `ok` | `Layer=SCSI`, `Phase=ok` | 對應 `SAM_STAT_GOOD` 正常完成 |
| `RESET` / `PNP` | `Phase=RESET` / `Phase=PNP` | Port Reset、`scsi_eh_wakeup` 與裝置熱插拔事件 |
| `Delta` (`Δt`) | `Delta(us)`（TUI 按 `u` 切換智慧單位／純 `us`） | `CLOCK_MONOTONIC` 單調遞增，無時間倒流 |

---

## 2. 核心實機驗證矩陣

> **注意**：`uscap` 本身抓包免 `root`（透過 `uscap` 群組權限），但主動對 `/dev/sdX` 或 `/dev/sgX` 發送測試 I/O 的指令（`dd`、`sg_fault_inject.py`、`usbreset`）通常需要 `sudo`。

### 2.1 正常 I/O 與「雙層時間軸排序」（必測）

目的：驗證 `usbmon`（USB 層）與 `ftrace`（SCSI 層）兩個獨立來源在統一單調時間軸上的排序與資料一致。

- 終端機 A（抓包）：
  ```bash
  .venv/bin/uscap cap --dev <Bus.Dev> --wide --format table
  ```
- 終端機 B（**務必加 `iflag=direct`** 繞過 Linux Page Cache，確保真的發上匯流排）：
  ```bash
  sudo dd if=/dev/sdX bs=512 count=1 skip=0 iflag=direct status=none | hexdump -C | head -n 5
  ```

**驗收標準**：
- [ ] 時間軸順序嚴格滿足（不可錯序）：  
  `SCSI CDB (READ(10) LBA=0, blocks=1)` → `USB OUT (CBW, IN 512B)` → `USB IN (512B)` → `USB IN (CSW Command Passed)` → `SCSI ok (GOOD)`
- [ ] USB 層 `OUT (CBW)`、`IN (Data)`、`IN (CSW)` 三筆封包的 **`Tag` 完全一致**。
- [ ] `USB IN (512B)` 記錄的完整 512 Bytes Hex 與終端機 B `hexdump -C` 輸出**逐 byte 一致**，且 `full_len` 顯示 `512`。

---

### 2.2 BOT 錯誤注入與完整復原鏈（必測）

目的：驗證裝置回報錯誤時，`uscap` 是否完整捕捉 `STALL` → `EP0 CLEAR_FEATURE` → `CSW Command Failed` → Auto-Sense `REQUEST SENSE` → 雙層 `SENSE` → `CHECK CONDITION`。

- 終端機 A（抓包並存成 JSONL）：
  ```bash
  .venv/bin/uscap cap --dev <Bus.Dev> --wide --output /tmp/uscap_val_err.jsonl
  ```
- 終端機 B（執行兩種安全唯讀錯誤注入）：
  ```bash
  sudo .venv/bin/python tests/hardware/sg_fault_inject.py --sg /dev/sgX --mode oob-read --confirm
  sudo .venv/bin/python tests/hardware/sg_fault_inject.py --sg /dev/sgX --mode bad-vpd --confirm
  ```

**驗收標準**：
- [ ] **`oob-read` 錯誤鏈**：
  - [ ] 看見先執行 `READ CAPACITY(10)` 取得容量，接著送出越界 `READ(10)`（`Last LBA + 1000`）。
  - [ ] USB 層出現 `SPSTS`：`CSW Command Failed (residue=512)`（若裝置有 STALL，則前段會多出 `USTS -32` 與 `CTL CLEAR_FEATURE`）。
  - [ ] `usb-storage` 自動下發 `CBW REQUEST SENSE`（`0x03`），USB 層出現 `SENSE`（完整保留 Sense Buffer，未遭 `snaplen` 截斷），解碼為 `05/21/00 (ILLEGAL REQUEST / LOGICAL BLOCK ADDRESS OUT OF RANGE)`。
  - [ ] SCSI 層接續出現 `SCSI` (`CHECK CONDITION`) 與 `SENSE` (`05 21 00`)，與終端機 B 印出的結果一致。
- [ ] **`bad-vpd` 錯誤鏈**：
  - [ ] 看見 `CDB` `INQUIRY (EVPD=0xfe, len=36)`。
  - [ ] 若裝置觸發 Bulk-IN 停頓，確認依序捕捉到：`USTS -32 EPIPE (STALL)` → `CTL CLEAR_FEATURE(ENDPOINT_HALT) EPx IN` → `SPSTS CSW Command Failed (residue=36)` → `REQUEST SENSE` → 雙層 `SENSE`（通常為 `05/24/00` 或部分主控回 `05/20/00`）→ `SCSI CHECK CONDITION`。
  - [ ] 錯誤結束後，後續背景 `TEST UNIT READY` 正常回覆 `GOOD`（裝置無卡死）。

> **關於 `--mode invalid-cdb`（`0xFF`）的實務提醒**：SCSI 規範中 `0xC0–0xFF` 屬 Vendor-Specific 區間，部分隨身碟主控（例如部分 SMI 主控）不會拒絕 `0xFF`，而是回覆 `CSW Command Passed (0x00)`。若遇到此現象屬裝置韌體行為差異，請以 `oob-read` 與 `bad-vpd` 作為 `CHECK CONDITION` 標準驗收項。

---

### 2.3 僅有 `/dev/sgX`、無 `/dev/sdX` 的裝置（無媒體讀卡機／異常碟）

目的：確認裝置無法建立區塊節點（`sdX` 缺失）時，`uscap` 仍可正常列出、指定與雙層抓包。  
（可用「未插卡的 USB SD 讀卡機」或非磁碟類型 MSC 裝置實測）

- 終端機 A：
  ```bash
  .venv/bin/uscap list
  .venv/bin/uscap cap --dev /dev/sgX --wide
  ```
- 終端機 B（若有安裝 `sg3-utils` 可用 `sg_inq` / `sg_turs`，或直接用 `sg_fault_inject.py`）：
  ```bash
  sudo .venv/bin/python tests/hardware/sg_fault_inject.py --sg /dev/sgX --mode bad-vpd --confirm
  ```

**驗收標準**：
- [ ] `uscap list` 正確列出該裝置，`sdX` 顯示 `-`，`sgX` 與 `Host` 正確顯示。
- [ ] 使用 `--dev /dev/sgX`（或 `sgX`）啟動抓包不報錯，且能同時抓到 USB 與 SCSI 雙層封包（不會混入其他 SCSI host 雜訊）。
- [ ] TUI 下拉選單可正常顯示並選擇該僅有 `sgX` 的裝置。

---

### 2.4 高吞吐壓力測試與 TUI 非阻塞流暢度（必測）

目的：驗證高速連續傳輸時不會因逐筆渲染卡死介面，並觀察核心 ring buffer 是否掉包。

- 終端機 A：啟動 `.venv/bin/uscap tui --dev <Bus.Dev>` 並按 `s` 開始抓包。
- 終端機 B（連續讀取 100 MB）：
  ```bash
  sudo dd if=/dev/sdX of=/dev/null bs=1M count=100 iflag=direct status=progress
  ```
- 讀完後於終端機 A 按 `s` 停止抓包。

**驗收標準**：
- [ ] 抓包過程中 TUI 畫面持續更新、按鍵（捲動、切換篩選、停止）沒有明顯凍結或延遲。
- [ ] 結束摘要中 `dropped_packets` 為 `0`（若環境負載極高導致非 0，確認有正確計數回報而非靜默遺失）。
- [ ] 環形緩衝受 50,000 筆與 `128 MB` 位元組上限保護（或以 `--snaplen 64` 截斷），記憶體占用維持穩定。

---

### 2.5 熱插拔（PNP）與 Port Reset（`RESET`）

目的：驗證裝置異常斷線或重置時，抓包引擎能正確記錄事件並清理系統資源。

- **測試 A — 抓包途中直接拔出隨身碟**：
  1. 啟動 `.venv/bin/uscap cap --dev <Bus.Dev>`。
  2. 直接拔出受測隨身碟（請先確認未掛載檔案系統或已 `umount`）。
  - [ ] 畫面上出現 `PNP` 移除事件，且 `uscap cap` 自動優雅停止並顯示 `(stopped: target PNP remove)`。
  - [ ] 停止後檢查 `/sys/kernel/tracing/instances/uscap/tracing_on` 內容已歸回 `0`（執行 `cat /sys/kernel/tracing/instances/uscap/tracing_on`）。
  - [ ] 重新插回隨身碟後，能立刻再次啟動抓包（沒有殘留 `flock` 鎖死）。

- **測試 B — Port Reset（選測）**：
  1. 抓包中執行 `sudo usbreset <VID>:<PID>`（若系統無 `usbreset`，可改測插入瞬間的列舉或略過）。
  - [ ] 觀察到 `RESET` 或重新列舉之 `CTL`（`GET DESCRIPTOR` / `SET CONFIGURATION`）封包。

---

### 2.6 UASP 協定實機驗證（需 USB 3.x NVMe / SATA 外接盒）

> 若平常只插一般 BOT 隨身碟，UASP 路徑目前僅由單元測試覆蓋；若有 UASP 外接盒，強烈建議補跑此項。

- [ ] `uscap list` 正確識別該裝置為 `Proto = UASP`、`driver = uas`。
- [ ] 執行 `dd` 與併發讀取時，封包正確解碼 UASP `Command IU`、`Sense IU`（正常完成之 Sense IU `is_error=False`）並顯示對應 `Tag`。
- [ ] 執行 `--mode oob-read` 時，正確捕獲 UASP `Sense IU` 錯誤內容（`05/21/00`）與 SCSI 層 `CHECK CONDITION` / `SENSE` 對應。

---

## 3. 三種使用介面驗收清單

### 3.1 CLI 模式
- [ ] `uscap list` 與 `uscap list --json` 輸出格式正確。
- [ ] `uscap cap --dev <Bus.Dev> --phases CDB,SENSE,USTS --duration 3` 正確過濾 Phase 並於 3 秒後自動結束。
- [ ] `uscap cap --dev <Bus.Dev> --format jsonl --output /tmp/uscap_test.jsonl --duration 2` 產生之檔案權限為 `0600`（`ls -l /tmp/uscap_test.jsonl` 應顯示 `-rw-------`）。
- [ ] `uscap decode` 離線解碼正常：
  ```bash
  .venv/bin/uscap decode "12 00 00 00 24 00"
  .venv/bin/uscap decode "70 00 05 00 00 00 00 0a 00 00 00 00 21 00 00 00 00 00"
  .venv/bin/uscap decode --type errno -- -32
  ```

### 3.2 TUI 模式（可用 2.2 抓好的 JSONL 離線回放，免插硬體）
```bash
.venv/bin/uscap tui --open /tmp/uscap_val_err.jsonl
```
- [ ] 表格 9 欄位（含 `Tag`、`Time`、`Delta`）排版清晰無錯位；按 `u` 可切換智慧時間單位與原始 `us`。
- [ ] 按 `l` 切換 `ALL` / `USB` / `SCSI`、按數字鍵 `1`–`9`/`0`/`a` 過濾 Phase。
- [ ] 按 `e` 切換僅看錯誤；關閉 `e` 後按 `n` / `N` 能在保留前後上下文的情況下於錯誤列間跳轉。
- [ ] 按 `i` 展開／收合 Inspector，確認錯誤封包（如 `SENSE`、`USTS`、`CTL`）的 Hex + ASCII 與結構化欄位好讀；按 `y` 可複製 Hex。
- [ ] 按 `/` 輸入關鍵字（如 `STALL` 或某 `Tag`）可即時篩選，按 `Esc` 清除。
- [ ] 按 `x`（`.jsonl`）與 `t`（對齊 `.txt`）匯出成功，且匯出檔案權限皆為 `0600`。

### 3.3 MCP Server 模式（供 AI Agent 閉環除錯）
- [ ] `list_storage_devices()` 回傳與 `uscap list --json` 一致。
- [ ] `start_capture(dev=...)` 進行中時，再呼叫第二次 `start_capture` 會被單一活躍鎖正確拒絕（Fail-Fast）。
- [ ] `stop_capture(capture_id)` 回傳精簡統計（不含整份封包），完整資料寫入 `/tmp/uscap_<id>.jsonl`（`0600`）。
- [ ] `query_packets(capture_id, only_errors=True, context_lines=5)` 精準撈出錯誤與前後上下文，且受 `max_packets`（上限 500）與 `offset` 分頁保護。
- [ ] `analyze_scsi_cdb(hex_str, hint=...)` 與 `uscap decode` 解碼結果一致。

---

## 4. 實機驗證常見陷阱（避免誤判為 `uscap` Bug）

1. **讀 `/dev/sdX` 完全沒看到封包**：通常是沒加 `iflag=direct`，資料直接由 Linux Page Cache 命中，沒有下發到 SCSI／USB 層。
2. **停抓當下 `only_errors=True` 多出 1 筆 `[PENDING] ... (no completion)`**：Linux 背景約每 `2.048s` 會自動發一次 `TEST UNIT READY` 偵測媒體狀態；若剛好在 `stop` 瞬間 URB 還在飛行中，結束時會將其標示為未完成 Submit。只要確認該筆 CBW 內容是背景 `TEST UNIT READY` 且時間點貼近停止時間，即可辨識為停抓截斷現象，非裝置異常。
3. **`invalid-cdb`（`0xFF`）沒出現錯誤**：屬裝置韌體接受 Vendor-Specific opcode 回傳 `GOOD` 的正常差異，請改用 `oob-read` 或 `bad-vpd`。
4. **多支相同 `VID:PID` 隨身碟同時插上**：使用 `--dev VID:PID` 應主動報錯提示歧義（設計如此），改用 `Bus.Dev`、`/dev/sdX` 或 `/dev/sgX` 指定即可。

---

## 5. 驗收紀錄表範本

| 驗證日期 | 主機環境（OS / Kernel） | 受測裝置（型號 / VID:PID / BOT 或 UASP） | 通過項目 | 發現異常 / 備註 |
| :--- | :--- | :--- | :--- | :--- |
| `YYYY-MM-DD` | Ubuntu / Linux `x.y.z` | e.g. ADATA `125f:dc1a` (`BOT`) | 0, 2.1, 2.2, 2.4, 2.5, 3.1–3.3 | |
| `YYYY-MM-DD` | Ubuntu / Linux `x.y.z` | e.g. NVMe 外接盒 (`UASP`) | 0, 2.1, 2.2, 2.4, 2.6 | |
