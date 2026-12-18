# Home Butler（智能管家）

[English](README.md) | **简体中文**

多站点家庭自动化、安防巡检、燃气/待办早报、路由器异常监控与云端异地加密备份方案（**主宅边缘旁路由 + 副宅节点 + 云端守护节点 + 飞书交互**）。

> [!NOTE]
> 本仓库为已脱敏的开源版本：所有真实 IP、域名、家庭住址、成员姓名、设备 ID、MAC 地址、Wi-Fi SSID 与凭据均已替换为示例占位值（RFC 5737 / RFC 6598 / RFC 1918 示例网段）。部署前请按 `.env.example` 与各脚本说明替换为你的实际环境配置。

## 架构总览

```mermaid
flowchart LR
    subgraph SiteA["主宅旁路由 · Site A (edge-site-a)"]
        direction TB
        A_INFO["LAN: 192.168.1.2 / TS: 100.64.0.11"]
        subgraph A_SVC["内网服务 & Docker 容器"]
            direction LR
            S1["door-monitor\n门禁事件 & 录像核验"]
            S2["gas-balance\n燃气估算 & 09:00 早报"]
            S3["ai-inbox\n文档 / 图片归档 & 到期待办"]
            S4["opencode + feishu-bridge\nAI 对话 & 固定指令"]
            S5["songloft / navidrome\n家庭音乐 & 音箱播控"]
            S6["beszel + asus-log-monitor\n主机与路由安全监控"]
            S7["reader\n私人书库与精选书源"]
            S8["door-identity\n本地身份识别"]
            S9["navidrome-smart-shuffle\n自适应推荐歌单"]
        end
        A_INFO --- A_SVC
    end

    subgraph Cloud["云端守护节点 · Cloud (cloud-node)"]
        direction TB
        C_INFO["公网: 203.0.113.10 / TS: 100.64.0.10"]
        C_SVC["定时探活 · 飞书告警 · CMS 加密备份存储"]
        C_INFO --- C_SVC
    end

    subgraph SiteB["副宅节点 · Site B (edge-site-b)"]
        direction TB
        B_INFO["TS: 100.64.0.12"]
        B_NVR["NVR: 10.10.0.100"]
        B_INFO --- B_NVR
    end

    SiteA <-->|"Tailscale (WireGuard)\n心跳 / 备份密文 / 状态快照"| Cloud
    Cloud -->|"定时探活 & 飞书告警"| SiteB
```

> [!NOTE]
> 本图为家庭系统架构，含第三方服务（door-monitor、songloft、beszel 及 Navidrome 本体），其代码不在本仓；`door-identity`、`reader` 与 `navidrome-smart-shuffle`（与 Navidrome 配套运行的自适应歌单引擎）见下方专节。

## 目录结构

| 路径 | 说明 |
| --- | --- |
| [`AGENTS.md`](AGENTS.md) | 协作者与 AI Agent 通用开发约定（复用优先、隐私边界） |
| [`.env.example`](.env.example) | 环境变量模板（节点 IP、站点名、天气坐标、恢复密钥目录等） |
| [`docs/architecture-and-handoff.md`](docs/architecture-and-handoff.md) | 整体架构、服务入口、模块设计、定时任务与运维约束 |
| [`docs/cloud-collaboration.md`](docs/cloud-collaboration.md) | 边缘节点与云端守护节点的协作及 OpenSSL CMS 异地备份方案 |
| [`docs/security-and-roadmap.md`](docs/security-and-roadmap.md) | 节点角色、安全加固清单与后续演进规划 |
| [`docs/weather-monitoring.md`](docs/weather-monitoring.md) | 室外天气与 NVR 画面天色监测方案 |
| [`docs/esp32-ble-gateway.md`](docs/esp32-ble-gateway.md) | ESP32-C3 蓝牙网关与 Home Assistant / 闹钟对接记录 |
| [`docs/opencode-backup-restore.md`](docs/opencode-backup-restore.md) | OpenCode 会话库异地加密备份与恢复手册 |
| [`deploy/scripts/`](deploy/scripts/) | 边缘巡检、云端监控、飞书指令/早报、备份校验、路由器设备台账、Grok 简报等脚本 |
| [`deploy/systemd/`](deploy/systemd/) | `systemd` 服务单元与 OpenWrt/iStoreOS 开机就绪脚本 |
| [`deploy/readonly-butler/`](deploy/readonly-butler/) | 只读家庭状态聚合与飞书路由原型（含完整单元测试） |
| [`deploy/door-identity/`](deploy/door-identity/) | **中英双语** — 本地优先门禁身份识别系统 v4.1（纯 CPU 7×24h 人脸/穿着识别 + 可选本地 GPU 视觉 + 可选云端视觉兜底，含纠错台与单元测试） |
| [`deploy/reader/`](deploy/reader/) | **中英双语** — 私人小说书库模块（Legado Web 3.0 独立编排、移动端/iOS PWA 增强补丁 v5、护眼默认配置与连载同步度书源精选脚本） |
| [`deploy/navidrome-smart-shuffle/`](deploy/navidrome-smart-shuffle/) | **中英双语** — Navidrome 自适应推荐歌单引擎（零第三方依赖：听歌行为评分、5 维口味画像、80/20 探索与能量顺滑接歌、可选 1~5 星评分同步，含单元测试） |

