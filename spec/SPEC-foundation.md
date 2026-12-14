# Spec: `foundation` — V1.1

> Module id: `foundation` (see [capability-map.md](./capability-map.md))  
> Status: Approved (V1: 2026-12-12; V1.1: 2026-12-14 — packaged `uscap setup` + opt-in `--persist` + root auto-bootstrap)

## Objective
建立 `uscap` 專案基礎骨架、凍結全專案單一真相來源（Single Source of Truth）資料契約 `models.py`、提供安全的 Linux 核心追蹤權限初始化腳本 `scripts/setup_env.sh`，並實作 `/sys` USB↔SCSI 裝置拓撲掃描器（`device.py`）與 `uscap list` 指令。

完成後，使用者執行 `uscap list` 即可準確辨識本機連接的 USB Mass Storage 裝置（`VID:PID`、`Bus.Addr`、USB Port 路徑、`/dev/sdX`、`/dev/sgX` 與 `BOT`/`UASP` 協定），且下游所有模組皆能直接依賴凍結的資料模型開發。

## Tech Stack
- **Language**: Python `>=3.10`（相容本機 Python `3.14.4`）
- **Build Backend**: `hatchling`（標準 PEP 621 `pyproject.toml`，支援 `uv` 與 `python3 -m venv` + `pip`）
- **Core Dependencies**: `typer>=0.12`, `rich>=13.7`, `textual>=0.80`, `mcp>=1.2`
- **Dev Dependencies**: `pytest>=8.0`, `pytest-asyncio>=0.24`, `ruff>=0.6`
- **System Script**: Bash (`scripts/setup_env.sh`)，相容 `tracefs`（`/sys/kernel/tracing`）與 `udev`

## Commands
```bash
# 安裝（優先使用 uv；若系統尚未安裝 uv，可用 venv + pip）
uv venv && uv pip install -e ".[dev]"
# Fallback:
python3 -m venv .venv && .venv/bin/pip install -e ".[dev]"

# 單元測試（免 root、免實體 USB 裝置）
uv run pytest tests/unit/test_models.py tests/unit/test_device.py

# 程式碼風格與靜態檢查
uv run ruff check src/ tests/

# 執行裝置列舉 CLI
uv run uscap list
uv run uscap list --json

# 系統環境與權限初始化（需 root）
sudo ./scripts/setup_env.sh --user "$USER"
sudo ./scripts/setup_env.sh --status
sudo ./scripts/setup_env.sh --teardown
```

## Project Structure
```text
uscap/
├── pyproject.toml                  # PEP 621 專案設定、依賴、console script `uscap = uscap.cli:app`
├── scripts/
│   └── setup_env.sh                # 載入 usbmon、建立 tracefs 隔離 instance、設定 uscap 群組權限
├── src/uscap/
│   ├── __init__.py                 # 套件版本與公開匯出
│   ├── models.py                   # 凍結契約：Phase、Layer、Protocol、UnifiedPacket、StorageDevice
│   ├── device.py                   # /sys/bus/usb/devices ↔ /sys/class/scsi_generic 拓撲掃描器
│   └── cli.py                      # Typer root app（本模組先實作 `uscap list`）
└── tests/
    └── unit/
        ├── test_models.py          # UnifiedPacket / Phase / StorageDevice 序列化與不變量測試
        └── test_device.py          # Mock /sys 目錄樹測試（BOT、UASP、多 LUN、非儲存裝置過濾）
```

## Frozen Data Contracts (`src/uscap/models.py`)

### 1. `Phase` Enum（全部 14 個值，統一命名）
- **USB Layer (`"USB"`)**:
  - `CTL`: Control pipe (EP0) Setup 與資料階段
  - `IN`: Bulk / Interrupt IN 傳輸
  - `OUT`: Bulk / Interrupt OUT 傳輸
  - `ISOC`: Isochronous 傳輸
  - `USTS`: 非零 URB 完成狀態（負數 Linux `errno`）
  - `RESET`: USB Port Reset、BOT Mass Storage Reset（`bRequest=0xFF`）或 SCSI Host Reset（`DID_RESET` / `scsi_eh_wakeup`）
- **SCSI Layer (`"SCSI"`)**:
  - `CDB`: `scsi_dispatch_cmd_start` 派發的完整 Command Descriptor Block
  - `ok`: 正常完成（`DID_OK` 且 `SAM_STAT_GOOD == 0x00`）
  - `SCSI`: 非零 SAM Status（如 `0x02 CHECK CONDITION`、`0x08 BUSY`）
  - `SENSE`: Sense 資料（來自 `ftrace` `key/asc/ascq` 或 USB 層原始 Sense payload）
  - `SSTS`: SCSI Host/Transport 錯誤（`DID_TIME_OUT`、`DID_ERROR`、`scsi_dispatch_cmd_timeout`、`scsi_dispatch_cmd_error`）
  - `SPSTS`: 儲存傳輸協定狀態異常（BOT CSW `bCSWStatus != 0` / signature 錯誤、UASP Response IU 非零狀態）
