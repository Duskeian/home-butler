# OpenCode 只读家庭管家 · 第一期原型

问题：家里现在有什么需要我处理？

## 本地验收
在本目录执行：
```powershell
python -X utf8 -B butler_status.py sample.json --as-of 2026-12-05T08:35:00+08:00
python -X utf8 -B -m unittest -v
```
sample.json 全部为测试数据。脚本只读取明确传入的本地 JSON 文件，输出文本，无第三方依赖、不联网、不发送飞书、不触发设备，不读取会话或图片。不把缺失、超时、时钟异常当正常。

## 数据契约与接线
schema_version=1。键 services、backup、door、inbox 分别带 observed_at（UTC Unix 秒），默认超过 15 分钟不再代表当前状态。每类输出字段固定；不透传姓名、图片、任意文本、URL 或凭据。
- services：沿用 household_ops.py 的 probe_checks（door_ha/contact_site_b/hik401，只取 ok/last_ok）。
- backup：沿用云端节点监控的备份收件时间和北京时间 04:30 截止；现有 /snapshot 不返回收件时间。生产接线先增加仅返回观察时间、收件时间及核验状态的窄接口，不把上传授权交给 OpenCode。收到备份不等于能恢复。
- door：按站点和同一事件 ID 汇总触发、录像、实际发送结果，仅保留阶段状态和时间；先复用现有只读数据与业务日志。未找到通知回执时不把进程在线、排队或未触发等同发出。
- inbox：复用 Inbox 待办的日期过滤规则，只返回逾期与今日至未来三天内且未逾期两个互斥计数。不要将标题、正文和附件传给模型。

## 下一步
优先打通独立本地导出器，先用一份真实脱敏快照影子验证，再接 OpenCode/飞书。独立查询入口不应挂 Docker socket、任意文件或 shell，不通过提示词隔离工程权限。本轮不改生产，不接模型，不新增告警。继续沿用陌生设备日报及仅明确异常才打扰的约定。

## GitHub 对照
[OpenCode MCP](https://github.com/anomalyco/opencode/blob/dev/services/site/src/docs/v1/content/mcp-servers.mdx) 可用作后续工具接入，[HA Assist](https://github.com/home-assistant/core/blob/dev/homeassistant/components/llm/__init__.py) 提供限定实体的参考。先复用本站巡检、收件与门禁逻辑，暂不安装第三方集成。

## 2026-12-05｜真实脱敏快照试跑
用 Windows 的 `run_shadow.ps1` 一次性生成并渲染 `live-redacted-latest.json`；依赖已授权的 SSH 运维电脑。只读四个现有来源，不修改服务器、不发送飞书、不调用模型。云端节点从既有 Tailscale 状态页提取收件和观察时间，未增加接口或提供上传凭据。
- 首次试跑 08:44（北京时间）：08:40 三项巡检通过；云端节点 03:25 已收到备份（未做解密恢复）；Inbox 已逾期 1 项、另有三天内到期 0 项。
- 核对两站各最近一条门禁事件：均有触发记录、非空录像文件，以及同组事件的 sent 状态和消息回执标识。只验证文件存在和回执记录，不打开录像，不复发通知；显示核对时间，不假添实际发送时间。
- Windows 运维试跑需要 SSH，但不能把该脚本或 SSH 权限交给聊天助手。上线前改成独立服务发布固定字段的快照，管家进程只读快照，不持有 Docker、SSH 或任意路径权限。