## 快速开始

1. **准备配置**：
   ```bash
   cp .env.example .env
   ```
   按你的实际环境修改 `.env` 中的节点 IP（如 `CLOUD_HOST`、`SITE_A_LAN_IP`、`SITE_B_NVR_IP`）、天气经纬度（`WEATHER_LAT` / `WEATHER_LON`）与恢复密钥目录（`RECOVERY_KEY_DIR`）。

2. **部署云端守护与飞书桥接**：
   - 将 [`deploy/systemd/household-monitor.service`](deploy/systemd/household-monitor.service) 与 [`deploy/systemd/household-feishu.service`](deploy/systemd/household-feishu.service) 中的路径与节点参数调整后部署到云端节点。
   - 边缘侧开机等待与 Docker 就绪脚本见 [`deploy/scripts/household-docker-ready.sh`](deploy/scripts/household-docker-ready.sh) 与 [`deploy/systemd/zz-household-ready.init`](deploy/systemd/zz-household-ready.init)。

3. **本地运行只读原型测试**：
   ```bash
   cd deploy/readonly-butler
   python -m unittest discover -v
   ```

4. **本地运行云端监控单测**：
   ```bash
   cd deploy/scripts
   python check-monitor.py
   ```

5. **本地运行各子项目单元测试**（各自独立，无需模型权重或网络）：
   ```bash
   cd deploy/door-identity && PYTHONDONTWRITEBYTECODE=1 python -m unittest discover -s tests -v
   cd ../reader && python -B -m unittest discover -s tests -v
   cd ../navidrome-smart-shuffle && python -m unittest discover -s tests -v
   ```

## 门禁身份识别

[`deploy/door-identity/`](deploy/door-identity/) 是一套本地优先的门禁身份识别与场景播报系统（v4.1），与架构图中的 `door-monitor` 互补：`door-monitor` 负责门禁事件与录像核验，`door-identity` 负责本地身份识别。

- **纯 CPU 7×24h 识别**：YOLOv8 人体检测 + SCRFD 人脸检测 + ArcFace 人脸识别 + OSNet 当日穿着 ReID，4 个轻量 ONNX 引擎常驻旁路由/迷你主机，不依赖大模型。
- **V4.1 防过度自信分层决策**：严格区分“确认身份”与“疑似身份”，疑似只提示、不进当日穿着缓存、不自动扩库。
- **可选视觉补位**：局域网 GPU 主机在线时按需拉起本地视觉大模型生成动作摘要；离线时可开启云端视觉兜底（默认关闭，仅发送去元数据的低清抽帧，不含姓名与底库）。
- **纠错台与测试**：自带 Web 纠错台与一键入库标注；仓库自带不依赖模型权重与外网的单元测试。

详见 [`deploy/door-identity/README.zh-CN.md`](deploy/door-identity/README.zh-CN.md) 与 [`deploy/door-identity/docs/architecture.md`](deploy/door-identity/docs/architecture.md)。

## 私人书库（`deploy/reader/`）

[`deploy/reader/`](deploy/reader/) 封装了家庭私人小说阅读服务（对应架构图中的 `reader`），基于 Legado Web 3.0（`ddsderek/reader`，部署时固定镜像 digest）构建，仅限内网 / Tailscale 免密访问。

- **独立 Docker Compose（`1 GiB` 内存上限）**：仅绑定局域网 / 本机（及可选 Tailscale IP），日常静置内存约 `400 MiB`，CPU 占用 `< 1%`。
- **无侵入前端补丁（`reader-custom.jar`）**：仅增强前端 `index.html`，提供 5 套主题、显式搜索按钮、纯 CSS 移动端默认折叠侧栏，以及 iOS 主屏幕 PWA 自动更新与 `🔄 刷新` 悬浮按钮。
- **连载同步度书源精选**：通过四级漏斗脚本（`curate_book_sources.py` + `verify_serial_all.py`）以低并发（`workers=3`）实测热门在榜连载书最新章同步率，淘汰断更/滞后采集站并强制保护书架在读书源。

