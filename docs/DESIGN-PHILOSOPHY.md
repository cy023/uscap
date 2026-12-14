# `uscap` 設計哲學（Design Philosophy）

> 本文件記錄 `uscap` 在架構、核心追蹤、TUI 人機介面與 MCP AI 協作上所堅持的 7 項核心設計哲學，說明「**為什麼這樣設計**」以及背後的工程取捨，供後續維護、擴充 V2 功能或開發同類系統除錯工具參考。

---

## 1. 單一真相核心，三種操作視角（One Core, Three Views）

`uscap` 同時提供 **CLI**、**TUI** 與 **MCP Server** 三種介面，但三者絕不各自解析 `usbmon` binary 或 `ftrace` 文字，而是全部消費同一套核心引擎產出的凍結契約 `UnifiedPacket`（[models.py](../src/uscap/models.py)）。

- **原則**：協定知識（SCSI CDB、Sense、BOT `CBW`/`CSW`、UASP IU、USB `errno` ↔ Bus Hound 對照）只存在於 [parser.py](../src/uscap/parser.py) 一處。
- **好處**：新增一條解碼規則或修正一個欄位，CLI 表格、TUI 詳情面板與 MCP 工具回應立刻同步生效，避免三端行為漂移。

---

## 2. 零自製核心驅動，最小系統侵入（Zero Custom Drivers, Minimal Footprint）

有別於 Windows Bus Hound 必須撰寫並簽章 Kernel Filter Driver，`uscap` 完全仰賴 Linux 原生內建能力：

- **USB 層**：`/dev/usbmon<N>` binary ABI（明確定義 64-byte `struct usbmon_packet`，捨棄脆弱的 debugfs 純文字解析）。
- **SCSI 層**：隔離的 `tracefs` instance（`/sys/kernel/tracing/instances/uscap`），**絕不修改全域 `trace_clock` 或搶讀全域 `trace_pipe`**。
- **熱插拔層**：Python 標準函式庫 `AF_NETLINK`（`NETLINK_KOBJECT_UEVENT`），零額外第三方系統套件依賴。
- **生命週期衛生**：以 `fcntl.flock` 防止多進程搶讀破壞性的 `trace_pipe`；`start()` 清空舊緩衝並開 `tracing_on=1`，`stop()` 關回 `0`（零歷史殘留、零閒置核心開銷）；不安裝常駐 systemd 服務，維持對宿主系統最小侵入。

---

## 3. 保留核心時間真相，絕不倒捲時間軸（Kernel Timestamps & Monotonic Watermark）

雙層抓包的靈魂在於「把兩個不同子系統的事件排回真實因果順序」：

- **不用 user-space 抵達時間**：Python 排程或執行緒切換很容易引入數毫秒抖動，若改用 user-space 時間會把 `CBW`/`CSW` 與 `ftrace` 順序排反。
- **跨時鐘成對校準**：Linux `usbmon` 使用 `CLOCK_REALTIME`、`ftrace`（`trace_clock=mono`）使用 `CLOCK_MONOTONIC`。`uscap` 以成對 Sandwich 取樣 `(mono_before + mono_after) // 2 - realtime` 精準換算偏移，僅在 NTP 步進 `> 500 µs` 時才重校。
- **即時喚醒＋重排＋高水位護欄**：設定 `buffer_percent=0` 搭配非阻塞短輪詢解決 Linux 6.2+/7.0 `trace_pipe` 延遲喚醒，再經 `25 ms` 最小堆積重排。即使極端情況有封包遲到，單調高水位（`_high_water_ts_us`）保證 **`Delta(us)` 永遠不為負值**，同時將實際延遲誠實記錄於 `details["late_arrival_us"]`，不掩蓋診斷事實。

---

## 4. 協定標頭神聖不可截斷（Header Preservation Over Payload）

在儲存除錯中，4 KB~1 MB 的扇區資料多半只是雜訊，但少了 1 個 byte 的標頭就可能看不懂錯誤原因：

