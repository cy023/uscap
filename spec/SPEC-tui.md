# Spec: `tui` — V1.1

> Module id: `tui` (see [capability-map.md](./capability-map.md))  
> Depends on: `capture-engine`  
> Status: Approved (Updated 2026-12-13)

## Objective
以 `textual` 建置 Bus Hound 風格的互動式終端機封包監控介面（`src/uscap/tui.py`，透過 `uscap tui` 啟動），支援純 SSH 與 VS Code Terminal 滑鼠／鍵盤雙操作，在高流量 I/O（如 `fio` 連續讀取）下透過批次刷新維持介面流暢不卡頓，並提供即時 Phase 過濾、錯誤高亮、Hex+ASCII 與解碼欄位詳情檢視及匯出功能。

## Tech Stack
- **UI Framework**: `textual>=0.80`（含 `textual.pilot` 供無頭自動化測試）
- **Core Dependency**: 僅透過 `capture-engine`（`CaptureSession`）與 `protocol-codec`（`format_hex_grouped`, `format_hex_ascii_dump`, `TableFormatter`, `JsonlFormatter`）運作，不直接觸碰核心檔。

## Commands
```bash
# 執行 TUI 無頭自動化測試（Textual Pilot + 高頻模擬串流壓測）
uv run pytest tests/unit/test_tui.py

# 啟動互動式 TUI
.venv/bin/uscap tui
.venv/bin/uscap tui --dev 1.12
.venv/bin/uscap tui --open /tmp/uscap_cap_a1b2c3d4.jsonl
```

## Project Structure
```text
src/uscap/
├── tui.py              # UscapApp (Textual App)、ControlBar、PhaseFilterBar、PacketTable、PacketInspector
└── cli.py              # 新增 `uscap tui` 子指令
.vscode/
└── tasks.json          # VS Code 一鍵啟動 `uscap tui` 與檢視最近匯出 JSONL
tests/unit/
└── test_tui.py         # Textual Pilot 互動測試、75ms 批次刷新壓測、Phase 過濾、Export 測試
```

## UI Architecture & Behavioral Contract

### 1. 版面配置（單一終端視窗，相容 `>= 100x28`，緊湊 1 行無框工具列）
1. **Top Control Bar（compact 1 行無框工具列）**：
   - 裝置選擇下拉選單（`Select`，由 `scan_storage_devices()` 填入 `Bus.Addr | VID:PID | Protocol | sdX/sgX`，搭配 `Refresh` 按鈕；**不支援 All-Bus，未選定裝置前 `Start` 按鈕保持停用**）
   - `Start` / `Stop` 錄製開關（快捷鍵 `s`；若目標裝置發生 `PNP remove` 自動優雅停止並於狀態列提示；離線回放模式下停用）
   - `Clear` 清除表格與緩衝（快捷鍵 `c`）
   - `Export` 支援雙格式匯出（皆以 `0600` 權限建立於 `/tmp/uscap_tui_<YYYYMMDD_HHMMSS>.{jsonl,txt}`）：
     - 快捷鍵 `x`：匯出結構化 `.jsonl`；
     - 快捷鍵 `t`：匯出 Bus Hound 對齊純文字 `.txt` 報表（方便直接貼入 Bug Report）。
2. **Layer & Phase Filter Bar（compact 1 行無框按鈕列）**：
   - Layer 快速切換按鈕（`ALL` / `USB` / `SCSI`，快捷鍵 `l` 循環切換）
   - 可點擊切換的精簡 Phase 狀態按鈕（`CTL`, `IN`, `OUT`, `USTS`, `RESET`, `CDB`, `SCSI`, `SENSE`, `SSTS`, `ok`, `SPSTS`, `PNP`）與 `ERR` 錯誤過濾鈕
   - 數字快捷鍵 `1`–`9`、`0` 切換常用 Phase；`a` 全部顯示；`e` 切換「僅顯示錯誤（`is_error=True`）」模式。
3. **Hidden Live Search Bar（預設隱藏零高度）**：
   - 按 `/` 展開即時搜尋輸入列，不分大小寫比對 `desc`、`raw_hex`、`ep` 與 `tag`；按 `Esc` 清除搜尋條件並收合輸入列。
4. **Main Packet Table (`DataTable`)**：
   - 欄位：`Seq | Device | Phase | EP | Tag | Data | Description | Time | Delta`
   - **智慧時間單位**：`Time` / `Delta` 預設自動縮放（`<1ms` 顯示 `us`、`>=1ms` 顯示 `ms`、`>=1s` 顯示 `s`），按 `u` 可即時切換純 `us` 數值模式。
   - **保留上下文錯誤跳轉**：按 `n` / `N` 跳至下一個／上一個 `is_error=True` 封包列，無需隱藏前後正常上下文。
   - **非阻塞批次刷新（Invariant #5）**：
     - `CaptureSession` callback 僅將 `UnifiedPacket` 放入 thread-safe `deque`（有界）；
     - Textual 主執行緒以 `set_interval(0.075, self._flush_pending_packets)`（`75 ms`）批次取出並更新 `DataTable`；絕不在每個封包到達時單獨呼叫 `DataTable.add_row()`。
     - 畫面維持有界顯示列數（預設 `max_table_rows = 5_000`，超出時自動滾動修剪舊列），並提供 Auto-scroll 開關（快捷鍵 `f`）。
   - **收斂高對比配色**：正常列低調易讀（僅 Phase 欄位做語意色標），錯誤列（`is_error=True`）以高對比紅色粗體醒目標記。
