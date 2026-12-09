# deploy/systemd — Service units

| Unit | Purpose |
| --- | --- |
| `household-monitor.service` | Smart household tailnet monitor on the cloud node; runs `deploy/scripts/monitor.py` |
| `household-feishu.service` | Smart household Feishu query listener; runs `deploy/scripts/cloud_feishu.py` |
| `zz-household-ready.init` | OpenWrt procd init script (`START=99`) that runs `/usr/libexec/household-docker-ready` once after boot to reconcile expected services |