- **System Layer (`"SYS"`)**:
  - `ERRNO`: 非 URB 的系統／IOCTL 錯誤（對應 Bus Hound 的 `NTSTATUS` 概念）
  - `PNP`: 裝置熱插拔與重新列舉事件（`add` / `remove` / `bind` / `unbind`）

### 2. `UnifiedPacket`（`@dataclass(slots=True)`）
統一時間欄位為 `ts_us`、`rel_us`、`delta_us`：

```python
from __future__ import annotations

from dataclasses import dataclass, field
from enum import StrEnum
from typing import Any, Literal

Layer = Literal["USB", "SCSI", "SYS"]
TransportProtocol = Literal["BOT", "UASP", "UNKNOWN"]


class Phase(StrEnum):
    CTL = "CTL"
    IN = "IN"
    OUT = "OUT"
    ISOC = "ISOC"
    USTS = "USTS"
    RESET = "RESET"
    CDB = "CDB"
    SCSI = "SCSI"
    SENSE = "SENSE"
    SSTS = "SSTS"
    SPSTS = "SPSTS"
    OK = "ok"
    ERRNO = "ERRNO"
    PNP = "PNP"


@dataclass(slots=True)
class UnifiedPacket:
    seq: int
    ts_us: int
    rel_us: float
    delta_us: float
    layer: Layer
    dev: str
    phase: Phase
    raw_hex: str
    full_len: int
    desc: str
    ep: str | None = None
    tag: int | None = None
    details: dict[str, str] = field(default_factory=dict)
    is_error: bool = False

    def to_dict(self) -> dict[str, Any]:
        return {
            "seq": self.seq,
            "ts_us": self.ts_us,
            "rel_us": round(self.rel_us, 3),
            "delta_us": round(self.delta_us, 3),
            "layer": self.layer,
            "dev": self.dev,
            "ep": self.ep,
            "tag": self.tag,
            "phase": self.phase.value,
            "raw_hex": self.raw_hex,
            "full_len": self.full_len,
            "desc": self.desc,
            "details": self.details,
            "is_error": self.is_error,
        }
```

### 3. `StorageDevice`（`@dataclass(slots=True)`）
- 欄位：
  - `vid: str`、`pid: str`、`bus: int`、`addr: int`、`port_path: str`（實體 USB 埠路徑，如 `"1-2.1"`）
  - `usb_speed: str`（從 `/sys/.../speed` 讀取，如 `"480"`, `"5000"`, `"10000"` Mbps）
  - `manufacturer: str`、`product: str`、`serial: str`
  - `interface_subclass: str`（如 `"06"` = SCSI Transparent Command Set）、`interface_protocol: str`（`"50"` = BOT / `"62"` = UASP）
  - `driver: str`（`usb-storage` / `uas` / `""`）、`protocol: TransportProtocol`（依 `driver` 與 `bInterfaceProtocol` 雙重判定：`uas` 或 `0x62` → `"UASP"`；`usb-storage` 或 `0x50` → `"BOT"`；否則 `"UNKNOWN"`）
  - `scsi_host: int | None`、`scsi_luns: list[str]`（如 `["2:0:0:0"]`）、`sd_nodes: list[str]`（如 `["/dev/sda"]`）、`sg_nodes: list[str]`（如 `["/dev/sg0"]`）
- 介面過濾規則：僅收錄 `bInterfaceClass == "08"`（USB Mass Storage Class）或綁定 `usb-storage` / `uas` 驅動之介面（注意：許多現代 USB-NVMe/SATA 外接盒同時提供 altsetting 0 = `0x50` BOT 與 altsetting 1 = `0x62` UASP，掃描器以目前生效介面與實際綁定之驅動為準）。
- 衍生屬性：`vid_pid` (`f"{vid}:{pid}"`)、`dev_id` (`f"{bus}.{addr}"`)、`sd_node`（第一筆或 `None`）、`sg_node`（第一筆或 `None`）。

