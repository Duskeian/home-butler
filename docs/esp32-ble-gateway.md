# ESP32-C3 蓝牙网关与青萍闹钟（CGD1）对接交接文档

> 生成时间：2026-12-02 21:27（CST）  
> 适用范围：Windows 11 本机编译环境 + `主宅` 旁路由（`192.168.1.2`，Home Assistant `2026.11.3`）+ `ESP32-C3 SuperMini`（`192.168.1.208`）+ 次卧青萍蓝牙闹钟 `CGD1`  
> 状态：**基础蓝牙网关已上线并接入 HA；CGD1 协议与阻塞点已实测定位，待二选一收敛**

---

## 1. 硬件与网络现状

### 1.1 ESP32-C3 SuperMini
- **芯片参数**（`esptool` 实测）：`ESP32-C3 (QFN32) (revision v0.4)`，`4MB Embedded Flash (XMC)`，`40MHz` 晶振，原生 `USB-Serial/JTAG`
- **硬件装配**：装在白色带散热孔小外壳内；随盒附带的两根 8-pin 排针**无需焊接**，已留作备用
- **MAC 地址**：
  - Wi-Fi MAC：`AA:BB:CC:DD:EE:01`
  - BLE MAC：`AA:BB:CC:DD:EE:02`
- **当前部署**：已从电脑 USB 线（`COM3`）拔下，插在次卧 5V USB 充电头上通电，连接 2.4GHz Wi-Fi `Your_Home_WiFi_2.4G`（Ch 3, BSSID `AA:BB:CC:DD:EE:03`），局域网 IP 为 **`192.168.1.208`**
- **Home Assistant 接入**：旁路由 `192.168.1.2`（Docker `host` 网络模式）已添加集成 `次卧蓝牙网关 (esp32c3-ble-site-a)`（端口 `6053`，Noise 加密）

### 1.2 次卧青萍蓝牙闹钟（`CGD1`）
- **米家型号 / DID**：`cgllc.clock.dove` / `blt.3.example000001`（`connect_type: 6`）
- **BLE MAC**：`AA:BB:CC:DD:EE:04`（信号强度 `-51 dBm`，无独立物理蓝牙键，整机下压即按键）
- **广播数据**（实测可稳定被动读取）：
  - `0xFDCD`（Qingping）：温度 `25.0℃`、湿度 `44.3%`、电量 `61%`
  - `0xFE95`（MiBeacon）：Product ID `0x0576`

---

## 2. 本机环境与已踩过的坑（接手必看）

1. **Windows 260 字符路径限制**：
   - 本机已安装 `Python 3.12.10`、`esptool 5.6.0`、`esphome 2026.11.2`。
   - 直接运行 `esphome compile` 会因 `AppData\Local\esphome\Cache\idf` 路径过长触发 `bits/error_constants.h: No such file or directory`。
   - **已解决**：ESP-IDF `5.5.6` 工具链已安装至短路径 `C:\ESPHome\idf`。以后每次编译/OTA 必须带环境变量：
     ```powershell
     $env:ESPHOME_ESP_IDF_PREFIX = "C:\ESPHome\idf"
     ```
2. **ESP32-C3 SuperMini Wi-Fi 握手超时（`Auth Expired`）**：
   - 默认 `20dBm` 发射功率会导致板载天线自激，连接 `Your_Home_WiFi_2.4G` 报 `Auth Expired`。
   - **已解决**：YAML 中已配置 `output_power: 8.5dB`，实测在电脑旁和次卧均稳定连通（若日后换更远位置可微调至 `11dB`）。
3. **BLE 槽位冲突与主动连接**：
   - `bluetooth_proxy` 默认占用 3 个连接槽位，且默认 100% 占空比扫描会挤占主动连接窗口。
   - **已解决**：YAML 中已显式配置 `esp32_ble: max_connections: 4` 与 `esp32_ble_tracker`（`interval: 320ms, window: 80ms`），实测 `ble_client` 可稳定直连 `AA:BB:CC:DD:EE:04`（`State: ESTABLISHED`, MTU `141`）。
4. **ESPHome `safe_mode` OTA 回滚保护**：
   - 每次 OTA 升级启动后，需连续运行满 **60 秒** 才会被标记为成功；60 秒内再次重启会回滚到上一分区固件。

---

## 3. 已完成的操作与实测结论

### 3.1 GATT 服务与特征值枚举（实测）
通过 `ESP32-C3` 本地 `ble_client` 直连 `AA:BB:CC:DD:EE:04`，枚举出以下关键服务与特征值：
- **青萍私有服务**：`22210000-554A-4546-5542-46534450464D`（`handle: 0x38..0x54`）
  - `0x0001`（`props=0x08`, `handle=0x003a`, Write）：认证与命令写通道
  - `0x0002`（`props=0x10`, `handle=0x003d`, Notify）：认证与命令响应通道
  - `0x000B`（`props=0x08`, `handle=0x0041`, Write）、`0x000C`（`props=0x10`, `handle=0x0044`, Notify）
  - 其余特征值：`0x0100` (`0x0048`), `0x000D` (`0x004c`), `0x0021` (`0x004f`), `0x0022` (`0x0052`)
