# Capability Map: uscap — V1

> Approved: 2026-12-12  
> Workflow: Per-module `Specify → Plan → Tasks → Implement` (all V1 module specs finalized before implementation).

| Module id | Responsibility | Depends on |
|---|---|---|
| `foundation` | 專案骨架（`pyproject.toml`、`scripts/setup_env.sh`）、凍結資料契約（`models.py`：`UnifiedPacket`、`Phase`、`StorageDevice`）、`/sys` USB↔SCSI 裝置拓撲掃描（`device.py`）、CLI 進入點與 `uscap list` | — |
| `protocol-codec` | 離線協定解碼器（`parser.py`：SCSI CDB / Sense / USB `errno` / BOT `CBW`-`CSW` / UASP tag）、輸出排版與序列化（`formatter.py`：Table / JSONL）、`uscap decode` | `foundation` |
| `capture-engine` | 雙層核心擷取引擎（`capture.py`：binary `/dev/usbmon<N>` + `ftrace` SCSI tracepoints + 時間軸對齊重排 + Ring Buffer / JSONL spillover）、`uscap cap`、`SG_IO` 錯誤注入測試腳本 | `foundation`, `protocol-codec` |
| `tui` | Textual 互動終端監控介面（`tui.py`、`uscap tui`：批次更新表格、Phase 即時過濾、錯誤高亮、Hex+ASCII 與欄位檢視、匯出、VS Code task） | `capture-engine` |
| `mcp-server` | FastMCP 伺服器（`mcp_server.py`、`uscap mcp`：`/tmp` JSONL 暫存、分頁查詢 `query_packets`、裝置列舉、擷取生命週期、離線 CDB/Sense 解析） | `capture-engine` |

## Build Order

```text
foundation → protocol-codec → capture-engine → tui, mcp-server
```

## Module Spec Index

| Module id | Spec Path | Status |
|---|---|---|
| `foundation` | [SPEC-foundation.md](./SPEC-foundation.md) | Approved (2026-12-12) |
| `protocol-codec` | [SPEC-protocol-codec.md](./SPEC-protocol-codec.md) | Approved (2026-12-12) |
| `capture-engine` | [SPEC-capture-engine.md](./SPEC-capture-engine.md) | Approved (2026-12-12) |
| `tui` | [SPEC-tui.md](./SPEC-tui.md) | Approved (2026-12-12) |
| `mcp-server` | [SPEC-mcp-server.md](./SPEC-mcp-server.md) | Approved (2026-12-12) |

## Boundary Interfaces

- `foundation` owns `UnifiedPacket`, `Phase`, `StorageDevice`, and `scan_storage_devices()`.
- `protocol-codec` owns pure decode/format functions operating on bytes / `UnifiedPacket` (`decode_cdb`, `decode_sense`, `decode_usb_errno`, `decode_cbw`, `decode_csw`, `TableFormatter`, `JsonlFormatter`).
- `capture-engine` owns `CaptureConfig`, `CaptureSession` (async/threaded producer emitting ordered `UnifiedPacket` records into a bounded ring buffer + optional JSONL sink), consumed identically by `cli.py`, `tui.py`, and `mcp_server.py`.
