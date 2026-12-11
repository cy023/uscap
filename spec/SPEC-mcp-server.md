# Spec: `mcp-server` — V1

> Module id: `mcp-server` (see [capability-map.md](./capability-map.md))  
> Depends on: `capture-engine`  
> Status: Approved (2026-12-12)

## Objective
建立針對 LLM Context Window 最佳化的 FastMCP 伺服器（`src/uscap/mcp_server.py`，透過 `uscap mcp` 啟動），讓 AI Coding Agent 能夠在有限 token 預算內完成閉環硬體除錯：列舉裝置 → 啟動背景擷取（或執行定時擷取）→ 觸發測試／故障注入 → 停止並取得精簡統計 → 依錯誤／Phase／上下文視窗分頁查詢封包 → 精準解碼 CDB / Sense 定位根因。

## Tech Stack
- **MCP SDK**: `mcp>=1.2`（`mcp.server.fastmcp.FastMCP`，stdio transport）
- **Core Dependencies**: `foundation`（`device`, `models`）、`protocol-codec`（`parser`, `formatter`）、`capture-engine`（`CaptureConfig`, `CaptureSession`）

## Commands
```bash
# 執行 MCP 工具單元與閉環流程測試（免 root、使用 mock CaptureSession）
uv run pytest tests/unit/test_mcp_server.py

# 啟動 FastMCP stdio server（供 AI Agent / IDE 設定連線）
uv run uscap mcp
```

## Project Structure
```text
src/uscap/
├── mcp_server.py       # FastMCP server、SessionRegistry、6 個 MCP 工具與路徑安全驗證
└── cli.py              # 新增 `uscap mcp` 子指令
tests/unit/
└── test_mcp_server.py  # 工具契約、JSONL spillover、分頁上限、context_lines、路徑遍歷防禦、閉環除錯測試
```

## MCP Tool Contracts (`FastMCP("uscap")`)

### 安全與 Context Window 不變量（Invariant #4）
1. 所有完整抓包封包**一律以 `0600` 權限寫入** `/tmp/uscap_<capture_id>.jsonl`（可於測試注入 `storage_dir`），工具回傳值絕不直接傾倒未分頁的完整封包列表。
2. `capture_id` 僅允許 `^[a-zA-Z0-9_-]{1,64}$`，防止任何路徑遍歷（`../`）。
3. `query_packets` 強制套用 `max_packets`（預設 `100`，硬上限 `500`）與 `offset`（預設 `0`）分頁，並回傳 `has_more` 與 `total_matched`。
4. **單一活躍背景擷取**：對齊 Linux `ftrace` `trace_pipe` 單消費者與 `flock` 限制，同時僅允許 `1` 個活躍擷取工作階段（若已有進行中擷取，再次呼叫 `start_capture`/`capture_traffic` 回傳明確衝突錯誤並附上現行 `capture_id`）；伺服器關閉時自動停止並清理背景擷取執行緒。

### Exposed Tools

1. **`list_storage_devices() -> dict`**
   - 呼叫 `scan_storage_devices()`，回傳 `{"count": int, "devices": [StorageDevice.to_dict(), ...]}`。

2. **`start_capture(dev: str, snaplen: int = 64, phases: list[str] | None = None) -> dict`**
   - `dev` 為**必選參數**（接受 `Bus.Addr`、`/dev/sdX`、`/dev/sgX`、`VID:PID`，不支援 All-Bus）。
   - 啟動非阻塞背景 `CaptureSession`，自動產生 `capture_id`（例如 `cap_<hex8>`），將完整串流以 `0600` 權限寫入 `/tmp/uscap_<capture_id>.jsonl`。
   - 回傳：`{"capture_id": str, "jsonl_path": str, "target": {"dev": str, "bus": int, "addr": int, "protocol": str}, "snaplen": int, "status": "running"}`。
   - 用途：讓單一 AI Agent 能在 `start_capture` 與 `stop_capture` 之間執行 `SG_IO` 測試腳本或 `fio`。

3. **`stop_capture(capture_id: str) -> dict`**
   - 停止指定工作階段並 flush JSONL，回傳精簡摘要（不含全量封包）：
     ```json
     {
       "capture_id": "cap_a1b2c3d4",
       "jsonl_path": "/tmp/uscap_cap_a1b2c3d4.jsonl",
       "status": "stopped",
       "duration_ms": 2150.4,
       "total_packets": 1482,
       "error_count": 3,
       "dropped_packets": 0,
       "phase_counts": {"CDB": 420, "IN": 418, "ok": 418, "SCSI": 1, "SENSE": 1, "USTS": 1},
       "error_preview": [
         {"seq": 912, "phase": "USTS", "desc": "-32 EPIPE (STALL)", "rel_us": 1240115.0}
       ]
     }
     ```
   - `error_preview` 最多只包含前 10 筆錯誤摘要。

