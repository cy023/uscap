# Spec: `protocol-codec` — V1

> Module id: `protocol-codec` (see [capability-map.md](./capability-map.md))  
> Depends on: `foundation`  
> Status: Approved (2026-12-12)

## Objective
建立純 Python、零核心依賴的離線協定解碼引擎（`parser.py`）與雙格式輸出器（`formatter.py`），並掛載 `uscap decode` CLI 子指令。讓開發者與自動化腳本能將原始 Hex 位元組與錯誤碼精確轉譯為人類與 LLM 皆易讀的結構化欄位與 Bus Hound 風格對齊表格／JSONL。

## Tech Stack
- **Language**: Python `>=3.10`（純標準函式庫 + `rich` 表格渲染 + `foundation.models`）
- **Test Framework**: `pytest`（100% 離線 fixture 向量測試）

## Commands
```bash
# 執行協定解碼與排版單元測試
uv run pytest tests/unit/test_parser.py tests/unit/test_formatter.py

# 離線解碼 CLI
uv run uscap decode "12 00 00 00 24 00"
uv run uscap decode "70 00 02 00 00 00 00 0a 00 00 00 00 3a 00"
uv run uscap decode --type cbw "55 53 42 43 01 00 00 00 24 00 00 00 80 00 06 12 00 00 00 24 00 00 00 00 00 00 00 00 00 00 00"
uv run uscap decode --type errno -32
uv run uscap decode --json "28 00 00 00 01 00 00 00 08 00"
```

## Project Structure
```text
src/uscap/
├── parser.py        # SCSI CDB / Sense (Fixed, Descriptor, ftrace 3-tuple) / USB errno / BOT CBW-CSW / UASP IU / USB Control Setup 解碼器
├── formatter.py     # TableFormatter（Bus Hound 對齊含 Δt）、JsonlFormatter、Hex+ASCII dump 輔助函式
└── cli.py           # 新增 `uscap decode` 子指令
tests/unit/
├── test_parser.py   # 每一項協定規則皆有獨立 hex 測試向量與邊界條件測試
└── test_formatter.py# 表格對齊、snaplen 省略號、Delta(us) 格式、JSONL 往返測試
```

## Decoder & Formatter Contracts

### 1. `parser.py` 公開 API
所有解碼函式皆回傳不可變的 `DecodedInfo(summary: str, details: dict[str, str], is_error: bool = False, extra: dict[str, Any] = ...)`，方便同時寫入 `UnifiedPacket.desc` 與 `UnifiedPacket.details`：

- `parse_hex_bytes(hex_str: str) -> bytes`：容錯解析空白、冒號、逗號、`0x` 前綴與換行。
- `decode_cdb(data: bytes) -> DecodedInfo`：
  - 涵蓋 SCSI SPC/SBC 核心 Opcode：
    - `0x00 TEST UNIT READY`、`0x03 REQUEST SENSE`、`0x12 INQUIRY`（解析 `EVPD`、`Page Code`、`Alloc Len`）、`0x1A MODE SENSE(6)`、`0x1B START STOP UNIT`、`0x25 READ CAPACITY(10)`、`0x28 READ(10)`（解析 `LBA`、`Blocks`）、`0x2A WRITE(10)`（解析 `LBA`、`Blocks`）、`0x35 SYNCHRONIZE CACHE(10)`、`0x42 UNMAP`、`0x5A MODE SENSE(10)`、`0x88 READ(16)`（64-bit `LBA`、`Blocks`）、`0x8A WRITE(16)`、`0x9E SERVICE ACTION IN(16)`（辨識 `0x10 READ CAPACITY(16)`）、`0xA0 REPORT LUNS`、`0x85 ATA PASS-THROUGH(16)`、`0xA1 ATA PASS-THROUGH(12)`。
  - 未知 Opcode 優雅降級為 `UNKNOWN_CMD (0xXX)`，不拋出例外。
- `decode_sense(data: bytes) -> DecodedInfo` 與 `decode_sense_tuple(sense_key: int, asc: int, ascq: int) -> DecodedInfo`：
  - 支援 **Fixed Format**（response code `0x70` / `0x71`，至少 14 bytes 取 ASC/ASCQ，短封包安全回退）與 **Descriptor Format**（`0x72` / `0x73`）。
  - 內建完整 16 個 Sense Key 名稱（`0x00 NO SENSE` ~ `0x0F RESERVED`）與常見 ASC/ASCQ 對照表（含 `02/3A/00 MEDIUM NOT PRESENT`、`05/20/00 INVALID COMMAND OPERATION CODE`、`05/21/00 LBA OUT OF RANGE`、`05/24/00 INVALID FIELD IN CDB`、`06/28/00 NOT READY TO READY CHANGE`、`06/29/00 POWER ON/RESET`、`03/11/00 UNRECOVERED READ ERROR`、`07/27/00 WRITE PROTECTED`、`0B/4E/00 OVERLAPPED COMMANDS` 等）。
  - `decode_sense_tuple()` 供 `capture-engine` 直接轉譯 `ftrace` 的 `sense=(key=0x.. asc=0x.. ascq=0x..)`，確保與 raw bytes 解碼格式一致。
