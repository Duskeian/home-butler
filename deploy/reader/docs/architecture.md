# 私人书库模块架构与维护手册（脱敏版）

## 一、模块定位与系统架构

```mermaid
flowchart TD
    Phone["iPhone Safari / 主屏幕 PWA"] -->|"LAN 192.168.1.2:4396<br/>Tailscale 100.64.0.11:4396"| Docker["边缘节点 Docker 容器: reader (mem_limit: 1024m)"]
    Docker -->|"挂载 /app/bin/reader.jar"| Jar["reader-custom.jar<br/>(移动端增强 + PWA 自动更新补丁 v5)"]
    Docker -->|"挂载 /storage"| Storage["持久化目录 ./data/storage/data/default/"]
    Storage --> Configs["bookSource.json / bookshelf.json<br/>userConfig.json / replaceRule.json"]
    Storage --> Cache["书架章节本地缓存<br/>(点击「下载全部」落盘于服务端)"]
    Docker -->|"低并发实测 (workers=3)"| Sources["外部书源站点"]
```

### 1. 隔离与安全边界
- **独立编排**：使用 `deploy/reader/docker-compose.example.yml` 独立部署，不修改宿主机其他服务的 `docker-compose.yml`。
- **免密内网隔离**：`READER_APP_SECURE=false` 仅用于家庭局域网与 Tailscale 虚拟网段，**严禁**在路由器做公网端口映射或直接暴露至公网。
- **内存硬上限**：容器配置 `mem_limit: 1024m`。日常静置内存约 `350–450 MiB`，CPU 占用 `< 1%`；500 章小说全本缓存约占 `2–5 MB` 磁盘。

### 2. 数据归属与离线说明
- 在 Web 端点击**「下载全部」**时，章节正文缓存在服务端容器的 `storage/data/default/<书名_作者>/` 目录，不占用手机存储空间；内网/Tailscale 连通时翻页直接读取服务端本地缓存秒开。
- 若需彻底断网（如飞行模式）阅读，需在阅读器设置中执行「本地缓存」或导出 TXT/EPUB 到本地阅读 App。

---

## 二、UI 补丁架构（`scripts/build_ui_patch.py`，v5）

在不改动后端 Java 代码的前提下，仅对 `BOOT-INF/classes/web/index.html` 注入前端样式与脚本：

1. **纯 CSS 移动端首屏默认折叠**：`@media (max-width: 768px)` 下默认折叠 `.navigation-inner-wrapper > .search-wrapper ~ *` 与浮动图标，使「书架」直接呈现在首屏上部；提供 `#reader-mobile-settings-toggle` 按钮切换展开。
2. **显式搜索按钮**：通过 `MutationObserver` 为 `搜索书籍` / `搜索书籍内容` 输入框插入「搜索」按钮并设置 `enterkeyhint="search"`。
3. **5 套主题与悬浮控制栏**：右下角 `#reader-fab-bar` 仅在首页（`.index-wrapper`）显示，进入章节阅读页自动隐藏；支持苹果白、微信读书、羊皮纸、护眼绿、深夜黑切换并保存在浏览器 `localStorage`。
4. **iOS 主屏幕 PWA 自动更新**：注入 `<meta name="reader-ui-ver" content="20261208-v5">`，首页加载或 `visibilitychange` 切回前台时比对版本与 `/reader3/getUserConfig` `@updateTime`，采用 fire-and-forget 异步注销 Service Worker 与清理 `caches`，随后跳转刷新；每次更新补丁务必同步递增 `UI_VERSION`。

---

## 三、维护与回滚 SOP

### 1. 修改容器 JSON 铁律
通过宿主机直接替换 `bookSource.json`、`userConfig.json` 等文件前，**必须**：
```bash
docker stop reader
cp userConfig.json data/storage/data/default/userConfig.json
chown 1000:1000 data/storage/data/default/userConfig.json
chmod 600 data/storage/data/default/userConfig.json
docker start reader
```

### 2. 升级镜像与回滚 UI 补丁
- **升级**：`docker compose -f docker-compose.example.yml --env-file .env pull && docker compose -f docker-compose.example.yml --env-file .env up -d`，随后重新运行 `scripts/build_ui_patch.py --input-jar ...` 生成新版 `reader-custom.jar` 并重启。
- **回滚**：在 `docker-compose.example.yml` 中注释掉 `reader-custom.jar:/app/bin/reader.jar:ro` 挂载行，执行 `docker compose -f docker-compose.example.yml --env-file .env up -d` 即可秒级恢复官方原版前端。

---

## 四、书源四级漏斗与连载同步度筛选策略

公开大合集通常包含大量死链以及“老书能搜到、新书早已断更在百余章”的采集站。本项目采用四级筛选：

1. **规则过滤与归一化去重**（`curate_book_sources.py`）：仅保留 `bookSourceType=0` 的文本小说源，剔除无搜索规则或标明失效/停用的源，按小写无尾斜杠 URL 去重。
2. **HTTP 连通预筛**：高并发探测站点根路径，淘汰超时、DNS 失败与 404/5xx 死源（保留 2xx/3xx 及 403/429 反爬站点交由后端规则引擎实测）。
3. **热门在榜连载书真机实测**（`verify_serial_all.py`）：
   - 切勿仅用已完结老书测试，须由用户指定 2 本**当前正在热更的连载书**（`--serial-books`）。
   - 取命中源中 **Top 5 章节数的中位数** 作为实时最新基准 `ref_chapters`，凡章节数 `< ref_chapters * 0.75` 的源判定为滞后/断更源并直接淘汰。
   - **在读书架强制保护**：预读 `/reader3/getBookshelf` 中所有在读书籍的 `origin`，无论测试是否命中都强制保留。
4. **1 GiB 容器并发红线与断点续跑**：
   - `reader` 容器内的 Rhino JS 引擎在 1 GiB 内存上限下高并发测试易触发 JVM GC 抖动，因此调 `reader3` 接口时**并发严格限制为 `workers=3`、`timeout=8s`**，每 60 源写入一次 `serial_checkpoint.json`。
   - 最终分组精简为 `🌟 精品书源`、`📚 优质备用`、`🎌 轻小说源` 三类（总量控制在 60–100 个）。

---

## 五、容器加固与自动化运维（7 天周检 + 30 天沙盒月扩）

1. **Docker Compose 4 项加固**（`docker-compose.example.yml`）：锁定镜像 digest 防止追随 `latest` 破坏 UI 补丁、显式配置 `java -Xmx512m`、只读挂载 `reader-custom.jar:ro`、开启 `json-file` 日志轮转（`10m` x `3`）。
2. **7 天周检（`weekly_verify_sources.py`）**：低并发（`workers=2`）实测当前启用普通源；若基准书 0 命中则直接熔断中止；书架在读源与轻小说源免疫；仅当连续 2 周异常才设为 `enabled: false`（写入前自动备份至 `automation/backups/`，并更新 `latest_benchmark_ref.json`）。
3. **30 天沙盒月扩（`monthly_expand_sources.py` + `run_monthly_expand.example.sh`）**：拉起用完即毁的 `reader-sandbox`（`127.0.0.1:14396`、`-Xmx384m`）测速增量新源，以 `max(沙盒命中, 周检基准)` 作为同步度下限；仅当生产有效普通源 `< monthly_min_enabled`（默认 `40`）时才自动补齐至目标规模（单次上限 `15` 个）。
