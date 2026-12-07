# home-door-identity

[English](README.md) | **简体中文**

> **Local-first door-access identity & scene-reporting system.**  
> 7×24h 纯 CPU 本地身份识别 + 按需本地 GPU 视觉大模型摘要 + 可选云端视觉兜底。

---

## 适合谁

- **有迷你主机 / 旁路由 + IP 摄像头 + Home Assistant 的自托管用户**：x86_64/ARM64 Linux、≥2 GiB 可用内存，纯 CPU 就能 7×24h 常驻，不用 GPU、不用上云、不用订阅。
- **不想用云端门铃的人**：Ring、Nest 这类要上云、要订阅、数据出内网；这套系统默认全部本地，云端兜底默认关闭。
- **想要“认不出就说不知道”、而不是猜错的人**：V4.1 的核心就是防过度自信，宁可报“疑似/未知”也不错认。

## 与同类方案的区别

| 方案 | 定位 | 识别 | 硬件 | 备注 |
| --- | --- | --- | --- | --- |
| Frigate | 完整 NVR（录像 + 物体检测） | 物体检测为主，不做人脸身份 | 推荐 Coral TPU/GPU，CPU 也能跑但吃力 | 功能最全，但不是为“门口认人”设计的 |
| Double Take | Frigate 的人脸识别插件 | 依赖 Frigate + 外部人脸后端（CompreFace / DeepStack 等） | 随 Frigate | 需要先跑通 Frigate，再接人脸服务 |
| CodeProject.AI | 通用人脸 / 物体 AI 服务器 | 模块多，人脸、物体、场景都有 | 较重，Windows/.NET 倾向 | 通用后端，不是开箱即用的门禁系统 |
| **home-door-identity（本项目）** | **门口身份识别专用** | **人脸 + 穿着 ReID，确认/疑似分层** | **纯 CPU 迷你主机即可** | **独立运行，不依赖 Frigate；自带纠错台；默认不出内网** |

一句话：Frigate 是“看家录像”，Double Take 是“给 Frigate 加人脸”，CodeProject.AI 是“通用 AI 后台”；这个项目是“门口认人”本身，只做这一件事，并且只认有把握的。

---

## 核心特性

1. **纯 CPU 7×24h 独立识别（`door-identity`）**
   - 在无 GPU 的旁路由 / 迷你主机（x86_64/ARM64 Linux，建议 ≥2 GiB 可用内存）上常驻 4 个轻量 ONNX 引擎：**YOLOv8 人体检测 + SCRFD 人脸检测 + ArcFace 512 维人脸识别 + OSNet 512 维当日穿着 ReID**。
   - **不依赖任何大模型**即可完成日常成员识别，自带 Web 纠错台与一键入库标注。
2. **V4.1 防过度自信分层决策**
   - 严格区分 **`确认身份`（`s1 >= 0.42, margin >= 0.08`）** 与 **`疑似身份`（`0.34–0.42`，仅提示不进当日穿着缓存）**。
   - 支持站点常住成员时间窗、竞争访客防误判阻断、L2 跨身份边际检查（`osnet_cos >= 0.76, margin >= 0.05`）以及可选单目透视身高先验。
3. **按需本地 GPU 视觉补位（`local-vision-pc`，可选实验组件）**
   - 当局域网 GPU 主机在线时，由轻量守护进程按需拉起 `llama-server`（如 `Qwen4-35B-A3B`）生成 1–2 句动作与衣着摘要；空闲 125 秒自动卸载释放显存。
4. **可选云端视觉兜底（`door-reporter`，默认关闭）**
   - 当本地 GPU 主机离线且仍有未确认人员时，才触发 OpenAI 兼容多模态 API（受每日/每月 SQLite 配额账本限制）。
   - **数据边界说明**：云端请求**不发送**姓名、人脸底库向量或站点档案，仅发送裁剪时间戳并去元数据的低清抽帧（`768px` JPEG）与通用场景 Prompt；但在**同一段视频同时包含已确认人员与未知人员**的混合事件中，启用云端兜底仍会发送该事件的整组抽帧（画面本身仍可能包含可识别的人脸或环境特征）。如要求绝对不出内网，请保持 `CLOUD_VLM_ENABLED=false`。

---

## V4.1 阈值与调参思路

设计原则只有一条：**宁可认不出，也不认错**（精确率优先于召回率）。所有阈值都围绕这个原则定，默认值在 `config/thresholds.example.json`（`l1_face` / `l2_osnet` / `site_residents` / `height_prior`）。

### L1 人脸：三档判定

