# deploy/scripts — Index

One line per script: what it does, and its status. Entry points are listed first.

Status: **production** (in use), **candidate** (built but not published/deployed),
**local** (diagnostic, study, or one-off patch — do not treat as production code).

## Entry points

| Script | Purpose | Status |
| --- | --- | --- |
| `household_ops.py` | Core ops library (door / camera / gas / Inbox helpers) used by other scripts | production |
| `monitor.py` | Cloud status monitor (`household-monitor.service` on the cloud node) | production |
| `cloud_feishu.py` | Cloud Feishu query listener (`household-feishu.service`) | production |
| `household_commands.py` | Feishu command handler (door / gas / AC queries) | production |

## Production tools

| Script | Purpose | Status |
| --- | --- | --- |
| `household-docker-ready.sh` | Reconcile expected services once after boot; no new ports | production |
| `edge.sh` | Edge heartbeat / backup script on the bypass router | production |
| `install-edge.sh` | Install the edge monitor on the router | production |
| `run_household_ops.sh` | Shell wrapper for `household_ops.py` | production |
| `deploy.py` | Remote deploy helper (SSH + file sync) | production |
| `asus_log_monitor.py` | Collect ASUS syslog, summarize router security events | production |
| `router_device_inventory.py` | Device inventory from trusted ASUS syslog, no router login | production |
| `nas_recording_health.py` | NAS recording health check | production |
| `verify_household_backup.py` | Verify a household backup (decrypt + SQLite check) | production |
| `verify_opencode_backup.py` | Verify one OpenCode CMS backup without writing decrypted data | production |
| `release_radar.py` / `release_radar.sh` | Check upstream releases; shell wrapper for the Python checker | production |
| `grok_brief.py` | Grok morning/evening brief from a read-only status snapshot | production (manual; not scheduled) |
| `activate_mijia_clip_release.py` | Activate / promote a Mi Home clip release inside door-monitor | production |

## Candidates (not published)

| Script | Purpose | Status |
| --- | --- | --- |
| `mijia_cloud_clip.py` | Candidate recorder for courtyard discontinuous Mi Home alarm playlists | candidate |
| `stage_33_pair_gate.py` | Build and exercise a door-monitor candidate in memory, without publishing | candidate |
| `stage_door_notification_policy.py` | Build / check the local notification candidate; does not publish, restart, or send | candidate |

## Local diagnostics, studies, and one-off patches

| Script | Purpose | Status |
| --- | --- | --- |
| `check-monitor.py` | Local test harness for `monitor.py` (runs it against a temp config) | local |
| `replay_33_pair.py` | Read-only 33 courtyard replay, run inside the door-monitor container | local |
| `recover_mijia_125.py` | Historical probe: recover the four-segment #125 fixture; leaves the door service untouched | local |
| `study_weather_source.py` | Local study-camera NAS sampler for the weather probe | local |
| `extend_dashboard.py` | One-off patch: add the household strip to the iPad dashboard HTML | one-off |
| `extend_inbox.py` | One-off patch: extend the Inbox `server.py` | one-off |
| `extend_morning_brief.py` | One-off patch: extend the gas-balance morning brief script | one-off |
| `extend_reminder_dedup.py` | One-off patch: add reminder dedup to `server.py` | one-off |
