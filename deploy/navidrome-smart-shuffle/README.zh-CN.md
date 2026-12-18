# Navidrome Smart Shuffle

[简体中文](README.zh-CN.md) | [English](README.md)

一个**零第三方依赖、纯 Python 标准库**的 Navidrome 自适应推荐歌单引擎——让你的私人音乐库拥有像抖音（TikTok）一样的口味学习与顺滑接歌体验，专为**车载通勤**与**日常听歌**打造。

不修改 Navidrome 源码，不删歌，树莓派 / NAS / OpenWrt 旁路由 / Docker 宿主机均可开箱即跑。

---

## 核心亮点

1. **听歌行为自动评分 + 迟滞 1~5 星同步**：
   - 增量解析 Navidrome 日志中的 `Now Playing` 与 `Scrobbled` 事件（支持多用户隔离、客户端名归一化与未知歌手 `"Artist - Title"` 兼容）。
   - **独立 Scrobble 归因**：支持离线缓存补传（`accept_offline_scrobbles`）与停车熄火 >15 分钟续播；内置 `timestamp` 重试去重、`<1.5s` 预加载防误判，以及异步乱序 Scrobble 自动回滚误判切歌。
   - **平滑动力学**：`Scrobble` 采用上行饱和阻尼（上限 `300`）与同批重复降权；低分曲目每日 `+1` 回血，高分曲目按实际间隔天数温和均值回归（`0.992^days`），长假停听或高频 Cron 均不失真。
   - **默认关闭数据库评分写入**（`"sync_ratings": false`）；开启后通过 12~15 分迟滞死区防抖、`synced_ratings` 精准识别手动改星（`preserve_manual_ratings: true`），且默认 `rate_unplayed: false` 不对未听新歌写 3★，完整保留 `play_count`、`play_date` 和红心 `starred`。
2. **曝光归一化 5 维口味画像（Bayesian EMA `tag_scores`）**：
   - 从流派（`genre`）、能量（`energy: 1~3`）、年代（`era`）、语种（`lang`）、人声（`vocal`）五个维度追踪实时偏好，按相对全局基线的超额偏好归一化，消除曲库大类标签垄断与定时任务频率耦合。
   - 播完或切歌不仅影响单曲权重，还会**扩散影响同风格、同能量的其他曲目**。
3. **双层永不枯竭探索 + 顺滑情绪流**：
   - **双层探索**：每第 5 个位置优先插入未听新歌（`explore`，`play_count == 0`）；新歌听完后平滑过渡至久未重温池（`revisit`）并给予 1~2 次听歌的新歌保护加成，避免老歌长期霸榜。
   - **防腻冷却与加速**：支持合唱/多歌手拆分（`、` / `/` / `&` / `feat.`）与先硬后软两阶段冷却；针对单一歌手占比 >30% 自动启用前 20 严格防连续 + 后段压缩防扎堆，配合自适应 `candidate_top_k: 0` 实现万首曲库 $O(N \log K)$ 极速排布。
   - **顺滑接歌**：降低 `E1 ↔ E3` 跨两级能量硬切概率；连续 3 首同能量或同流派后主动倾向平滑换档，减少听觉疲劳。
4. **停车空闲 15 分钟准实时重排**：
   - 配合 `--idle-minutes 15`，检测到目标会话达到 15 分钟空闲（例如已停车下车）才自动重排歌单并触发 `navidrome scan`；无新事件或仍在听歌时静默跳过。

---

## 工作原理

```mermaid
flowchart LR
    A[手机 / 车载客户端听歌] --> B[Navidrome 日志 Now Playing / Scrobbled]
    B --> C[行为识别: Scrobble / 切歌间隔]
    C --> D[更新单曲权重 + 5维口味画像 tag_scores]
    D --> E["可选: 同步 1~5 星评分到 navidrome.db (默认关闭)"]
    D --> F[80/20 探索 + 能量顺滑序列编排]
    F --> G[原子写入置顶歌单 ★ Smart Favorites.m3u]
    G --> H[触发 navidrome scan 入库]
```

---

## 快速上手

### 1. 准备配置文件

```bash
git clone https://github.com/Duskeian/home-butler.git
cd home-butler/deploy/navidrome-smart-shuffle
cp config.example.json config.json
```

编辑 `config.json`（若 Navidrome 中只有一个用户，`username` 和 `user_id` 可留空自动识别）：

```json
{
  "db_path": "/path/to/navidrome/data/navidrome.db",
  "playlist_path": "/path/to/music/★ 喜欢的歌.m3u",
  "username": "your_navidrome_username",
  "player_filter": "",
  "sync_ratings": false
}
```

> **关于 `player_filter`**：留空表示统计目标用户所有客户端的播放记录；如果只想针对特定客户端（如 `Primuse`、`Symfonium`、`Amperfy`）统计，填入对应客户端名即可。

### 2. 生成曲库 5 维画像（一次性）

**零依赖规则模式（开箱即用）：**

```bash
python3 tagger.py --config config.json
```

**可选：接入任意 OpenAI 兼容 LLM 接口批量高精度打标（支持本地 Ollama / llama-swap / OpenAI）：**

> 隐私说明：开启 `--llm` 时，仅会向配置的 `OPENAI_API_BASE`（默认为 `https://api.openai.com/v1`）发送曲目的 `id`、`artist`、`title`、`db_genre` 和 `year`，**不会发送**文件路径、用户名或播放历史。建议优先使用 `OPENAI_API_KEY` 环境变量传递密钥。