4. **`capture_traffic(dev: str, duration: float = 5.0, snaplen: int = 64, phases: list[str] | None = None) -> dict`**
   - `dev` 為**必選參數**；便利型定時阻塞擷取：`start_capture(dev=dev, ...)` → 等待 `duration`（上限 `60.0` 秒，避免 MCP tool timeout）→ `stop_capture`，回傳與 `stop_capture` 相同結構的精簡摘要。

5. **`query_packets(capture_id: str, phases: list[str] | None = None, only_errors: bool = False, search: str | None = None, context_lines: int = 5, max_packets: int = 100, offset: int = 0) -> dict`**
   - 串流讀取 `/tmp/uscap_<capture_id>.jsonl`：
     - 先找出同時符合 `phases`（若提供）、`only_errors` 與 `search`（若提供，不分大小寫比對 `desc` 或 `raw_hex`，例如 `"READ(10)"`、`"STALL"`、`"3a 00"`）的目標封包索引集合；
     - 針對每筆命中封包展開前後 `context_lines`（上限 `50`）筆封包並依 `seq` 去重排序，命中封包加上 `"matched": true` 標記以利 LLM 區分上下文與目標事件；
     - 依 `offset` 與 `min(max_packets, 500)` 切片回傳：
       ```json
       {
         "capture_id": "cap_a1b2c3d4",
         "total_matched_hits": 2,
         "total_with_context": 14,
         "offset": 0,
         "returned": 14,
         "has_more": false,
         "packets": [...]
       }
       ```

6. **`analyze_scsi_cdb(hex_str: str, hint: str | None = None) -> dict`**
   - 呼叫 `protocol-codec` 的 `auto_decode()`（支援 CDB、Sense、BOT CBW/CSW、UASP IU、或透過 `hint="errno"` 解析負數 USB 錯誤碼），回傳 `{"kind": str, "summary": str, "is_error": bool, "details": {...}, "raw_hex": str}`。

## Code Style
```python
CAPTURE_ID_RE = re.compile(r"^[a-zA-Z0-9_-]{1,64}$")
DEFAULT_MAX_PACKETS = 100
HARD_MAX_PACKETS = 500
MAX_DURATION_SEC = 60.0
```
- 所有錯誤（如無效 `capture_id`、未知 `Phase`、權限不足）回傳清楚的結構化錯誤訊息或 `ValueError`，不外洩系統路徑或未預期 stack trace。

## Testing Strategy
- **Framework**: `pytest`（`tests/unit/test_mcp_server.py`）。
- **測試案例**：
  1. `list_storage_devices` 回傳格式驗證；
  2. 閉環流程測試：`start_capture(dev="1.12")` → 模擬寫入 300 筆封包（含第 150 筆 `USTS -32` + `SCSI 02` + `SENSE 05/20/00`）→ `stop_capture` 驗證精簡摘要不含 300 筆全量封包且 JSONL 權限為 `0600` → `query_packets(only_errors=True, context_lines=3)` 與 `query_packets(search="STALL")` 精準撈出目標與上下文；
  3. 並發衝突與分頁測試：重複呼叫 `start_capture` 回傳活躍衝突錯誤；`max_packets=10`、`offset=10`、`has_more` 正確性，以及 `max_packets=9999` 強制截斷為 `500`；
  4. `capture_traffic` 必選 `dev`、定時抓包與 `duration > 60` 防呆檢查；
  5. 安全測試：`capture_id="../etc/passwd"` 被拒絕；
  6. `analyze_scsi_cdb` 對 CDB / Sense / CBW / CSW / invalid hex 之回傳測試。

## Boundaries
- **Always**: 嚴格執行 `/tmp/uscap_<id>.jsonl` 落盤與 `max_packets`/`offset` 分頁；驗證 `capture_id` 格式。
- **Ask first**: 新增額外 MCP 工具或變更工具參數名稱。
- **Never**: 在 `capture_traffic` 或 `stop_capture` 回傳未分頁的完整封包陣列；在 MCP 工具中直接執行任意 shell 指令或 `SG_IO` 寫入操作。

## Success Criteria
1. `uv run pytest tests/unit/test_mcp_server.py` 全數通過。
2. `uscap mcp` 可正常以 stdio 模式啟動並列出 6 個工具之 JSON Schema。
3. 端到端閉環驗證：AI Agent 透過 `start_capture` → 執行 `sg_fault_inject.py` → `stop_capture` → `query_packets(only_errors=True, context_lines=5)` → `analyze_scsi_cdb`，能在單一 context 視窗內準確定位根因 Sense Key / ASC / ASCQ 或 USB `USTS`。

## Out of Scope (Deferred)
- HTTP / SSE 遠端網路傳輸模式與認證授權（V1 僅支援本機 stdio transport，V2 評估）。
- 自動清理超過 N 小時的 `/tmp/uscap_*.jsonl` 排程器（V2；V1 提供簡單上限或手動清理）。

## Open Questions
- 無（規格已定稿）。
