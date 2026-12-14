# Spec: `capture-engine` — V1

> Module id: `capture-engine` (see [capability-map.md](./capability-map.md))  
> Depends on: `foundation`, `protocol-codec`  
> Status: Approved (2026-12-12)

## Objective
建置 `uscap` 核心雙層擷取與時間軸對齊引擎（`capture.py`），同時讀取 Linux `usbmon` binary 介面（`/dev/usbmon<N>`）、隔離 `tracefs` SCSI 事件（`/sys/kernel/tracing/instances/uscap/trace_pipe`）與輕量 `AF_NETLINK` 熱插拔事件（`PNP`），透過 `CLOCK_REALTIME ↔ CLOCK_MONOTONIC` 成對校準與短視窗重排，輸出統一排序的 `UnifiedPacket` 串流至有界 Ring Buffer 與可選 JSONL 檔案；並提供 `uscap cap` CLI 與安全的 `SG_IO` 唯讀錯誤注入驗證腳本。

## Tech Stack
- **Language**: Python `>=3.10`（`struct`、`fcntl.ioctl`、`mmap`、`socket`、`threading`、`heapq`、`collections.deque`、`time.clock_gettime_ns`）
- **Dependencies**: `foundation`（`models`, `device`）、`protocol-codec`（`parser`, `formatter`）
- **Kernel Interfaces**:
  - `/dev/usbmon<N>` binary API（`usbmon_packet` 64-byte header，`MON_IOCX_MFETCH` + `mmap`、`MON_IOCG_STATS`，並支援 mock stream 注入）
  - `/sys/kernel/tracing/instances/uscap/trace_pipe`（`trace_clock=mono`）
  - `AF_NETLINK` / `NETLINK_KOBJECT_UEVENT`（標準函式庫，零額外依賴）

## Commands
```bash
# 離線單元測試（使用 mock binary usbmon、mock ftrace 行與 clock 校準測試，免 root）
uv run pytest tests/unit/test_capture.py

# 即時雙層擷取 CLI（必選 --dev；需先執行 setup_env.sh 具備雙層權限）
uv run uscap cap --dev 1.12 --phases CDB,IN,OUT,SENSE,USTS,RESET --format table
uv run uscap cap --dev /dev/sda --format jsonl --output /tmp/cap_sda.jsonl --duration 5
uv run uscap cap --dev 0781:5583 --snaplen 64 --wide

# 實體硬體唯讀錯誤注入驗證（opt-in，絕不寫入磁碟資料）
uv run python tests/hardware/sg_fault_inject.py --sg /dev/sg0 --mode invalid-cdb --confirm
uv run pytest -m hardware tests/hardware/
```

## Project Structure
```text
src/uscap/
├── capture.py            # ClockCalibrator、UsbmonReader、FtraceScsiReader、NetlinkPnpReader、
│                         # MonotonicMerger、CaptureConfig、CaptureSession
└── cli.py                # 新增 `uscap cap` 子指令
tests/
├── unit/
│   └── test_capture.py   # Mock binary usbmon packet、ftrace 7.0 輸出、時間校準、snaplen 保護、
│                         # 跨執行緒重排、BOT REQUEST SENSE 關聯、JSONL spillover 測試
└── hardware/
    └── sg_fault_inject.py# 安全唯讀 SG_IO 錯誤注入腳本（觸發 CHECK CONDITION + SENSE）
```

## Core Design Contracts

### 1. 時間軸校準與重排（`ClockCalibrator` + `MonotonicMerger`）
- **核心事實**：Linux `usbmon` binary 的 `ts_sec` / `ts_usec` 取自 `ktime_get_real_ts64()`（`CLOCK_REALTIME`），而 `ftrace`（`trace_clock=mono`）取自 `CLOCK_MONOTONIC`。
- **成對校準法（Paired Sandwich Calibration）**：
  ```python
  m1 = time.clock_gettime_ns(time.CLOCK_MONOTONIC)
  r = time.clock_gettime_ns(time.CLOCK_REALTIME)
  m2 = time.clock_gettime_ns(time.CLOCK_MONOTONIC)
  offset_us = ((m1 + m2) // 2 - r) // 1000
  ```
  `usbmon_mono_us = (pkt.ts_sec * 1_000_000 + pkt.ts_usec) + offset_us`。
- 每 5 秒重測一次偏移，僅在偵測到 NTP 步進（偏移變化 `> 500 µs`）時平滑更新，避免微小量測雜訊引入抖動。
- **跨執行緒重排視窗**：`MonotonicMerger` 以最小堆積（`heapq`）暫存事件 `reorder_window_ms = 25.0`（可設定），依 `ts_us` 排序後搭配單調高水位護欄（避免遲到封包造成負 `delta_us`，並於 `details["late_arrival_us"]` 保留實際遲到微秒數）賦予單調遞增 `seq`、計算 `rel_us` 與 `delta_us`；結束擷取時完整 flush 堆積內剩餘封包。

