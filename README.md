# Home Butler（智能管家）

多站点家庭自动化、安防巡检、燃气/待办早报、路由器异常监控与云端异地加密备份方案（**主宅边缘旁路由 + 副宅节点 + 云端守护节点 + 飞书交互**）。

> [!NOTE]
> 本仓库为已脱敏的开源版本：所有真实 IP、域名、家庭住址、成员姓名、设备 ID、MAC 地址、Wi-Fi SSID 与凭据均已替换为示例占位值（RFC 5737 / RFC 6598 / RFC 1918 示例网段）。部署前请按 `.env.example` 与各脚本说明替换为你的实际环境配置。

## English Overview

**Home Butler** is a multi-site home automation, security patrol, and daily-brief system: a main-home edge router (Site A) + a secondary-home node (Site B) + a cloud guardian node, linked by Tailscale (WireGuard).

- **Local-first door identity** (`deploy/door-identity/`, v4.1): pure-CPU 7×24h face recognition (YOLOv8 + SCRFD + ArcFace + OSNet clothing ReID), no GPU and no cloud needed. A strict confirmed-vs-suspected decision layer avoids false positives; an optional local GPU vision model and an optional cloud vision fallback (off by default) fill in when needed. Includes a web review UI for labeling and correction.
- **Gas & inbox briefs**: gas-balance estimates remaining gas and sends a 09:00 morning brief; ai-inbox archives documents/images and tracks due tasks.
- **AI chat & fixed commands**: opencode + feishu-bridge for AI conversation and fixed instructions via Feishu.
- **Media & monitoring**: songloft / navidrome for home music and speaker control; beszel + asus-log-monitor for host and router security monitoring.
- **Off-site encrypted backup**: edge databases and key scripts are encrypted with OpenSSL CMS (AES-256-GCM) and stored on the cloud node; the cloud holds ciphertext only, never the private key.

**Privacy**: credentials are never committed (see `.env.example`); all IPs, domains, names, and device IDs in this repo are placeholders. The door-identity system never sends names or face embeddings to the cloud, and the cloud vision fallback is disabled by default.

**Quick start**: copy `.env.example` to `.env`, adjust node IPs and coordinates, then follow the Quick Start section below. Detailed documentation under `docs/` is currently in Chinese; this section is a summary for English readers.

## 架构总览

```mermaid
flowchart TB
    subgraph A["主宅旁路由 · Site A (edge-site-a)"]
        A_net["LAN 192.168.1.2 · TS 100.64.0.11"]
        subgraph A_svc["内网服务 & Docker 容器"]
            door["door-monitor<br/>门禁事件 & 录像核验"]
            gas["gas-balance<br/>燃气估算 & 09:00 早报"]
            inbox["ai-inbox<br/>文档 / 图片归档 & 到期待办"]
            oc["opencode + feishu-bridge<br/>AI 对话 & 固定指令"]
            music["songloft / navidrome<br/>家庭音乐 & 音箱播控"]
            mon["beszel + asus-log-monitor<br/>主机与路由器安全监控"]
        end
    end

    subgraph C["云端守护节点 · Cloud (cloud-node)"]
        C_net["公网 203.0.113.10 · TS 100.64.0.10"]
    end

    subgraph B["副宅节点 · Site B (edge-site-b)"]
        B_net["TS 100.64.0.12"]
        B_nvr["NVR 10.10.0.100"]
    end

    A <-->|"Tailscale (WireGuard)<br/>心跳 / 备份密文 / 状态快照"| C
    C -->|"定时探活 & 飞书告警"| B
```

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
| [`deploy/door-identity/`](deploy/door-identity/) | 本地优先门禁身份识别系统 v4.1（纯 CPU 7×24h 人脸/穿着识别 + 可选本地 GPU 视觉 + 可选云端视觉兜底，含纠错台与单元测试） |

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

## 门禁身份识别

[`deploy/door-identity/`](deploy/door-identity/) 是一套本地优先的门禁身份识别与场景播报系统（v4.1），对应架构图中的 `door-monitor`。

- **纯 CPU 7×24h 识别**：YOLOv8 人体检测 + SCRFD 人脸检测 + ArcFace 人脸识别 + OSNet 当日穿着 ReID，4 个轻量 ONNX 引擎常驻旁路由/迷你主机，不依赖大模型。
- **V4.1 防过度自信分层决策**：严格区分“确认身份”与“疑似身份”，疑似只提示、不进当日穿着缓存、不自动扩库。
- **可选视觉补位**：局域网 GPU 主机在线时按需拉起本地视觉大模型生成动作摘要；离线时可开启云端视觉兜底（默认关闭，仅发送去元数据的低清抽帧，不含姓名与底库）。
- **纠错台与测试**：自带 Web 纠错台与一键入库标注；仓库自带不依赖模型权重与外网的单元测试。

详见 [`deploy/door-identity/README.md`](deploy/door-identity/README.md) 与 [`deploy/door-identity/docs/architecture.md`](deploy/door-identity/docs/architecture.md)。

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