```bash
OPENAI_API_BASE="http://127.0.0.1:11434/v1" \
OPENAI_API_KEY="sk-xxx" \
OPENAI_MODEL="qwen2.5:14b" \
python3 tagger.py --config config.json --llm --overwrite
```

### 3. 预览与定时任务（推荐宿主机 Cron，无需挂载 Docker Socket）

先用 `--dry-run` 预览一次结果（不改数据库、状态或歌单）：

```bash
python3 navidrome_smart_shuffle.py --config config.json --force --dry-run
```

确认无误后运行并配置宿主机 Cron：

```bash
chmod +x run.sh
./run.sh --force
```

```cron
# 达到 15 分钟空闲时自动重排，无新事件或仍在听歌时静默跳过
*/15 * * * * /usr/bin/flock -n /tmp/nss.lock /bin/sh /path/to/navidrome-smart-shuffle/run.sh --idle-minutes 15 --quiet >> /path/to/navidrome-smart-shuffle/cron.log 2>&1

# 每日凌晨检查（无新事件仍会跳过）
40 3 * * * /usr/bin/flock -n /tmp/nss.lock /bin/sh /path/to/navidrome-smart-shuffle/run.sh >> /path/to/navidrome-smart-shuffle/cron.log 2>&1
```

> 如需 Docker sidecar 参考，请见 [docker-compose.example.yml](docker-compose.example.yml)（注意：挂载 `docker.sock` 具有较高宿主机权限，生产环境更推荐上述宿主机 Cron 方案）。

---

## 配置项与环境变量

所有配置项均支持在 `config.json` 中设置，也支持通过对应环境变量覆盖：

| 配置键 | 环境变量 | 默认值 | 说明 |
| --- | --- | --- | --- |
| `db_path` | `NSS_DB_PATH` | `/data/navidrome.db` | Navidrome SQLite 数据库路径 |
| `log_path` | `NSS_LOG_PATH` | `./latest_events.log` | 事件日志路径（相对路径基于配置文件目录） |
| `state_path` | `NSS_STATE_PATH` | `./state.json` | 权重与口味状态文件（`0600` 权限） |
| `profiles_path` | `NSS_PROFILES_PATH` | `./track_profiles.json` | 5 维曲库画像文件（`0600` 权限） |
| `playlist_path` | `NSS_PLAYLIST_PATH` | `/music/★ Smart Favorites.m3u` | 输出歌单路径（`0644` 权限） |
| `username` / `user_id` | `NSS_USERNAME` / `NSS_USER_ID` | `""` | 目标用户（单用户库可留空） |
| `library_ids` | — | `[]` | 限定曲库 ID 列表（默认按 Navidrome 用户权限自动过滤） |
| `player_filter` | `NSS_PLAYER_FILTER` | `""` | 客户端过滤关键字（留空=所有客户端） |
| `sync_ratings` | `NSS_SYNC_RATINGS` | `false` | 是否同步 1~5 星评分到 Navidrome 数据库 |
| `preserve_manual_ratings` | `NSS_PRESERVE_MANUAL_RATINGS` | `true` | 开启评分同步时是否保留用户手动设置/修改的评分 |
| `rate_unplayed` | `NSS_RATE_UNPLAYED` | `false` | 开启评分同步时是否为从未播放/互动的新歌写入默认 3★ |
| `local_tz_offset_hours` | `NSS_TZ_OFFSET_HOURS` | `8` | 本地时区偏移（小时） |
| `explore_interval` | `NSS_EXPLORE_INTERVAL` | `5` | 探索位间隔（`5` 即每第 5 首优先探索） |
| `artist_cooldown` | `NSS_ARTIST_COOLDOWN` | `6` | 同歌手冷却窗口大小（支持多歌手拆分） |
| `album_cooldown` | `NSS_ALBUM_COOLDOWN` | `2` | 同专辑冷却窗口大小 |
| `candidate_top_k` | `NSS_CANDIDATE_TOP_K` | `0` | 候选窗口大小（`0` 为按池规模自适应，正数则固定） |
| `min_skip_seconds` | `NSS_MIN_SKIP_SECONDS` | `1.5` | 预加载防抖阈值（小于该秒数的切换不计入切歌） |
| `fast_skip_seconds` | `NSS_FAST_SKIP_SECONDS` | `15.0` | 快速切歌判定阈值（秒） |
| `medium_skip_seconds` | `NSS_MEDIUM_SKIP_SECONDS` | `60.0` | 中途切歌判定阈值（秒） |
| `max_scrobble_gap_seconds` | `NSS_MAX_SCROBBLE_GAP_SECONDS` | `900.0` | 严格配对模式及异端日志排除的最大间隔（秒） |
| `accept_offline_scrobbles` | `NSS_ACCEPT_OFFLINE_SCROBBLES` | `true` | 是否接受离线补传及暂停 >15 分钟续播的独立 Scrobble |

---

## 注意事项

- **客户端缓存**：手机端（如 Primuse / Amperfy）在播放过程中通常会把当前队列缓存在本地，服务端更新歌单后，需在客户端**下拉刷新歌单**或**下次重新点开歌单**生效。
- **备份建议**：如计划开启 `"sync_ratings": true` 写入 `navidrome.db`，首次运行前请先备份数据库文件。

## License

[MIT](LICENSE)