5. **Collapsible Bottom Packet Inspector（可按 `i` 收合／展開）**：
   - 選取任一列即時展開：
     - 左欄：Hex + ASCII Dump（`format_hex_ascii_dump()`，預設即時預覽前 `4,096 B`，超過時標註並可按 `v` 切換完整展開；`y` 一鍵複製完整 raw hex）；
     - 緩衝上限：除 `50,000` 筆上限外，同步強制 `128 MB` 位元組總量上限（`MAX_BUFFER_BYTES`），`/` 即時搜尋僅掃描每筆前 `256 B` payload，確保完整 Bulk 擷取下不 OOM 且零卡頓；
     - 右欄：結構化分區高亮（Metadata / Timing 突顯 `urb_latency_us` 與 `late_arrival_us` / Protocol Decoded Fields 突顯 Bus Hound 錯誤對應）。
   - 按 `y` 透過 Textual OSC-52 `copy_to_clipboard()` 一鍵複製選取封包的原始 Hex。
6. **Offline Replay Mode（`uscap tui --open <file.jsonl>`）**：
   - 直接載入既有 `.jsonl` 抓包檔（免接硬體、免 `root`），狀態列標示 `[REPLAY]` 並停用 `Start`，完整支援搜尋、Layer/Phase 過濾、`n`/`N` 跳錯誤、Inspector 檢視、複製與匯出。
7. **Footer / Status Bar**：
   - 顯示目前狀態（`IDLE` / `CAPTURING` / `REPLAY`）、目標裝置／檔名、Layer、時間單位、總封包數、錯誤數、核心丟包數（`dropped`）、封包速率（pkt/s）與狀態通知。

### 2. `.vscode/tasks.json`
- Task 1：`uscap: Launch TUI`（於專屬整合終端執行 `.venv/bin/uscap tui` 或 `uscap tui`）。
- Task 2：`uscap: List USB Storage Devices`（執行 `.venv/bin/uscap list` 或 `uscap list`）。

## Code Style
```python
class UscapApp(App[None]):
    BATCH_INTERVAL_SEC: float = 0.075
    MAX_TABLE_ROWS: int = 5_000

    def __init__(
        self,
        session_factory: Callable[[CaptureConfig], CaptureSession] | None = None,
        device_scanner: Callable[[], list[StorageDevice]] | None = None,
        initial_dev: str | None = None,
    ) -> None: ...
```
- 透過依賴注入（`session_factory`、`device_scanner`）讓 `test_tui.py` 可完整模擬高頻封包串流而無需真實核心權限。

## Testing Strategy
- **Framework**: `pytest` + `pytest-asyncio` + Textual `app.run_test()`（`Pilot`）。
- **測試案例**：
  1. 啟動後正確渲染裝置列表、控制列（未選裝置時 `Start` 停用）、Phase 過濾列與空白表格；
  2. 注入 2,000 筆模擬封包突發（burst）測試：確認批次刷新不會阻塞事件迴圈、表格列數符合上限且 `DataTable` 正確顯示錯誤高亮；
  3. 快捷鍵互動：`e` 切換僅看錯誤、數字鍵隱藏/恢復 Phase、`c` 清空、`x` 匯出合法 `.jsonl`（`0600`）、`t` 匯出對齊 `.txt`（`0600`）；
  4. 選取封包列後 Inspector 正確呈現 Hex+ASCII 與 `details` 欄位（含 `urb_latency_us`）。

## Boundaries
- **Always**: 嚴格遵守 `50–100 ms` 批次刷新（`75 ms`）與有界緩衝；所有協定資料僅讀取 `UnifiedPacket`。
- **Ask first**: 導入 Textual 以外的新前端/終端 UI 框架。
- **Never**: 在背景擷取執行緒直接操作任何 Textual Widget DOM，或對單一封包直接呼叫 `DataTable.add_row()`。

## Success Criteria
1. `uv run pytest tests/unit/test_tui.py` 全數通過。
2. 連續注入 5,000 筆模擬封包時，TUI 按鍵回應延遲 `< 200 ms` 且無未捕捉例外。
3. 實體環境啟動 `uscap tui` 可完成裝置切換、開始／停止擷取、過濾、檢視詳情與匯出 JSONL。

## Out of Scope (Deferred)
- 圖形化波形／延遲直方圖繪製（V2）。

## Open Questions
- 無（規格已定稿）。
