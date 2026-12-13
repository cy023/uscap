# USB Mass Storage Class（BOT / UASP）與 Linux 雙層抓包實戰筆記

> 本筆記搭配 `uscap` 專案（[README.md](../README.md)、[ARCH.md](./ARCH.md)）整理，內容對照 Linux 7.0 核心標頭檔（`include/linux/usb/storage.h`、`include/linux/usb/uas.h`、`include/trace/events/scsi.h`）與 USB MSC 規範，作為日常除錯與離線練習的常駐速查手冊。

---

## 1. 全景視角：USB 隨身碟／外接 SSD 在 Linux 中的分層

USB Mass Storage Class（MSC）的核心設計可以濃縮成一句話：**上層講 SCSI 指令語言，下層用 USB 封包搬運**。

```text
[應用程式 / 檔案系統 / sg_fault_inject.py]
            │
            ▼
   /dev/sdX (區塊裝置)   或   /dev/sgX (SCSI Generic 原始 CDB)
            │
            ▼
   [Linux SCSI 中間層]  ◀── ftrace (/sys/kernel/tracing/instances/uscap/trace_pipe)
            │                看見：CDB / ok / SCSI / SENSE (3-tuple) / SSTS / RESET
            ▼
   [USB MSC 核心驅動]       usb-storage (BOT)  或  uas (UASP)
            │
            ▼
   [USB Core + xhci_hcd] ◀── usbmon (/dev/usbmon<N>, binary 64B header)
            │                看見：CTL / OUT (CBW, Command IU) / IN (Data, CSW, Sense IU)
            │                     USTS (-errno) / SPSTS / RESET
            ▼
   [實體 USB 隨身碟 / 外接盒]   (熱插拔由 AF_NETLINK KOBJECT_UEVENT 捕捉為 PNP)
```

### Linux `/sys` 拓撲與 USB MSC 介面描述符
當裝置插上 Linux 時，`/sys/bus/usb/devices/<port_path>/` 會呈現以下關鍵屬性（由 `uscap list` 掃描）：

- `busnum` / `devnum`：對應 `usbmon` 的 `Bus.Addr`（例如 `2.7`）。
- `speed`：連線速率（`480` = USB 2.0 High-Speed、`5000` = USB 3.0、`10000` = USB 3.1 Gen2）。
- Interface 三碼（位於 `<port_path>:1.0/`）：
  - `bInterfaceClass = 08`：**USB Mass Storage Class**（排除鍵盤滑鼠 `03`、Hub `09` 等）。
  - `bInterfaceSubClass = 06`：**SCSI Transparent Command Set**（絕大多數隨身碟／外接盒）。
  - `bInterfaceProtocol`：
    - `50`（`0x50`）→ **BOT（Bulk-Only Transport）**，Linux 綁定 `usb-storage`。
    - `62`（`0x62`）→ **UASP（USB Attached SCSI Protocol）**，Linux 綁定 `uas`。
- **雙 Altsetting 現象**：現代 USB 3.x NVMe／SATA 外接盒常在同一 Interface 提供 altsetting 0（`0x50` BOT 相容模式）與 altsetting 1（`0x62` UASP 高速模式），Linux 列舉時會送出 `CTL SET_INTERFACE (alt=1)` 切換成 UASP。
- **`/dev/sdX` vs `/dev/sgX`**：
  - `/dev/sdX` 是區塊裝置（掛載檔案系統、讀寫扇區）。
  - `/dev/sgX` 是 SCSI Generic 節點，允許透過 `SG_IO` ioctl 直接送出任意原始 SCSI CDB（即使多槽讀卡機某個 LUN 沒插卡、沒有 `/dev/sdX`，仍會有 `/dev/sgX` 可收 `TEST UNIT READY`）。

---

## 2. BOT（Bulk-Only Transport 1.0）運作流程與錯誤恢復

BOT（又稱 BBB：Bulk-only）使用 **1 條 Bulk-OUT + 1 條 Bulk-IN**，**同一時間只能執行 1 筆 SCSI 指令**（半雙工序列執行）。

### 2.1 封包結構（BOT 標頭為 Little-Endian，內嵌 SCSI CDB 為 Big-Endian）

**31-byte CBW（Command Block Wrapper，Bulk-OUT）**：
```text
Offset  Len  Field                   Example (READ(10) LBA=256, 8 blocks)
------  ---  ----------------------  --------------------------------------------
0..3     4   dCBWSignature           55 53 42 43 ("USBC", LE 0x43425355)
4..7     4   dCBWTag                 2a 00 00 00 (Tag = 42, 用於比對 CSW)
8..11    4   dCBWDataTransferLength  00 10 00 00 (4096 bytes)
12       1   bmCBWFlags              80 (bit7=1 表示 Data-IN；00 表示 Data-OUT)
13       1   bCBWLUN                 00 (LUN 0, 低 4 bits)
14       1   bCBWCBLength            0a (10 bytes, 範圍 1..16)
15..30  16   CBWCB[16]               28 00 00 00 01 00 00 00 08 00 00 00 00 00 00 00
```