详见 [`deploy/reader/README.zh-CN.md`](deploy/reader/README.zh-CN.md) 与 [`deploy/reader/docs/architecture.md`](deploy/reader/docs/architecture.md)。

## Navidrome 自适应推荐歌单（`deploy/navidrome-smart-shuffle/`）

[`deploy/navidrome-smart-shuffle/`](deploy/navidrome-smart-shuffle/) 是一个零第三方依赖、纯 Python 标准库的 Navidrome 自适应推荐歌单引擎——一张会学习你口味的智能歌单，与架构图中的 `songloft / navidrome` 音乐服务配套运行，让私人音乐库拥有像抖音一样的口味学习与顺滑接歌体验，专为车载通勤与日常听歌打造。不修改 Navidrome 源码，不删歌，树莓派 / NAS / OpenWrt 旁路由 / Docker 宿主机均可开箱即跑。

- **听歌行为自动评分**：增量解析 Navidrome 日志中的 `Now Playing` 与 `Scrobbled` 事件（支持多用户隔离与客户端过滤）：收到 Scrobble 提交 +15 分，15 秒内切歌 −25 分，15~60 秒切歌 −10 分，低分曲目每天温和回血。可选的 1~5 星评分同步默认关闭，开启后也完整保留手动评分、播放次数与红心标记。
- **5 维口味画像**：从流派、能量（1~3）、年代、语种、人声五个维度追踪实时偏好（按反馈批次衰减），播完或切歌的影响会扩散到同风格、同能量的其他曲目。
- **80/20 探索 + 顺滑情绪流**：每第 5 个位置优先插入一首未听过且贴合当前口味的试探曲；降低 E1↔E3 跨两级能量硬切的概率，歌手与专辑冷却防腻。
- **停车空闲准实时重排**：配合 `--idle-minutes 15`，会话空闲满 15 分钟（例如已停车下车）才自动重排歌单并触发 `navidrome scan`，听歌中静默跳过。

详见 [`deploy/navidrome-smart-shuffle/README.zh-CN.md`](deploy/navidrome-smart-shuffle/README.zh-CN.md)。

## Grok 集成

[`deploy/scripts/grok_brief.py`](deploy/scripts/grok_brief.py) 用 xAI Grok API 把只读家庭状态快照写成一段中文早报/晚报。只用 Python 标准库，不引入新依赖。

- **输入**：与 [`deploy/readonly-butler/sample.json`](deploy/readonly-butler/sample.json) 同格式的快照（`services`、`backup`、`door`、`inbox`，带 `observed_at`）。
- **隐私**：只把聚合事实发给 Grok——巡检通过/失败、备份收件时间、门禁事件阶段、待办数量；不含人名、地址、凭据或原始消息内容。API Key 只从环境变量读取，不写进代码或配置文件。
- **环境变量**：`GROK_API_KEY`（必填，从 https://console.x.ai/ 获取）；`GROK_MODEL`（可选，默认 `grok-4`）。

```bash
# 先看要发给 Grok 的提示词，不调用 API
python deploy/scripts/grok_brief.py deploy/readonly-butler/sample.json --dry-run

# 写一段早报
GROK_API_KEY="xai-..." python deploy/scripts/grok_brief.py deploy/readonly-butler/snapshot.json --type morning

# 写一段晚报
GROK_API_KEY="xai-..." python deploy/scripts/grok_brief.py deploy/readonly-butler/snapshot.json --type evening
```

未设置 `GROK_API_KEY` 时脚本会直接提示如何设置并退出，不会报错崩溃。

## 隐私与安全原则

- **凭据不入库**：飞书 `App Secret`、米家 `auth.json`、NVR RTSP 密码、OpenSSL 恢复私钥均只保存在运行环境或独立受保护目录（如 `~/.home-butler-recovery-keys`）。
- **异地加密备份**：边缘 SQLite 数据库（使用在线备份 API 生成一致快照）与关键脚本经 OpenSSL CMS（AES-256-GCM）加密后上传云端，云端仅存密文、不存私钥。
- **只读优先**：对门禁、路由器、Home Assistant 状态查询优先采用只读快照或隔离校验，高风险控制操作保留显式确认边界。

## License

[MIT](LICENSE)