### 4. `uscap setup`（`src/uscap/setup_env.py`）與 `scripts/setup_env.sh` 行為契約
- 使用獨立 `tracefs` instance：優先 `/sys/kernel/tracing/instances/uscap`（若未掛載則 fallback `/sys/kernel/debug/tracing/instances/uscap`），絕不修改全域 `trace_clock` 或讀取全域 `trace_pipe`。
- 啟用事件：`scsi_dispatch_cmd_start`、`scsi_dispatch_cmd_done`、`scsi_dispatch_cmd_error`、`scsi_dispatch_cmd_timeout`、`scsi_eh_wakeup`。
- 將該 instance 的 `trace_clock` 設為 `mono`、`buffer_percent` 設為 `0`、`tracing_on` 設為 `0`。
- 建立 `uscap` 系統群組並將目標使用者加入群組；設定 `/dev/usbmon*` 權限為 `root:uscap 0640` 並寫入 `/etc/udev/rules.d/99-uscap.rules`（支援 `--no-udev` 跳過持久化規則）；設定 `instances/uscap` 相關檔案群組權限（`trace_pipe` 為 `0640`，`trace` 與 `tracing_on` 為 `0660`，使 `CaptureSession` 可清空殘留緩衝並於抓包起訖開關 `tracing_on`）。
- 預設不安裝 systemd service（維持最小系統侵入）；若使用者明確指定 `uscap setup --persist`，則安裝 `/etc/modules-load.d/uscap.conf` 與 oneshot `uscap-tracefs.service`（開機自動呼叫 `uscap setup --no-udev`）。
- 支援 `--status`（僅讀取檢查，不修改系統）與 `--teardown`（移除 `instances/uscap` 並一併清除任何 `--persist` 檔案）。
- 提供 `ensure_root_runtime_ready()`：當使用者直接以 `root` 執行 `uscap cap` / `uscap tui` 時，自動補建 `usbmon` 與隔離 `tracefs` instance（不改動群組、udev 或 systemd），達成臨時測試機零設定即抓。

## Code Style
- 一律使用 `from __future__ import annotations` 與完整型別標註。
- 函式接受可注入的 `sysfs_root: Path = Path("/sys")` 參數，確保 `device.py` 不依賴真實 `/sys` 即可完成 100% 單元測試。
- 禁止在 UI / CLI / MCP 層直接讀取或解析 `/sys` 原始檔案。
- 使用 `ruff` 預設規則（行寬 `100`），禁止裸 `except:`。

## Testing Strategy
- **Framework**: `pytest`（測試位於 `tests/unit/`，預設全部可離線執行）。
- **Coverage Targets**:
  - `test_models.py`: 驗證 14 個 `Phase` 值、`UnifiedPacket` `to_dict()`/`from_dict()` 往返一致、`is_error` 旗標與 `StorageDevice` 衍生屬性。
  - `test_device.py`: 建立暫存 mock `/sys` 目錄樹，涵蓋：
    1. BOT 隨身碟（`usb-storage` → `protocol="BOT"`，對應 `/dev/sda` + `/dev/sg0`）；
    2. UASP SSD 外接盒（`uas` → `protocol="UASP"`）；
    3. 單一 USB 讀卡機掛載多組 LUN（多個 `sdX` / `sgX`）；
    4. 非 Mass Storage 裝置（如 HID 鍵盤 / Hub）應正確排除；
    5. `resolve_device_selector()` 支援 `bus.addr`、`/dev/sdX`、`/dev/sgX`、`VID:PID`；重複 `VID:PID` 命中多台裝置時直接 fail-fast 並列舉候選清單（`Bus.Addr`、`Serial`、`sdX`）；多 LUN 裝置傳入特定 `/dev/sdX` 或 `/dev/sgX` 時回傳精確目標 `target_lun`（`host:channel:id:lun`）。
  - CLI smoke test：使用 `typer.testing.CliRunner` 驗證 `uscap list` 與 `uscap list --json`。

## Boundaries
- **Always**:
  - 每次更動後執行 `pytest` 與 `ruff check`。
  - 同步維護 `AGENTS.md` 中的凍結欄位命名（`ts_us`/`rel_us`/`delta_us`）與隔離 `tracefs` 路徑說明，保持文件一致。
  - `setup_env.sh` 必須冪等（重複執行不會失敗）。
- **Ask first**:
  - 更動已凍結的 `UnifiedPacket` / `Phase` / `StorageDevice` 欄位名稱或型別。
  - 新增額外第三方執行期依賴套件。
  - 在本機執行需要 `sudo` 的 `setup_env.sh`。
- **Never**:
  - 在 `setup_env.sh` 中修改全域 `/sys/kernel/tracing/trace_clock` 或全域 `events/scsi/enable`。
  - 在無確認下對任何 `/dev/sd*` 或 `/dev/sg*` 執行寫入操作。

## Success Criteria
1. `pyproject.toml` 可透過 `uv` 或標準 `venv + pip` 完成 editable install，並產生可執行的 `uscap` 指令。
2. `tests/unit/test_models.py` 與 `tests/unit/test_device.py` 全數通過（0 skipped / 0 warnings）。
3. `uscap list` 在 mock `/sys` 與本機真實 `/sys` 上皆能穩定執行（無裝置時印出友善提示而非崩潰），且 `uscap list --json` 輸出合法 JSON 陣列。
4. `scripts/setup_env.sh` 通過 `bash -n` 語法檢查與 `--status` 乾跑檢查，且明確隔離於 `instances/uscap`。

## Out of Scope (Deferred)
- `uscap decode`、`uscap cap`、`uscap tui`、`uscap mcp` 實作（分屬後續模組）。
- 非 Linux 平台（macOS / Windows）支援（V2 評估）。
- 非 USB 介面的 NVMe / SATA 裝置掃描（本專案聚焦 USB Mass Storage）。

## Open Questions
- 無（規格已定稿）。