**13-byte CSW（Command Status Wrapper，Bulk-IN）**：
```text
Offset  Len  Field                   Meaning
------  ---  ----------------------  --------------------------------------------
0..3     4   dCSWSignature           55 53 42 53 ("USBS", LE 0x53425355)
4..7     4   dCSWTag                 必須與對應 CBW 的 dCBWTag 一致
8..11    4   dCSWDataResidue         預期長度 - 實際傳輸長度（未傳完的殘餘量）
12       1   bCSWStatus              00 = Passed / 01 = Failed / 02 = Phase Error
```

### 2.2 BOT 失敗指令在 `uscap` 雙層時間軸上的完整樣貌

當裝置拒絕一筆帶資料階段的指令（例如讀卡機沒插卡或 LBA 超界），依 **BOT 1.0 §6.7（Thirteen Cases）**，裝置會先 **STALL Bulk 端點**，接著由 Linux `usb-storage` 清除 HALT、讀出 `CSW Failed`，再**自動補發一筆 `REQUEST SENSE (0x03)`** 取得真正原因：

```text
#  Layer  Phase  Device   Data / Summary
-  -----  -----  -------  ---------------------------------------------------------
1  SCSI   CDB    2:0:0:0  28 00 00 00 01 00 00 00 08 00  READ(10) (LBA=256, blocks=8)
2  USB    OUT    1.12     55 53 42 43 2a 00 00 00 ...    CBW READ(10) (IN, 4096B) [Tag=42]
3  USB    USTS   1.12     (EP1 IN, Tag=42)               -32 EPIPE (STALL)
4  USB    CTL    1.12     02 01 00 00 81 00 00 00        CLEAR_FEATURE(ENDPOINT_HALT) EP1 IN
5  USB    SPSTS  1.12     55 53 42 53 2a 00 00 00 ... 01 CSW Command Failed (residue=4096)
6  USB    OUT    1.12     55 53 42 43 2b 00 00 00 ...    CBW REQUEST SENSE (len=18) [Tag=43]
7  USB    SENSE  1.12     70 00 02 00 ... 3a 00 ...      NOT READY / MEDIUM NOT PRESENT (18B 完整保留)
8  USB    IN     1.12     55 53 42 53 2b 00 00 00 ... 00 CSW Command Passed [Tag=43]
9  SCSI   SCSI   2:0:0:0  02                             CHECK CONDITION
10 SCSI   SENSE  2:0:0:0  02 3a 00                       NOT READY / MEDIUM NOT PRESENT (ftrace)
```

> **除錯判讀重點**：
> - 看到 `USTS -32 (STALL) → CTL CLEAR_FEATURE → SPSTS CSW Failed → REQUEST SENSE` 是 **合乎規範的正常錯誤回報**，不是線材故障。
> - 若看到 `bCSWStatus = 0x02 (Phase Error)`、Tag 不匹配、或連續逾時（`-110 ETIMEDOUT`），Linux 會執行 **Reset Recovery（BOT §5.3.4）**：送出 `RESET`（`CTL 21 ff 00 00 00 00 00 00` = `BULK_ONLY_MASS_STORAGE_RESET`）並對 Bulk-IN / Bulk-OUT 雙雙 `CLEAR_FEATURE(ENDPOINT_HALT)`；若仍失敗則升級為 USB `PORT_RESET` 與 `scsi_eh_wakeup`。

---

## 3. UASP（USB Attached SCSI Protocol）運作流程

UASP 解決了 BOT 一次只能跑一筆指令的瓶頸，透過 **4 條獨立 Bulk Pipe**（Command OUT、Status IN、Data-In IN、Data-Out OUT）加上 USB 3.x **Streams（佇列深度可達 32+）** 並行執行多筆指令。

### 3.1 核心 IU（Information Unit）速查（對齊 `linux/usb/uas.h`）

**關鍵差異：UASP IU 的 `tag` 與 `len` 皆為 Big-Endian (`>H`)**，與 BOT 相反！