- **小米服务**：`0xFE95`（`handle: 0x1b..0x31`）

### 3.2 时间同步实测与阻塞原因
1. **未认证写时间测试**：
   - 在未发送 Token 认证的情况下，通过 `ble_client.ble_write` 向 `0x0001` 发送 `0x05 0x09 [当前时间+120s 的 4B 小端 Unix 时间戳]`。
   - 结果：`0x0002` 与 `0x000C` 均无 Notify 回包，闹钟屏幕仍保持 `21:21` 未变。
   - **结论**：未通过 **16 字节 Token 认证**（`0x11 0x01` / `0x11 0x02`）时，闹钟会静默忽略写时间指令。
2. **旁路由 `xiaomi_home` 缓存核查**：
   - 检查了旁路由 `/config/.storage/xiaomi_home/miot_devices/000000000_cn.dict` 中 `blt.3.example000001` 条目。
   - 结果：其中 `token` 为 **24 位十六进制（12 字节）米家广播解密 `beaconkey`**，**不含**青萍私有服务 `22210000-...` 所需的 16 字节控制 Token。
3. **手机米家 App 自动校时机制确认**：
   - 打开米家 App 时闹钟蓝牙图标闪烁并校准时间，走的是手机与闹钟间 `0xFE95` 动态加密会话，无法由 ESP32-C3 蹭连或重放。

---

## 4. 相关文件路径清单

项目目录位于 `C:\Users\<YOUR_USER>\.gemini\antigravity\scratch\esp32-c3-ble\`：

| 文件 | 用途与当前状态 |
| :--- | :--- |
| `ble-proxy-site-a.yaml` | 当前运行中的 ESPHome 配置（包含 `bluetooth_proxy`、`sntp` 时区 `Asia/Shanghai`、**以及临时调试用的 `ble_client`、测试按钮 `测试时间偏移+2分钟`/`立即校准闹钟时间`、调试传感器 `CGD1 响应状态`/`CGD1 响应状态 000C`**） |
| `secrets.yaml` | 保存 `wifi_ssid`、`wifi_password`、`api_key`、`ota_password`、`ap_password`（勿泄露明文） |
| `scan_ble.py` | 临时脚本：通过 `aioesphomeapi` 监听 15 秒蓝牙代理广播 |
| `inspect_cgd1.py` | 临时脚本：通过 `aioesphomeapi` 远程枚举 GATT（已被本地 `ble_client` 替代） |
| `tail_logs.py` | 临时脚本：通过 `aioesphomeapi` 订阅无线日志 |

---

## 5. 下一步决策与收尾建议（供下一棒模型/用户选择）

请由用户确认以下两条收敛路线之一，再清理临时调试实体并 OTA 定版：

- **路线 A：彻底本地接管并自动校时（需重置闹钟）**
  1. 用户在手机 **米家 App** 删除该闹钟，或取下电池后**按住机身装回电池并保持 12 秒**（屏幕全显 `8` 即完成恢复出厂设置）。
  2. 修改 `ble-proxy-site-a.yaml`：
     - 生成固定 16 字节随机 Token 存入 `secrets.yaml`；
     - 首次通过 `0x0001` 发送 `0x11 0x01 [16B Token]` 完成绑定（确认 `0x0002` 返回 `04 FF 01 00 00`）；
     - 后续每次连接/每日定时（如 `03:00`）先发 `0x11 0x02 [16B Token]` 鉴权，再发 `0x05 0x09 [4B LE Timestamp]` 写入 SNTP 时间，确认 `0x0002` 返回 `04 FF 09 00 00` 并用 `+2 分钟` 偏移验证屏幕数字变化；
     - 删除测试按钮与临时调试传感器，OTA 定版。
  3. **副作用**：闹钟将从米家 App 脱离，但 Home Assistant 仍可通过本 ESP32-C3 的 `Qingping` 集成继续读取其温湿度和电量。

- **路线 B：保留米家绑定，ESP32-C3 仅作 HA 全屋蓝牙网关**
  1. 不重置闹钟，闹钟时间继续由米家 App / 小爱蓝牙网关同步。
  2. 精简 `ble-proxy-site-a.yaml`：移除 `ble_client`、`测试时间偏移+2分钟`、`立即校准闹钟时间`、`CGD1 响应状态` 等调试配置，仅保留纯净的 `bluetooth_proxy` + `wifi_signal` + `restart` 按钮，无线 OTA 推送定版并清理 `scratch\esp32-c3-ble\` 下的临时 `.py` 测试脚本。
