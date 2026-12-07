"""On-demand local GPU VLM broker (llama-server wrapper with auto idle-unload and VRAM yield)."""
import base64
import ctypes
import hmac
import http.server
import json
import os
import re
import subprocess
import threading
import time
import urllib.request
from pathlib import Path

HERE = Path(__file__).resolve().parent
ENGINE = Path(os.getenv("LLAMA_SERVER_BIN", "llama-server.exe"))
MODEL = Path(os.getenv("LOCAL_VLM_MODEL_PATH", "models/Qwen4-35B-A3B.gguf"))
PROJ = Path(os.getenv("LOCAL_VLM_MMPROJ_PATH", "models/mmproj-BF16.gguf"))

LISTEN_HOST = os.getenv("VISION_LISTEN_HOST", "0.0.0.0").strip()
ALLOWED_CLIENT_IP = os.getenv("ALLOWED_ROUTER_IP", "").strip()
PORT = int(os.getenv("VISION_PORT", "18484"))
LOCAL_LLAMA_URL = os.getenv("LOCAL_LLAMA_URL", "http://127.0.0.1:18485").strip()
LOCAL_LLAMA_PORT = os.getenv("LOCAL_LLAMA_PORT", "18485").strip()
YIELD_CHECK_URL = os.getenv("YIELD_CHECK_URL", "").strip()  # e.g. http://127.0.0.1:8080/v1/models
MODEL_ALIAS = os.getenv("LOCAL_VLM_MODEL", "Qwen4-35B-A3B").strip()
IDLE_UNLOAD_SECONDS = int(os.getenv("IDLE_UNLOAD_SECONDS", "125"))
MIN_FREE_VRAM_MB = int(os.getenv("MIN_FREE_VRAM_MB", "10000"))
MIN_FREE_RAM_GB = int(os.getenv("MIN_FREE_RAM_GB", "33"))

SMI = Path(os.environ.get("SystemRoot", r"C:\Windows")) / "System32" / "nvidia-smi.exe"


def _load_token() -> str:
    tok = os.getenv("VISION_API_KEY", "").strip()
    if not tok:
        key_file = Path(os.getenv("VISION_API_KEY_FILE", str(HERE / "key")))
        if key_file.is_file():
            tok = key_file.read_text(encoding="ascii").strip()
    if not re.fullmatch(r"[0-9a-f]{64}", tok):
        raise RuntimeError("VISION_API_KEY (or key file) must be 64 lowercase hex characters")
    return tok


TOKEN = ""
opener = urllib.request.build_opener(urllib.request.ProxyHandler({}))
mu = threading.Lock()
slot = threading.Lock()
process = None
last = 0.0

DEFAULT_PROMPT = (
    "这是一段门口监控按时间顺序（前、中、后）截取的画面。请用简洁、客观的中文写一段门禁摘要（2到3句，不超过120字）："
    "1.说明画面中实际可见几人，尽量区分成年人或儿童，描述明显衣着颜色和款式以及随身物品（如快递、外卖、背包、袋子、雨伞等）；"
    "2.结合多帧位置变化说明动作与进出方向（进门、出门、门口停留等），看不清则不猜测；"
    "3.禁止猜测具体姓名，忽略画面时间戳和水印文字。如果所有画面都完全没有真实人员（仅空门、光影或宠物），只输出 NONE。"
)


def yield_requested() -> bool:
    if not YIELD_CHECK_URL:
        return False
    try:
        with opener.open(YIELD_CHECK_URL, timeout=0.25) as resp:
            if resp.status != 200:
                return False
            obj = json.loads(resp.read(8192))
            return isinstance(obj, dict) and isinstance(obj.get("data"), list)
    except (OSError, ValueError, TypeError):
        return False


def available_ram() -> int:
    if os.name != "nt":
        try:
            with open("/proc/meminfo", encoding="utf-8") as f:
                for line in f:
                    if line.startswith("MemAvailable:"):
                        return int(line.split()[1]) * 1024
        except OSError:
            return 0
        return 0

    class Memory(ctypes.Structure):
        _fields_ = [("length", ctypes.c_uint32), ("load", ctypes.c_uint32)] + [
            (name, ctypes.c_uint64)
            for name in ("total", "avail", "page", "avail_page", "virtual", "avail_virtual", "reserved")
        ]

    mem = Memory()
    mem.length = ctypes.sizeof(mem)
    return mem.avail if ctypes.windll.kernel32.GlobalMemoryStatusEx(ctypes.byref(mem)) else 0


def free_vram_mb() -> int:
    smi_bin = str(SMI) if os.name == "nt" else "nvidia-smi"
    kwargs = {"creationflags": subprocess.CREATE_NO_WINDOW} if os.name == "nt" else {}
    text = subprocess.check_output(
        [smi_bin, "--query-gpu=memory.free", "--format=csv,noheader,nounits"],
        text=True,
        timeout=1.5,
        **kwargs,
    )
    return int(text.strip().splitlines()[0])