### 2. `usbmon` Binary 封包解構與 `snaplen` 保護
- 明確以 `struct.Struct("<QBBBBHbbqiiII8siiII")`（64 bytes，對齊 Linux 64-bit `struct usbmon_packet`）解析 binary 事件。
- 配對 URB Submit (`'S'`) 與 Complete (`'C'`)／Error (`'E'`) 事件（依 `urb_id` 與 `epnum`），採 **Bus Hound 風格單列合併**：
  - `OUT` 封包保留 `'S'` 階段的送出資料，`IN` / `CTL` 封包取 `'C'` 階段的回傳資料與狀態；於 `'C'` 完成時輸出 **1 筆 `UnifiedPacket`**，並於 `details["urb_latency_us"]` 記錄 `complete_ts - submit_ts` 耗時。
  - 停止擷取時若仍有尚未收到 `'C'` 的孤兒 `'S'`（例如裝置卡死未回呼），flush 並標記 `details["urb_state"] = "pending"`（`is_error=True`），避免遺漏卡死請求。
  - **標頭絕不截斷（Invariant #3）**：
    - `CTL` 8-byte Setup packet 完整保留；
    - BOT `CBW`（31 bytes，`55 53 42 43`）與 `CSW`（13 bytes，`55 53 42 53`）完整保留；
    - UASP Command / Sense / Response IU 完整保留；
    - BOT `REQUEST SENSE`（opcode `0x03`）之後對應的 Bulk-IN Sense payload（上限 252 bytes）完整保留並以 `decode_sense()` 解碼；
    - 其餘 Bulk/Isoc Data payload（`IN`/`OUT`/`ISOC`）在 CLI/TUI 預設保留完整資料（`snaplen=None`，並自動將 `usbmon` ring buffer 擴展至 `8 MB`、以 `data.hex(" ")` C 層轉碼、搭配 `max_buffer_bytes = 128 MB` 位元組上限防 OOM）；指定 `snaplen >= 0`（如 MCP 預設 `64`）時則截斷至指定位元組數，並於 `full_len` 記錄原始長度。
  - **BOT 交易狀態追蹤與 UASP IU 狀態對應**：
    - `UsbmonReader` 針對每個 BOT 裝置維護輕量狀態（`active_cbw_tag`、`active_cbw_opcode`、`active_cbw_dir`）：
      1. 收到 31B `CBW` 時記錄 `tag` 與內嵌 `opcode`（例如 `0x03 REQUEST SENSE`），使後續 Data Stage（`IN`/`OUT`）與任何資料階段 `USTS -32 (EPIPE)` 皆自動帶上同一 `tag`；
      2. 當 `active_cbw_opcode == 0x03 (REQUEST SENSE)` 時，後續 Bulk-IN 資料階段**絕不套用 `snaplen` 截斷**，並直接以 `decode_sense()` 產出/標註完整原始 Sense 位元組（對應 Linux `usb-storage` BOT Auto-Sense 流程）；
      3. 收到 13B `CSW` 時清除該交易狀態：若 `bCSWStatus == 0x00` 為正常 `IN`（`CSW Passed`）；若 `bCSWStatus == 0x01`（Command Failed）或 `0x02`（Phase Error，BOT §5.3.4 需 Reset Recovery）或 `dCSWTag != active_cbw_tag`，標示為 `SPSTS`（`is_error=True`）。
    - 針對 UASP 裝置（`protocol == "UASP"`）：
      1. 辨識 `Command IU (0x01)`、`Sense IU (0x03)`、`Response IU (0x04)`、`Task Mgmt IU (0x05)` 並擷取 big-endian `tag`；
      2. `Sense IU` 若 `status == 0x00` 且 `sense_len == 0` 視為正常完成（`IN` / `is_error=False`），**不誤判為錯誤**；若 `status != 0x00` 或 `sense_len > 0`，則於 USB 層標記錯誤並解碼完整內嵌 Sense buffer；
      3. `Response IU` 非成功碼標示為 `SPSTS`；`Task Mgmt IU` 若為 `LOGICAL_UNIT_RESET (0x08)` / `I_T_NEXUS_RESET (0x10)` 標示為 `RESET`。
    - 通用 USB 狀態與重置規則：
      - `status != 0`（且非 `-EINPROGRESS`）標示 `USTS`（`is_error=True`）並以 `decode_usb_errno()` 解碼；
      - EP0 `SET_FEATURE(PORT_RESET)` 或 BOT `BULK_ONLY_MASS_STORAGE_RESET (0xFF)` 標示為 `RESET`（`is_error=True`）；`CLEAR_FEATURE(ENDPOINT_HALT)` 保留於 `CTL` 並於 `desc` 明確標註受解除 STALL 之 Endpoint。
  - 讀取 `MON_IOCG_STATS` 回報核心層 `dropped` 封包計數。