| 档位 | 条件 | 含义 |
| --- | --- | --- |
| 确认身份 | 人脸 ≥22px 且 `s1 ≥ 0.42` 且 `margin ≥ 0.08` | 只有分数够高、且明显高于第二名，才叫出名字 |
| 确认身份（小脸通道） | 人脸 16–22px 且 `s1 ≥ 0.44` 且 `margin ≥ 0.10` | 脸越小特征越不可靠，门槛反而更高 |
| 疑似身份 | 人脸 ≥18px 且 `s1 ≥ 0.34` 且 `margin ≥ 0.04` | 只提示、不进当日穿着缓存、不自动扩库，等人工在纠错台确认 |
| 陌生人 / 未确认 | 低于疑似线 | 报“陌生人”或“未确认”，不猜名字 |

**为什么是 0.42 / 0.08？** `s1` 是 ArcFace 余弦相似度，0.42 是在实测的摄像头角度、光照下能把家人和访客稳定分开的下限；`margin`（第一名与第二名的分差）≥0.08 是为了防止两个长得像的人互相顶掉——只看绝对分不够，必须“赢得清楚”。小脸通道把 `s1` 提到 0.44、`margin` 提到 0.10，是因为小脸的有效特征少，更容易撞分。

### 访客更严格

非常住成员（访客）想被直接叫出名字，门槛更高：人脸 ≥24px 且 `s1 ≥ 0.46`，且要比常住成员最高分高出 `0.08` 以上。因为系统对访客没有“应该出现”的先验，宁可漏报也不错报。

**竞争阻断**：即使访客没达到直接叫名门槛，只要其分数 `≥0.42` 或高于常住最高分，就会参与常住成员的 `margin` 竞争计算——防止一个高分访客把常住成员“挤”成误确认。

### L2 当日穿着接力：只做“接力”，不单独认人

穿着（OSNet）本身比人脸弱得多，所以 L2 绝不单独认人，只在同时满足以下全部条件时才做接力：

- 当日同站点已有该成员的**确认**缓存（`never_identify_alone=true`）；
- 同自然日、同站点、不跨成人/儿童集合；
- 相对身高差 `|Δrel_h| ≤ 0.22`；
- 穿着余弦 `osnet_cos ≥ 0.76`，且 Top-1 与 Top-2 不同成员的分差 `≥ 0.05`。

任何一条不满足就降级为疑似或未知。穿着是“佐证”，不是“证据”。

### 身高透视先验（可选，默认关闭）

按站点配置地面脚点 `y2` 做透视校准后，当 `s1 < 0.55` 时，否决明显不合理的成人/儿童误判（例如把小孩认成大人）。默认关闭，因为需要逐站点标定；开启前先确认你的摄像头角度和标定值。

### 调参建议

- **误认（把 A 认成 B）**：先收紧 `s1_min`（如 0.42→0.45）和 `margin_min`（如 0.08→0.10），再看是不是底库里有长得像的两个人需要拆分或补拍角度。
- **漏认（家人总报疑似/未知）**：先检查底库质量（是否只有一张正脸、有没有戴眼镜/帽子的样本），再放宽 `suspect_s1_min`（如 0.34→0.32）让更多进疑似、由人工在纠错台确认后入库，不要直接放宽确认线。
- **访客总被误认成家人**：收紧 `visitor_s1_min`（如 0.46→0.48）或提高 `visitor_over_resident_margin`。
- 改阈值后用 `tests/test_v41_core.py` 回归，并到纠错台看一批真实事件再定。

---

## 整体架构

```mermaid
flowchart LR
    HA[Home Assistant 门磁/传感器] --> Trigger[examples/ha_rtsp_trigger.py<br/>ffmpeg 抓取 10s RTSP 视频]
    Trigger --> Reporter[door-reporter<br/>融合调度与播报]
    Reporter -->|POST /api/identify| Identity[door-identity V4.1<br/>纯 CPU 4x ONNX + Review UI]
    Identity -->|confirmed / suspected / unknown| Reporter

    Reporter -->|可选 PC 在线: 动作摘要| LocalPC[local-vision-pc<br/>按需拉起 llama-server<br/>125s 空闲卸载]
    Reporter -->|可选 PC 离线且有未知人员| Cloud[Cloud VLM API<br/>仅发去元数据抽帧, 零姓名/零档案]
    Reporter -->|最终消息| Webhook[Webhook 通知]
```

---

## 数据流与隐私边界