| IU ID | 名稱 | 方向 | 最小長度 | 關鍵欄位與 `uscap` 行為 |
| :---: | :--- | :---: | :---: | :--- |
| `0x01` | **Command IU** | OUT | 32B | `[2:4]` `tag` (BE)、`[8:16]` `lun`、`[16:]` 內嵌 SCSI CDB（絕不截斷） |
| `0x03` | **Sense IU** | IN | 16B+ | `[2:4]` `tag` (BE)、`[6]` SAM `status`、`[14:16]` `sense_len` (BE)、`[16:]` 內嵌 Sense |
| `0x04` | **Response IU** | IN | 8B | `[2:4]` `tag` (BE)、`[7]` `response_code`（`0x00`/`0x08` 正常，其餘為 `SPSTS` 錯誤） |
| `0x05` | **Task Mgmt IU** | OUT | 16B | `[4]` `function`（`0x01 ABORT_TASK`、`0x08 LUN_RESET`、`0x10 I_T_NEXUS_RESET` → `RESET`） |
| `0x06/07` | **Read/Write Ready** | IN | 4B | USB 2.0 無 Stream 模式下的資料就緒通知 |

> **最常見的新手陷阱**：UASP 底下，**每一筆正常成功的指令也會收到 `Sense IU (0x03)`**，只是其 `status = 0x00 (GOOD)` 且 `sense_len = 0`。只有當 `status != 0x00` 或 `sense_len > 0` 才是異常，且 UASP 會把完整 Sense 直接夾帶在該筆 `Sense IU` 裡，**不需要像 BOT 一樣再發一輪 `REQUEST SENSE`**！

---

## 4. SCSI CDB 與 Sense Data 速讀（搭配 `uscap decode` 練習）

### 常用 SCSI CDB 指令
- `0x00 TEST UNIT READY`（6B）：探測媒體是否就緒。
- `0x03 REQUEST SENSE`（6B）：BOT 讀取裝置 Sense 狀態。
- `0x12 INQUIRY`（6B）：取得廠商／型號／VPD 序號（`EVPD=1, Page=0x80`）。
- `0x25 READ CAPACITY(10)` / `0x9E SA=0x10 READ CAPACITY(16)`：查詢磁碟總容量與扇區大小。
- `0x28 READ(10)` / `0x2A WRITE(10)`（10B）：32-bit LBA（offset 2..5）+ 16-bit Blocks（offset 7..8）。
- `0x88 READ(16)` / `0x8A WRITE(16)`（16B）：64-bit LBA（超過 2 TB 磁碟必用）。
- `0x35 SYNCHRONIZE CACHE(10)`：要求韌體將快取刷入快閃記憶體（斷電資料一致性關鍵）。
- `0x42 UNMAP`：SSD TRIM 指令。

### 常見 Sense Key / ASC / ASCQ 速查

| Key | 名稱 | 常見 ASC/ASCQ | 實務意義 |
| :---: | :--- | :---: | :--- |
| `0x02` | `NOT READY` | `3A/00` | `MEDIUM NOT PRESENT`（讀卡機未插卡） |
| `0x02` | `NOT READY` | `04/01` | 裝置啟動初始化中（`BECOMING READY`） |
| `0x03` | `MEDIUM ERROR` | `11/00` | `UNRECOVERED READ ERROR`（快閃記憶體 ECC 壞塊） |
| `0x05` | `ILLEGAL REQUEST` | `20/00` | `INVALID COMMAND OPERATION CODE`（不支援的 Opcode） |
| `0x05` | `ILLEGAL REQUEST` | `21/00` | `LBA OUT OF RANGE`（讀取超出最大扇區） |
| `0x05` | `ILLEGAL REQUEST` | `24/00` | `INVALID FIELD IN CDB`（CDB 內某欄位值不合法） |
| `0x06` | `UNIT ATTENTION` | `28/00`, `29/00` | 媒體更換或裝置剛經歷 Power-On / Reset |
| `0x07` | `DATA PROTECT` | `27/00` | 磁碟防寫保護（`WRITE PROTECTED`） |

### 離線解碼練習指令（免接硬體即可操作）
```bash
# 1. 解碼 INQUIRY CDB
.venv/bin/uscap decode "12 00 00 00 24 00"

# 2. 解碼 Fixed Sense (02/3A/00)
.venv/bin/uscap decode "70 00 02 00 00 00 00 0a 00 00 00 00 3a 00"

# 3. 解碼 31B BOT CBW (內嵌 READ(10))
.venv/bin/uscap decode "55 53 42 43 2a 00 00 00 00 10 00 00 80 00 0a 28 00 00 00 01 00 00 00 08 00 00 00 00 00 00 00"

# 4. 解碼正常完成的 UASP Sense IU（確認 is_error=false）
.venv/bin/uscap decode --type uasp "03 00 00 15 00 00 00 00 00 00 00 00 00 00 00 00"

# 5. 解碼負數 Linux USB errno 與 Bus Hound 對應語意
.venv/bin/uscap decode --type errno -32
```