- `decode_usb_errno(status: int) -> DecodedInfo`：
  - 轉譯負數 Linux USB URB status，並於 `details["usb_meaning"]` / `details["bushound_equiv"]` 標註對應之 USB 規格與 Bus Hound 語意（降低跨工具除錯的心智轉換成本）：
    - `0` → `OK`
    - `-32` → `EPIPE (STALL)`（`USBD_STATUS_STALL_PID` — 端點回傳 STALL，BOT 錯誤常見）
    - `-110` → `ETIMEDOUT`（`USBD_STATUS_TIMEOUT` — 裝置未於時限內回應）
    - `-71` → `EPROTO`（`USBD_STATUS_XACT_ERROR` — bitstuff / 封包格式 / 實體傳輸錯誤）
    - `-84` → `EILSEQ`（`USBD_STATUS_CRC` — CRC 校驗錯誤或無回應）
    - `-75` → `EOVERFLOW`（`USBD_STATUS_BABBLE_DETECTED` — 裝置回傳超出預期長度）
    - `-104` → `ECONNRESET`（`USBD_STATUS_CANCELED` — URB 被 async unlink / 取消）
    - `-2` → `ENOENT`（`USBD_STATUS_CANCELED` — URB 被同步 unlink）
    - `-108` → `ESHUTDOWN`（`STATUS_DEVICE_NOT_CONNECTED` — 裝置或主機控制器已關閉／移除）
    - `-19` → `ENODEV`（`STATUS_DEVICE_NOT_CONNECTED` — 裝置已斷開）
    - `-121` → `EREMOTEIO`（`SHORT_PACKET` — 實際回傳位元組少於請求長度）
    - `-115` → `EINPROGRESS`（URB 仍在處理中）
- `decode_usb_setup(setup: bytes) -> DecodedInfo`：
  - 解碼 8-byte EP0 Setup packet（`<BBHHH`：`bmRequestType`, `bRequest`, `wValue`, `wIndex`, `wLength`），涵蓋標準 USB Ch.9（`GET_DESCRIPTOR`、`SET_ADDRESS`、`SET_CONFIGURATION`、`SET_INTERFACE`（BOT/UASP altsetting 切換）、`CLEAR_FEATURE(ENDPOINT_HALT)`（`bmRequestType=0x02, bRequest=0x01, wValue=0x0000`，BOT STALL 恢復關鍵請求））、Hub `SET_FEATURE(PORT_RESET)`、以及 BOT Class-Specific 請求 `BULK_ONLY_MASS_STORAGE_RESET`（`bmRequestType=0x21, bRequest=0xFF`）與 `GET_MAX_LUN`（`bmRequestType=0xA1, bRequest=0xFE`）。
- `decode_cbw(data: bytes) -> DecodedInfo | None`（31 bytes，對齊 `linux/usb/storage.h` `struct bulk_cb_wrap` `<IIIBBB16s`，signature `55 53 42 43` / `0x43425355`）：
  - 解析 `dCBWTag`（little-endian u32）、`dCBWDataTransferLength`、`direction`（`bmCBWFlags & 0x80` → `IN`/`OUT`）、`bCBWLUN`（低 4-bit）、`bCBWCBLength`（1..16），並遞迴呼叫 `decode_cdb()` 解碼內嵌 `CBWCB[:bCBWCBLength]`。
- `decode_csw(data: bytes) -> DecodedInfo | None`（13 bytes，對齊 `struct bulk_cs_wrap` `<IIIB`，signature `55 53 42 53` / `0x53425355`）：
  - 解析 `dCSWTag`、`dCSWDataResidue`、`bCSWStatus`（`0x00 Command Passed`、`0x01 Command Failed`、`0x02 Phase Error`），當 `bCSWStatus != 0` 標記 `is_error=True`。
- `decode_uasp_iu(data: bytes) -> DecodedInfo | None`（對齊 `linux/usb/uas.h`，注意 UASP `tag` 與 `len` 皆為 **big-endian `>H`**，與 BOT 相反）：
  - `0x01 Command IU`（`>= 32` bytes）：解析 `tag`、`prio_attr`、`additional_cdb_len`、`lun[8]`，並遞迴呼叫 `decode_cdb()` 解碼 `data[16 : 32 + additional_cdb_len]`。
  - `0x03 Sense IU`（`>= 16` bytes，`struct sense_iu`）：解析 `tag`、`status_qual`、`status`（offset 6，SAM status byte）、`sense_len`（offset 14，`>H`）。**關鍵規範語意**：UASP 下每一筆正常指令完成都會回傳 `Sense IU (status=0x00, sense_len=0)`，此時 `is_error=False`（代表 `GOOD`）；僅當 `status != 0x00` 或 `sense_len > 0` 時才標記 `is_error=True` 並遞迴呼叫 `decode_sense(data[16 : 16 + sense_len])`。
  - `0x04 Response IU`（`>= 8` bytes）：解析 `tag`、`response_code`（offset 7：`0x00 TMF_COMPLETE` 與 `0x08 TMF_SUCCEEDED` 為正常，其餘 `0x02 INVALID_IU`、`0x04 NOT_SUPPORTED`、`0x05 TMF_FAILED`、`0x09 INCORRECT_LUN`、`0x0A OVERLAPPED_TAG` 標記 `is_error=True`）。
  - `0x05 Task Management IU`（`>= 16` bytes）：解析 `tag`、`function`（`0x01 ABORT_TASK`、`0x08 LOGICAL_UNIT_RESET`、`0x10 I_T_NEXUS_RESET` 等）、`task_tag`、`lun`。
  - `0x06 Read Ready IU` / `0x07 Write Ready IU`（4 bytes，USB 2.0 UASP 專用）：解析 `tag`。