| 数据类型 | 本地识别服务 (`door-identity`) | 本地 GPU 主机 (`local-vision-pc`) | 第三方云端 (`door-reporter` 可选) |
| :--- | :---: | :---: | :---: |
| 原始门禁视频 / 人脸裁剪图 | ✅ 本地存储 | ❌ 仅传 1–3 张抽帧 | ⚠️ 开启后传 2–3 张去元数据低清帧 |
| 人脸底库向量 (`.npz`) / 当日缓存 | ✅ 本地存储 | ❌ 不接触 | ❌ **永不发送** |
| 成员姓名 / 站点档案 | ✅ 本地配置 | ⚠️ 仅作文字 Prompt 提示 | ❌ **永不发送** |

> **安全提示**：`docker-compose.example.yml` 默认将纠错台绑定在 `127.0.0.1:18491`。如需在局域网其他设备访问，请先在 `.env` 设置强随机 `REVIEW_UI_TOKEN`，并在访问 URL 后附带 `?token=...` 或请求头 `Authorization: Bearer ...`。

---

## 快速开始（零 HA 最小闭环）

> 以下命令都在 `deploy/door-identity/` 目录下执行。从主仓库根目录 clone 后先进入该目录：
>
> ```bash
> cd deploy/door-identity
> ```

### 1. 准备 4 个 ONNX 模型（放入 `./models/`）

`door-identity` 启动时会从 `/app/data/models/`（由 Compose 从宿主机 `./models` 只读挂载）加载以下 4 个模型，请确保输入输出张量契约一致：

| 文件名 | 用途 | 输入张量契约 | 输出张量契约 | 来源与许可提示 |
| :--- | :--- | :--- | :--- | :--- |
| `yolo26l-dml-960x544.onnx` | 人体检测 | RGB `float32 [1,3,544,960]` (`0..1`) | `[1,N,6]` (`x1,y1,x2,y2,score,cls`, `cls==0` 为人，含端到端 NMS) | Ultralytics YOLO ONNX 导出（`imgsz=544,960 nms=True`）；需遵守对应 YOLO 版本上游许可 |
| `det_10g.onnx` | SCRFD 人脸检测 | BGR→RGB `float32 [1,3,640,640]` (`(x-127.5)/128`) | 9 路输出（stride 8/16/32 的 scores/bboxes/kps，每格 2 anchor） | InsightFace `buffalo_l`（**上游权重限非商业研究用途**） |
| `w600k_r50.onnx` | ArcFace 人脸特征 | RGB `float32 [1,3,112,112]` (`(x-127.5)/127.5`) | `[1,512]` L2 归一化向量 | InsightFace `buffalo_l`（**上游权重限非商业研究用途**） |
| `osnet_ain_x1_0_msmt17.onnx` | OSNet 穿着 ReID | RGB `float32 [N,3,256,128]` (动态 batch, ImageNet 均值方差) | `[N,512]` L2 归一化向量 | Torchreid ONNX 导出（遵守上游开源许可） |

### 2. 复制配置与环境变量

```bash
cp .env.example .env
cp config/thresholds.example.json config/thresholds.json
cp config/site_profiles.example.json config/site_profiles.json
```

按你的实际站点与成员修改 `.env`、`config/thresholds.json` 和 `config/site_profiles.json`（均已加入 `.gitignore`）。

### 3. 启动 CPU 识别服务并等待就绪

```bash
docker compose -f docker-compose.example.yml up -d --build door-identity
```

检查健康状态：

```bash
curl http://127.0.0.1:18491/health
```

### 4. 单段样片 Dry-Run 闭环测试（无需 Home Assistant）

将一段测试 `.mp4` 放入 `./data/clips/test.mp4` 后执行：

```bash
docker compose -f docker-compose.example.yml run --rm --no-deps --entrypoint python3 ha-trigger \
  -c "import sys; sys.path.insert(0, '/app/reporter'); import door_split_report as dsr; print(dsr.query_identity('clips/test.mp4', 'Entry-North'))"
```

首次运行时底库为空，服务会正常返回 `unknown` 并在纠错台生成裁剪图；打开 `http://127.0.0.1:18491/` 点击成员按钮即可完成首次建库。

### 5. （可选）启用 Home Assistant 实时监听

在 `.env` 中配置 `HA_WS_URL`、`HA_TOKEN` 和 `SENSOR_MAP_JSON` 后，用 `--profile ha` 启动：

```bash
docker compose -f docker-compose.example.yml --profile ha up -d
```

---

## 离线测试

仓库自带不依赖模型权重和外网的单元测试：

```bash
PYTHONDONTWRITEBYTECODE=1 python -m unittest discover -s tests -v
```

---

## License

本仓库自研代码采用 [MIT License](LICENSE)。  
上述第三方 ONNX 模型权重不包含在本仓库中，下载与使用需分别遵守各自上游许可证（特别是 InsightFace `buffalo_l` 模型的非商业研究用途限制）。