- **介面分流的 `snaplen` 策略**：CLI / TUI 預設保留完整 Bulk / Isoc 資料酬載（搭配 8 MB `usbmon` ring、128 MB 位元組上限緩衝與 TUI Inspector 4 KB 即時預覽），MCP 則維持預設 `snaplen=64` 保護 LLM Context；任何 `--snaplen N` 都**只套用於 Bulk / Isoc 資料階段酬載**。
- **永遠完整保留**：SCSI `CDB`、`SENSE`（含 BOT Auto-Sense 的 `REQUEST SENSE` Data-IN payload）、EP0 `CTL` 8-byte Setup、BOT 31B `CBW` / 13B `CSW`，以及 UASP Command / Sense / Response / Task Mgmt IU。
- **兼顧隱私**：將 `snaplen` 設為 `0` 時，所有磁碟扇區資料完全不留存、也不會進入 LLM Context，但整套 USB + SCSI 協定標頭依然 100% 完整可除錯。

---

## 5. 高訊噪比優先，明確 Fail-Fast（Signal-to-Noise & Fail-Fast）

除錯工具最怕的不是報錯，而是「默默給出不完整的資料讓人誤判」：

- **必選目標裝置（禁止 All-Bus）**：不讓滑鼠、鍵盤、視訊鏡頭的 HID/Isoc 封包淹沒儲存裝置流量，也杜絕 AI Agent 誤撐爆暫存檔。
- **嚴格雙層同時啟用**：缺 `usbmon` 或缺 `tracefs` 時直接中止並給出 `setup_env.sh` 修復指引，不靜默降級成半邊盲飛。
- **歧義即中止**：同 `VID:PID` 命中多台裝置時列出 `Bus.Addr` / `Serial` / `sdX` 要求精確指定；目標發生 `PNP remove` 時記錄事件並優雅停機。
- **Bus Hound 單列語意**：將 `usbmon` 的 Submit (`S`) 與 Complete (`C`) 合併為單列並附上 `urb_latency_us`；停止抓包時主動 flush 未完成的孤兒 `S` 為 `[PENDING]`，讓卡死的請求無所遁形。

---

## 6. 依消費者特性做背壓與節流（Consumer-Appropriate Backpressure）

高速 USB 3.x 裝置每秒可產生上萬筆 URB，人類終端機與 AI LLM 有截然不同的瓶頸，必須分別設計節流機制：

| 消費者 | 核心瓶頸 | `uscap` 的解方 |
| :--- | :--- | :--- |
| **人類（TUI）** | 終端重繪成本與視覺掃描極限 | 背景執行緒只寫入有界 `deque`，主執行緒固定每 **`75 ms`** 批次刷新至 `5,000` 列上限表格；1 行緊湊工具列、正常列低調色標、錯誤列高對比紅字、`n`/`N` 保留上下文跳錯誤、`/` 隱藏式搜尋 |
| **AI Agent（MCP）** | LLM Context Window 有限，且單執行緒無法在阻塞抓包中執行測試 | 非阻塞 `start_capture` / `stop_capture` 讓 Agent 邊抓包邊跑測試；全量封包落盤分流至 **`0600` `/tmp/uscap_<id>.jsonl`**；停止時只回傳精簡統計摘要；再用 `query_packets` 按錯誤／關鍵字／前後 `context_lines` 分頁撈取（預設 `100`、硬上限 `500`） |

---

## 7. 安全邊界與 100% 離線可測性（Safety Guardrails & Offline Testability）

- **預設安全（Secure by Default）**：所有抓包與匯出檔案一律以 **`0600`**（僅擁有者可讀）建立；MCP `capture_id` 嚴格限制 `^[a-zA-Z0-9_-]{1,64}$` 杜絕路徑遍歷；硬體故障注入腳本 `sg_fault_inject.py` 僅包含唯讀無害指令，且強制 `--sg` + `--confirm` 雙重確認。
- **核心邏輯與作業系統解耦**：`/sys` 掃描器可注入模擬目錄樹、協定解碼器全為純函式、`usbmon`/`ftrace`/`netlink` 解析與核心 fd 讀寫分離、TUI 與 MCP 皆採依賴注入——讓整套專案在**無 `root`、無實體 USB 硬體**的環境下也能於數秒內完成全套回歸驗證，大幅降低開發與重構風險。