def broker_warm() -> bool:
    global process, last
    if yield_requested():
        return False
    with mu:
        if process is not None and process.poll() is None:
            last = time.monotonic()
            return True
        try:
            if available_ram() < MIN_FREE_RAM_GB * 1024**3:
                return False
            if free_vram_mb() < MIN_FREE_VRAM_MB:
                return False
            for p in (ENGINE, MODEL, PROJ):
                if not p.is_file():
                    return False
            args = [
                str(ENGINE), "-m", str(MODEL), "--mmproj", str(PROJ),
                "--host", "127.0.0.1", "--port", LOCAL_LLAMA_PORT,
                "--no-mmproj-offload", "-ngl", "99", "--n-cpu-moe", "26",
                "-ot", "per_layer_token_embd=CPU", "--load-mode", "mmap", "--lazy-mode", "on",
                "-fa", "on", "-ctk", "q8_0", "-ctv", "q8_0", "-t", "6", "-c", "4096",
                "--parallel", "1", "--reasoning", "off", "--no-webui", "--no-slots",
                "--alias", "door-vision",
            ]
            kwargs = {"creationflags": subprocess.CREATE_NO_WINDOW} if os.name == "nt" else {}
            process = subprocess.Popen(
                args, cwd=ENGINE.parent, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL, **kwargs
            )
            last = time.monotonic()
            return True
        except (OSError, ValueError, subprocess.SubprocessError):
            return False


def maintenance():
    global process
    while True:
        time.sleep(1.5)
        busy = yield_requested()
        with mu:
            if process is not None and process.poll() is None and (busy or time.monotonic() - last > IDLE_UNLOAD_SECONDS):
                process.terminate()
                try:
                    process.wait(3)
                except subprocess.TimeoutExpired:
                    process.kill()
                process = None


def ready() -> bool:
    with mu:
        if process is None or process.poll() is not None:
            return False
    if yield_requested():
        return False
    try:
        with opener.open(LOCAL_LLAMA_URL + "/health", timeout=0.35) as resp:
            return resp.status == 200
    except OSError:
        return False


class API(http.server.BaseHTTPRequestHandler):
    protocol_version = "HTTP/1.0"

    def setup(self):
        self.request.settimeout(3)
        super().setup()

    def log_message(self, *args):
        pass

    def answer(self, code, obj):
        data = json.dumps(obj, ensure_ascii=False).encode()
        self.send_response(code)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(data)))
        self.end_headers()
        self.wfile.write(data)

    def do_POST(self):
        if ALLOWED_CLIENT_IP and self.client_address[0] != ALLOWED_CLIENT_IP:
            self.answer(403, {})
            return
        if not hmac.compare_digest(self.headers.get("Authorization", ""), "Bearer " + TOKEN):
            self.answer(403, {})
            return
        try:
            n = int(self.headers.get("Content-Length", "0"))
            if self.path == "/warm" and n == 0:
                self.answer(202 if broker_warm() else 503, {})
                return
            if self.path != "/caption" or not 1 <= n <= 900000:
                self.answer(400, {})
                return
            if not ready() or not slot.acquire(blocking=False):
                self.answer(503, {})
                return
            try:
                body = json.loads(self.rfile.read(n))
                if isinstance(body, dict):
                    parts = body.get("images")
                    prompt_text = body.get("prompt") if isinstance(body.get("prompt"), str) and body.get("prompt").strip() else DEFAULT_PROMPT
                else:
                    parts = body
                    prompt_text = DEFAULT_PROMPT
                if not isinstance(parts, list) or not 1 <= len(parts) <= 3:
                    self.answer(400, {})
                    return
                images = []
                for s in parts:
                    raw = base64.b64decode(s, validate=True)
                    if not 250 < len(raw) < 220000 or not raw.startswith(b"\xff\xd8") or not raw.endswith(b"\xff\xd9"):
                        raise ValueError("Invalid JPEG frame")
                    images.append({"type": "image_url", "image_url": {"url": "data:image/jpeg;base64," + s}})
                image_chat = {
                    "model": "door-vision",
                    "stream": False,
                    "temperature": 0.1,
                    "max_tokens": 260,
                    "messages": [{"role": "user", "content": images + [{"type": "text", "text": prompt_text}]}],
                }
                req = urllib.request.Request(
                    LOCAL_LLAMA_URL + "/v1/chat/completions",
                    json.dumps(image_chat).encode(),
                    {"Content-Type": "application/json"},
                )
                with opener.open(req, timeout=38.0) as resp:
                    text = json.loads(resp.read(65536))["choices"][0]["message"]["content"]
                if not isinstance(text, str) or len(text) > 3000:
                    raise ValueError("Invalid VLM response")
                self.answer(200, {"answer": text, "model": MODEL_ALIAS})
            finally:
                slot.release()
        except (OSError, ValueError, KeyError, TypeError):
            try:
                self.answer(503, {})
            except OSError:
                pass


def main():
    global TOKEN
    TOKEN = _load_token()
    threading.Thread(target=maintenance, daemon=True).start()
    http.server.ThreadingHTTPServer((LISTEN_HOST, PORT), API).serve_forever()


if __name__ == "__main__":
    main()