### 3. `ftrace` SCSI 讀取器與單一擷取鎖（`FtraceScsiReader`）
- 預設讀取 `/sys/kernel/tracing/instances/uscap/trace_pipe`（支援 fallback `/sys/kernel/debug/tracing/instances/uscap/trace_pipe` 與 `trace_dir` 注入）。
- **單一活躍擷取鎖與乾淨生命週期**：
  - `CaptureSession.start()` 必須先取得非阻塞 `fcntl.flock`（`/tmp/uscap_ftrace.lock`），防止多進程同時搶讀破壞性的 `trace_pipe`；若已被佔用則立即 fail-fast 提示衝突。
  - 若以 `root`（`geteuid() == 0`）直接執行且 `usbmon` 或 `instances/uscap` 尚未初始化，`start()` 會透過 `ensure_root_runtime_ready()` 自動完成最小隔離初始化（不建立群組或 systemd 服務），讓臨時測試機直接 `sudo uscap cap/tui` 即可運作。
  - 取得鎖後清空 `instances/uscap/trace` 緩衝並寫入 `tracing_on = 1`；`stop()` 時寫入 `tracing_on = 0` 並釋放鎖，確保零殘留舊封包與零閒置核心開銷。
- **多 LUN 精準過濾**：若目標選擇器為多 LUN 裝置中的特定 `/dev/sdX` / `/dev/sgX`，`ftrace` 精準過濾至該 `host:channel:id:lun`，`usbmon` 過濾該 USB 裝置並盡力依 BOT `bCBWLUN` / UASP `lun` 比對。
- 完整對齊本機 Linux 7.0 `include/trace/events/scsi.h` 格式：
  - `scsi_dispatch_cmd_start` → 產出 `CDB` 封包（完整 raw CDB hex + `decode_cdb()` + `tag = driver_tag`）。
  - `scsi_dispatch_cmd_done` →
    - `host == DID_OK` 且 `status == SAM_STAT_GOOD` → 產出 `ok` 封包；
    - `status != SAM_STAT_GOOD` → 產出 `SCSI` 封包（`is_error=True`）；
    - `host != DID_OK` → 產出 `SSTS` 封包（若為 `DID_RESET` 標為 `RESET`，`is_error=True`）；
    - 若 `sense=(key=0x.. asc=0x.. ascq=0x..)` 中 `key != 0` → 額外產出 `SENSE` 封包（`is_error=True`，呼叫 `decode_sense_tuple()` 填入 `desc` 與 `details`，`details["source"] = "ftrace"`）。
  - `scsi_dispatch_cmd_timeout` → 產出 `SSTS`（`TIMEOUT`，`is_error=True`）。
  - `scsi_dispatch_cmd_error` → 產出 `SSTS`（`rtn=SCSI_MLQUEUE_*`，`is_error=True`）。
  - `scsi_eh_wakeup` → 產出 `RESET`（`SCSI EH WAKEUP`，`is_error=True`）。

### 4. `PNP` 熱插拔監聽（`NetlinkPnpReader`）
- 使用標準函式庫 `socket.socket(AF_NETLINK, SOCK_RAW, NETLINK_KOBJECT_UEVENT)`，過濾與目標裝置相關（`SUBSYSTEM in {"usb", "scsi", "block"}`）的 `add` / `remove` / `bind` / `unbind` 事件，以 `CLOCK_MONOTONIC` 時間戳產出 `layer="SYS", phase=Phase.PNP` 封包。
- 偵測到目標裝置發生 `PNP remove` 時，將該 `PNP` 事件寫入時間軸後**優雅結束本次擷取**（不做自動 port 重綁，避免狀態機競態與誤綁其他裝置）。

### 5. `CaptureSession` 邊界介面（供 `cli`、`tui`、`mcp-server` 共用）
```python
@dataclass(slots=True)
class CaptureConfig:
    dev: str                            # 必選：支援 "1.12", "/dev/sda", "/dev/sg0", "VID:PID"（不支援 All-Bus）
    phases: set[Phase] | None = None    # None 表示全部 Phase
    snaplen: int | None = None          # None = 完整保留（CLI/TUI 預設）；MCP 預設 64
    max_buffer: int = 50_000
    max_buffer_bytes: int = 128 * 1024 * 1024
    reorder_window_ms: float = 25.0
    jsonl_path: Path | None = None      # 若指定，一律以 0600 權限建立
    enable_pnp: bool = True
    trace_dir: Path | None = None
    lock_path: Path = Path("/tmp/uscap_ftrace.lock")


class CaptureSession:
    def start(self) -> None: ...
    def stop(self) -> CaptureStats: ...
    def snapshot(self) -> list[UnifiedPacket]: ...
    def subscribe(self, callback: Callable[[UnifiedPacket], None]) -> None: ...
    def stats(self) -> CaptureStats: ...
```
- **嚴格雙層 Fail-Fast（無單層降級模式）**：啟動擷取必須同時開通 `/dev/usbmon<N>` 與 `instances/uscap/trace_pipe`（並取得 `flock`）；任一層失敗即立即中止並回傳清楚可操作的錯誤訊息（提示執行 `sudo ./scripts/setup_env.sh`），不提供 `--usb-only` / `--scsi-only` 模式。
- 所有輸出檔案（JSONL spillover / `--output`）一律以 `0600`（僅擁有者可讀）建立。

