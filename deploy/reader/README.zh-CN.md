# 私人书库模块（`deploy/reader/`）

[English](README.md) | **简体中文**

基于 Legado Web 3.0（[`ddsderek/reader`](https://hub.docker.com/r/ddsderek/reader)，部署时固定镜像 digest）构建的独立私人小说阅读模块，提供**免密内网隔离部署、移动端 & iOS PWA 增强补丁（v5）、护眼绿默认排版配置，以及基于在榜连载书同步率的书源精选工具链**。

> [!WARNING]
> **安全与合规说明**
> - 本方案面向家庭内网 / Tailscale 组网使用，`READER_APP_SECURE=false` 为免密模式，**严禁**将 `READER_PORT` 直接暴露到公网或配置路由器公网端口转发。
> - 本仓库不内置任何书源 JSON、小说正文或编译后的 `.jar` 二进制文件；请按需自行配置书源并遵守当地法律法规与目标站点规则。

## 运行前置依赖

- Docker Engine + Docker Compose v2（`docker compose`）
- Python **3.10+**（仅使用标准库，无需额外 `pip` 依赖）
- JDK（`jar` 命令，仅在制作可选 `reader-custom.jar` 前端补丁时需要）

## 核心特性

1. **独立且加固的 Docker Compose 编排（容器 `1 GiB` / JVM 堆 `512 MiB` 上限）**
   - 使用独立目录与编排文件（锁定镜像 digest、`java -Xmx512m`、只读挂载 `reader-custom.jar`、`json-file` 日志轮转 `10m x 3`）；静置内存约 `350–450 MiB`，CPU 占用 `< 1%`。
   - 仅绑定局域网 / 本机回环（以及可选的 Tailscale 虚拟网卡 IP）。
2. **无侵入前端补丁（`scripts/build_ui_patch.py`，版本 `20261208-v5`）**
   - 不改动后端源码，仅向 `reader.jar` 内的 `BOOT-INF/classes/web/index.html` 注入 CSS 与 JS：
     - **5 套主题换肤**：苹果白、微信读书、羊皮纸、护眼绿、深夜黑（`🎨 换肤`，保存在浏览器 `localStorage`）。
     - **显式搜索按钮**：在搜索框旁插入可见「搜索」按钮并补齐 `enterkeyhint="search"`。
     - **纯 CSS 移动端默认折叠**：`<= 768px` 视口下默认折叠左侧设置栏，首屏直接展示「书架」。
     - **iOS 主屏幕 PWA 自动更新**：打开或切回前台时比对 `reader-ui-ver` 与 `/reader3/getUserConfig` `@updateTime`，异步清理旧缓存并支持手动 `🔄 刷新`。
3. **护眼绿默认阅读配置（`config/userConfig.example.json`）**
   - 预设 `"专属护眼绿"`（`#C8ECC8` 背景、`#162B16` 文字、`20px` 字号、`1.7` 行高、`animateMSTime: 0` 消除左右翻页动画卡顿）。
4. **在榜连载书同步度书源精选（`scripts/curate_book_sources.py` 与 `scripts/verify_serial_all.py`）**
   - 聚合公开开源书源库并做公网 HTTP 连通预筛（默认拦截内网/回环地址防范 SSRF），随后导入测试用 Reader 实例并以低并发（`workers=3`、`timeout=8s`、每 60 源保存作用域隔离的 checkpoint）实测用户指定的**热门在榜连载书**。
   - 直接淘汰章节数不足 Top 5 中位数 `75%` 的断更/滞后采集站，同时无条件保护当前书架在读书源。
5. **7 天周检 + 30 天隔离沙盒自动扩源**
   - **7 天周检（`scripts/weekly_verify_sources.py`、`scripts/run_weekly_verify.example.sh`）**：优先读取书架在读书名并用 `config/benchmark_books.example.json` 兜底；全 0 命中自动熔断，书架源与轻小说源免疫，**连续 2 周异常**才自动停用（`enabled: false`，写前自动备份，并沉淀 `latest_benchmark_ref.json`）。
   - **30 天沙盒月扩（`scripts/monthly_expand_sources.py`、`scripts/run_monthly_expand.example.sh`）**：启动临时 `--rm` 容器 `reader-sandbox`（仅绑定 `127.0.0.1:14396`，`-Xmx384m`）测速增量新源，取 `max(沙盒命中, 周检基准)` 防止低基准误判；当生产有效普通源 `< 40` 时自动按需进补（否则仅归档 `candidates_YYYYMM.json`），支持可选 `READER_NOTIFY_WEBHOOK` 推送通知。

## 快速开始

### 1. 启动容器

```bash
cd deploy/reader
cp .env.example .env
# 按实际环境修改 .env 中的 READER_LAN_IP、READER_DATA_DIR 与 READER_PORT
set -a && . ./.env && set +a
DATA_DIR="${READER_DATA_DIR:-./data}"
mkdir -p "$DATA_DIR/logs" "$DATA_DIR/storage"
chown -R 1000:1000 "$DATA_DIR/logs" "$DATA_DIR/storage"
chmod 750 "$DATA_DIR/logs" "$DATA_DIR/storage"
docker compose -f docker-compose.example.yml --env-file .env up -d
```

验证接口连通性（端口如在 `.env` 中自定义请同步替换）：

```bash
curl -s "http://127.0.0.1:${READER_PORT:-4396}/reader3/getBookSources" | head -c 200
```

### 2. （可选）制作并挂载移动端 & PWA 补丁

直接从运行中的容器拷贝 `reader.jar` 并原位解压打补丁，确保前后端版本完全一致：

```bash
mkdir -p out/jar/BOOT-INF/classes/web
docker cp reader:/app/bin/reader.jar "$DATA_DIR/reader-custom.jar"
python scripts/build_ui_patch.py --input-jar "$DATA_DIR/reader-custom.jar" --output out/index.html
cp out/index.html out/jar/BOOT-INF/classes/web/index.html
jar uf "$DATA_DIR/reader-custom.jar" -C out/jar BOOT-INF/classes/web/index.html
chown 1000:1000 "$DATA_DIR/reader-custom.jar"
```

随后取消 `docker-compose.example.yml` 中 `reader-custom.jar:/app/bin/reader.jar:ro` 的注释并重建容器（`docker compose -f docker-compose.example.yml --env-file .env up -d`）。

### 3. （可选）写入默认护眼配置

直接写入容器数据 JSON 前务必先停止容器并设置属主权限：

```bash
docker stop reader
mkdir -p "$DATA_DIR/storage/data/default"
if [ -f "$DATA_DIR/storage/data/default/userConfig.json" ]; then cp "$DATA_DIR/storage/data/default/userConfig.json" "$DATA_DIR/storage/data/default/userConfig.json.bak"; fi
cp config/userConfig.example.json "$DATA_DIR/storage/data/default/userConfig.json"
chown 1000:1000 "$DATA_DIR/storage/data/default/userConfig.json"
chmod 600 "$DATA_DIR/storage/data/default/userConfig.json"
docker start reader
```

### 4. （可选）筛选精选书源

评估外部第三方未审书源规则时，务必指向**独立、限制外网暴露的临时测试实例**（例如 `127.0.0.1:4397`），避免污染主书库：

```bash
# 启动临时隔离测试容器
# （沙盒用 :latest 是有意的：一次性容器；生产部署固定 digest，见 docker-compose.example.yml）
docker run -d --name reader-sandbox --rm --memory=1024m -p 127.0.0.1:4397:8080 ddsderek/reader:latest

# 第一步：聚合公开源并做 HTTP 连通预筛 -> ./cache/http_alive.json
python scripts/curate_book_sources.py --reader-base http://127.0.0.1:4397/reader3 --allow-empty-shelf --stage http-only

# 第二步：显式确认导入沙盒并做连载同步度实测 -> ./out/curated_all.json
python scripts/verify_serial_all.py \
  --reader-base http://127.0.0.1:4397/reader3 \
  --import-to-reader --allow-empty-shelf \
  --serial-books "在榜连载书A,在榜连载书B"

docker stop reader-sandbox
```

### 5. （可选）7 天周检与 30 天沙盒月扩

复制 `config/benchmark_books.example.json` 为 `config/benchmark_books.json` 并填写 `fallback_books`，可手动演练或写入 `cron`：

```bash
# 7 天周检演练
sh scripts/run_weekly_verify.example.sh --dry-run

# 30 天隔离沙盒扩源演练（若运行在透明代理 198.18.0.0/15 环境下可追加 --allow-fake-ip）
sh scripts/run_monthly_expand.example.sh --dry-run
```

## 离线单元测试

```bash
cd deploy/reader
python -B -m unittest discover -s tests -v
```

完整架构、升级回滚流程与容器 1 GiB 内存保护规范见 [`docs/architecture.md`](docs/architecture.md)。