---

## 5. Linux 雙層抓包原理與 Bus Hound 實戰對照

### 關鍵實作原理（為什麼 `uscap` 這樣設計）
1. **跨時鐘校準（`ClockCalibrator`）**：Linux `usbmon` 核心 `mon_bin.c` 使用 `ktime_get_real_ts64()`（`CLOCK_REALTIME`），而 `ftrace`（`trace_clock=mono`）使用 `CLOCK_MONOTONIC`。`uscap` 以成對 `(mono_before + mono_after) // 2 - realtime` 取樣校準微秒偏移（NTP 步進超過 `500 µs` 才平滑更新），再透過 `25 ms` min-heap 重排視窗與單調高水位護欄解決跨執行緒到達抖動。
2. **S+C 單列合併**：`usbmon` 每筆 URB 會產生 Submit (`S`) 與 Complete (`C`) 兩筆紀錄（OUT 資料在 `S`、IN 資料與錯誤碼在 `C`）。`uscap` 將其合併為 Bus Hound 風格單列並把往返耗時記為 `urb_latency_us`；停止抓包時把未完成的孤兒 `S` flush 為 `[PENDING]`，避免漏看卡死請求。
3. **隔離 `tracefs` instance + `flock`**：`/sys/kernel/tracing/instances/uscap` 不污染全域追蹤器；`fcntl.flock` 避免多進程搶讀破壞性的 `trace_pipe`；`start()` 清空舊緩衝並設 `tracing_on=1`，`stop()` 設回 `0`。

### Linux `USTS` ↔ Bus Hound 錯誤碼對照表

| Linux `errno` | 名稱 | Bus Hound / Windows 對應 | 常見除錯線索 |
| :---: | :--- | :--- | :--- |
| `-32` | `EPIPE` | `USBD_STATUS_STALL_PID` | BOT 端點 STALL（緊接著看 `CLEAR_FEATURE` 與 `SENSE`） |
| `-110` | `ETIMEDOUT` | `USBD_STATUS_TIMEOUT` | 裝置韌體卡死或未於時限內回應 |
| `-71` | `EPROTO` | `USBD_STATUS_XACT_ERROR` | 實體訊號／Bitstuff／封包格式錯誤（檢查線材／供電） |
| `-84` | `EILSEQ` | `USBD_STATUS_CRC` | CRC 校驗失敗或無回應 |
| `-75` | `EOVERFLOW` | `USBD_STATUS_BABBLE_DETECTED` | 裝置回傳資料超出主機預期長度 |
| `-104` / `-2` | `ECONNRESET` / `ENOENT` | `USBD_STATUS_CANCELED` | URB 被上層取消（常見於 Timeout 或裝置重置） |
| `-108` / `-19` | `ESHUTDOWN` / `ENODEV` | `STATUS_DEVICE_NOT_CONNECTED` | 裝置斷線或主機控制器移除（對照 `PNP remove`） |

> **軟體抓包的觀測邊界**：Bus Hound 與 `uscap` 皆位於作業系統 URB/Transfer 層，**看不到實體層／Link 層封包**（USB 2.0 `SOF`/`NAK`/`NYET` 重試次數、USB 3.x LTSSM `U0/U1/U2/U3`、`LGOOD`/`LCRD` 或單次 CRC 重試成功）。若需查驗眼圖或 Link Training 問題，需搭配硬體分析儀（Ellisys / Teledyne LeCroy / Beagle）。

---

## 6. 實體硬體 5 步實戰演練

接上一支測試用 USB 隨身碟或外接盒後，可依以下 5 步完整體驗雙層抓包與錯誤定位：

```bash
# Step 1: 初始化核心模組與隔離 tracefs 權限（僅需 root 執行一次，重開機後若需要再跑）
sudo ./scripts/setup_env.sh --user "$USER"
newgrp uscap

# Step 2: 確認目標裝置的 Bus.Dev、BOT/UASP 與 /dev/sgX（切勿選錯系統碟）
.venv/bin/uscap list

# Step 3: 在終端機 A 啟動即時雙層抓包（或啟動互動式 .venv/bin/uscap tui）
.venv/bin/uscap cap --dev 1.12 --wide

# Step 4: 在終端機 B 送出一筆安全唯讀的無效指令，觀察完整 BOT STALL -> SENSE 序列
.venv/bin/python tests/hardware/sg_fault_inject.py --sg /dev/sg0 --mode invalid-cdb --confirm

# Step 5: 測試完畢或移除隔離環境（可選）
sudo ./scripts/setup_env.sh --teardown
```