### 6. 安全唯讀 `SG_IO` 錯誤注入腳本（`tests/hardware/sg_fault_inject.py`）
- 僅支援**非破壞性唯讀模式**：
  - `invalid-cdb`：送出保留無效 opcode（`0xFF`）觸發 `CHECK CONDITION` + `ILLEGAL REQUEST (05/20/00)`；
  - `bad-vpd`：送出 `INQUIRY` 搭配無效 EVPD page `0xFE` 觸發 `INVALID FIELD IN CDB (05/24/00)`；
  - `oob-read`：先 `READ CAPACITY(10)` 取得最大 LBA，再送出超界 `READ(10)` 觸發 `LBA OUT OF RANGE (05/21/00)`。
- 強制要求明確傳入 `--sg /dev/sgX` 與 `--confirm`，絕不自動猜測裝置、絕不送出任何寫入類指令。

## Code Style
- 核心 worker 執行緒一律為 daemon thread 搭配 `threading.Event` 優雅停止，所有檔案描述符以 `try/finally` 或 `contextlib` 確保關閉。
- 禁止在 `cli.py` 中自行解析 `usbmon` 或 `ftrace` 文字。

## Testing Strategy
- **Unit (`tests/unit/test_capture.py`)**：免 root、免硬體，涵蓋：
  1. 64-byte `usbmon_packet` binary unpack 與 S+C 單列合併（`CTL`、`IN`、`OUT`、`USTS`、`urb_latency_us`、孤兒 `S` flush 為 `pending`、BOT `CBW`/`CSW`、`REQUEST SENSE` 不截斷、Bulk Data 依 `snaplen` 截斷）；
  2. Linux 7.0 `ftrace` 真實輸出行解析（`start`、`done` GOOD、`done` CHECK CONDITION + `sense=(key=0x2 asc=0x3a ascq=0x0)`、`timeout`、`error`、`eh_wakeup`）與多 LUN 過濾；
  3. `ClockCalibrator` 偏移換算與 `MonotonicMerger` 亂序事件重排 + `rel_us`/`delta_us` 計算精度；
  4. `flock` 並發衝突拒絕、`trace` 清空與 `tracing_on` 1/0 切換、`PNP remove` 優雅停止、Ring buffer 淘汰與 `0600` JSONL spillover；
  5. `uscap cap` CLI 必選 `--dev` 驗證、雙層 fail-fast 與友善權限錯誤提示。
- **Hardware (`tests/hardware/`)**：標記 `@pytest.mark.hardware`，於接上實體 USB 隨身碟並執行 `setup_env.sh` 後手動執行驗證。

## Boundaries
- **Always**: 維護 `snaplen` 只截斷資料酬載、絕不截斷標頭（CDB/SENSE/CTL/CBW/CSW/UASP IU）之不變量。
- **Ask first**: 修改 `usbmon_packet` binary struct 定義、或新增需要 `root` 的系統依賴。
- **Never**: 在 `sg_fault_inject.py` 加入任何會修改磁碟資料的 SCSI WRITE / FORMAT / UNMAP 指令；在單元測試中存取真實 `/dev/usbmon*` 或 `/sys/kernel/tracing`。

## Success Criteria
1. `uv run pytest tests/unit/test_capture.py` 100% 離線通過。
2. 跨執行緒輸入的模擬 `usbmon`（`CLOCK_REALTIME`）與 `ftrace`（`CLOCK_MONOTONIC`）事件經校準重排後，輸出完全符合單調遞增 `ts_us` 與精確 `delta_us`。
3. 接上實體 USB 隨身碟執行 `uscap cap` + `sg_fault_inject.py --mode invalid-cdb` 時，可完整觀察到對齊的 `CDB → OUT (CBW) → IN/USTS → SCSI → SENSE` 時間序列且無封包遺失。

## Out of Scope (Deferred)
- PcapNG（Wireshark `.pcapng`）格式匯出（V2）。
- 跨重開機持久化背景常駐錄製 daemon（V2）。

## Open Questions
- 無（規格已定稿）。
