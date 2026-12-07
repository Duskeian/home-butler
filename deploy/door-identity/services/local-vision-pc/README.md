# Local GPU Vision Broker (`local-vision-pc`)

可选实验组件：运行在局域网 GPU 主机（Windows/Linux + `llama.cpp`）上，为门禁系统提供**按需拉起、空闲自动卸载**的本地多模态描述与辅助兜底。

## 特性
- **零常驻显存**：收到 `/warm` 后检查可用内存与显存才拉起 `llama-server`，空闲 `IDLE_UNLOAD_SECONDS`（默认 125s）自动终止进程释放显存。
- **主任务让路**：若配置了 `YIELD_CHECK_URL`（如本地其他 LLM 路由端口），检测到占用时立即主动卸载。
- **鉴权与来源限制**：强制 64 位十六进制 `Bearer` Token，并支持 `ALLOWED_ROUTER_IP` 源 IP 白名单。

## 启动示例 (PowerShell)
```powershell
$env:VISION_API_KEY = "<64-char-hex-token>"
$env:ALLOWED_ROUTER_IP = "<router-lan-ip>"
$env:LLAMA_SERVER_BIN = "<path-to-llama-server.exe>"
$env:LOCAL_VLM_MODEL_PATH = "<path-to-vlm-model.gguf>"
$env:LOCAL_VLM_MMPROJ_PATH = "<path-to-mmproj-BF16.gguf>"
python vision.py
```