- `auto_decode(data: bytes, hint: str | None = None) -> DecodedInfo`：
  - 供 `uscap decode` 與 MCP `analyze_scsi_cdb` 使用：未指定 `hint` 時依序自動偵測 `CBW` → `CSW` → `Sense (0x70..0x73)` → `CDB`。

### 2. `formatter.py` 公開 API
- `format_hex_grouped(raw_hex: str, max_bytes: int = 16, full_len: int | None = None) -> str`：
  - 以每 4 bytes 雙空白分組（如 `28 00 00 00  00 00 00 00  08 00`）；當 `full_len` 大於顯示長度時附加 `...`。
- `format_hex_ascii_dump(raw_hex: str, width: int = 16) -> str`：
  - 產生標準 Offset + Hex + 可列印 ASCII 檢視區塊（供 CLI 詳情與 TUI Inspector 共用）。
- `TableFormatter`：
  - 欄位：`Device | Phase | Data | Description | Time(us) | Delta(us)`（`wide=True` 時額外顯示 `EP | Tag`）。
  - 支援純文字對齊（適合 pipe / log）與 `rich` 彩色樣式（`is_error=True` 標紅、`ok` 標綠）。
- `JsonlFormatter`：
  - `format_packet(pkt: UnifiedPacket) -> str`（單行 compact JSON）。
  - `parse_line(line: str) -> UnifiedPacket`（反序列化，供 MCP `query_packets` 與匯入使用）。

## Code Style
```python
@dataclass(slots=True, frozen=True)
class DecodedInfo:
    kind: str
    summary: str
    details: dict[str, str] = field(default_factory=dict)
    is_error: bool = False
    tag: int | None = None
```
- 所有解碼器皆為純函式（Pure Functions），無全域可變狀態、無 I/O，截斷或畸形位元組絕不引發未捕捉例外（回傳帶錯誤註記的 `DecodedInfo` 或 `None`）。

## Testing Strategy
- **Framework**: `pytest`（`tests/unit/test_parser.py`、`tests/unit/test_formatter.py`）。
- **Fixture 覆蓋要求**：
  - 每個 CDB opcode（`INQUIRY`、`TUR`、`READ(10/16)`、`WRITE(10/16)`、`UNMAP`、`MODE SENSE(6/10)`、`REQUEST SENSE`、`SYNC CACHE(10)`、`READ CAPACITY(10/16)`）皆有獨立向量測試。
  - Fixed 與 Descriptor Sense 格式、短封包邊界、`decode_sense_tuple` 測試。
  - 全部常見 USB `errno` 與未知負數錯誤碼測試。
  - BOT `CBW`（含內嵌 `READ(10)` / `INQUIRY`）與 `CSW`（Passed / Failed / Phase Error）測試。
  - UASP Command IU（含內嵌 CDB）與 Sense IU（含內嵌 Sense buffer）測試。
  - `TableFormatter` 對齊寬度、`Delta(us)` 計算呈現、`JsonlFormatter` 序列化／反序列化往返測試。
  - `uscap decode` CLI 測試（auto-detect、`--type`、`--json`、非法 hex 回傳非零 exit code）。

## Boundaries
- **Always**: 針對每條新增的協定規則先補上對應的 hex fixture 測試。
- **Ask first**: 更改 `TableFormatter` 預設欄位順序或 JSONL schema 鍵名。
- **Never**: 在解碼器內對不合法或短於規格長度的 bytes 拋出 `IndexError` / `struct.error` 造成擷取流程中斷。

## Success Criteria
1. `uv run pytest tests/unit/test_parser.py tests/unit/test_formatter.py` 全數通過。
2. `uscap decode "12 00 00 00 24 00"` 正確輸出 `INQUIRY` 及 `Allocation Length = 36`。
3. `uscap decode "70 00 02 00 00 00 00 0a 00 00 00 00 3a 00"` 正確輸出 `NOT READY / MEDIUM NOT PRESENT`。
4. `JsonlFormatter` 往返序列化 `UnifiedPacket` 不遺失任何欄位。

## Out of Scope (Deferred)
- 完整 T10 SPC/SBC 數百筆 ASC/ASCQ 字典自動生成（V1 收錄最常見約 40 筆儲存／USB 錯誤碼，其餘顯示十六進位碼 `ASC=0xXX ASCQ=0xYY`）。
- Vendor-specific SCSI opcode（`0xC0–0xFF`）客製化外掛解碼器（V2）。

## Open Questions
- 無（規格已定稿）。
