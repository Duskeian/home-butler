import argparse
import base64
import hmac
import html
import json
import math
import os
import re
import shutil
import sqlite3
import threading
import time
import urllib.parse
import urllib.request
from collections import deque
from datetime import datetime, timedelta, timezone
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path

import cv2
import numpy as np
import onnxruntime as ort

DATA_DIR = Path("/app/data")
MODELS_DIR = DATA_DIR / "models"
GALLERY_DIR = DATA_DIR / "gallery"
CONFIG_DIR = DATA_DIR / "config"
LOGS_DIR = DATA_DIR / "logs"
CROPS_DIR = DATA_DIR / "review_crops"

DOOR_DATA_DIR = Path(os.getenv("DOOR_DATA_DIR", str(DATA_DIR)))
DOOR_DB_PATH = DOOR_DATA_DIR / "events.db"
DOOR_ENV_PATH = Path(os.getenv("DOOR_ENV_PATH", "/app/.env"))
WIN_IPC_DIR = DATA_DIR / "door-local-ipc"
WIN_VISION_FLAG = WIN_IPC_DIR / "windows-vision-v1"
WIN_VISION_KEY = WIN_IPC_DIR / "windows-vision.key"
WIN_VISION_URL = os.getenv("WIN_VISION_URL", "").strip()
DEFAULT_SITE = os.getenv("DEFAULT_SITE", "Entry-North").strip()
REVIEW_UI_URL = os.getenv("REVIEW_UI_URL", "http://127.0.0.1:18491/").strip()
REVIEW_UI_TOKEN = os.getenv("REVIEW_UI_TOKEN", "").strip()
GLASSES_PROMPT = (
    "这是监控截取的一张人脸特写。请只判断此人是否佩戴眼镜（含普通框架眼镜或墨镜）："
    "若清晰看到戴着眼镜只回答 YES；若清晰看到面部且确定没戴眼镜只回答 NO；"
    "若太模糊、侧脸遮挡或看不清只回答 UNCLEAR。只输出一个英文单词。"
)
PINK_PROMPT = (
    "这是监控截取的一名人员身体画面。请只判断此人是否明显穿着粉色系衣服（如粉色羽绒服、粉色外套、粉色上衣或粉色裤子）："
    "若明显穿着粉色衣服只回答 YES；若明显不是粉色衣服只回答 NO；"
    "若太暗、黑白红外或看不清只回答 UNCLEAR。只输出一个英文单词。"
)

GALLERY_NPZ = GALLERY_DIR / "family_gallery.npz"
GALLERY_META = GALLERY_DIR / "gallery_meta.json"
THRESHOLDS_JSON = Path(os.getenv("THRESHOLDS_JSON", str(CONFIG_DIR / "thresholds_v3.json")))
STATE_JSON = DATA_DIR / "state.json"
FEED_JSON = DATA_DIR / "recent_feed.json"
EMBS_NPZ = DATA_DIR / "recent_embs.npz"
L2_META_JSON = DATA_DIR / "l2_daily_meta.json"
L2_EMBS_NPZ = DATA_DIR / "l2_daily_cache.npz"

YOLO_PATH = MODELS_DIR / "yolo26l-dml-960x544.onnx"
SCRFD_PATH = MODELS_DIR / "det_10g.onnx"
ARCFACE_PATH = MODELS_DIR / "w600k_r50.onnx"
OSNET_PATH = MODELS_DIR / "osnet_ain_x1_0_msmt17.onnx"

ARCFACE_DST = np.array([
    [38.2946, 51.6963],
    [73.5318, 51.5014],
    [56.0252, 71.7366],
    [41.5493, 92.3655],
    [70.7299, 92.2041],
], dtype=np.float32)

def _load_member_names_from_env_or_cfg():
    env_names = [x.strip() for x in os.getenv("MEMBER_NAMES", "").split(",") if x.strip()]
    if env_names:
        return env_names
    for cand in (THRESHOLDS_JSON, Path("/app/config/thresholds.json"), Path("/app/config/thresholds.example.json")):
        if cand.exists():
            try:
                c = json.loads(cand.read_text(encoding="utf-8"))
                names = []
                for scfg in (c.get("site_residents") or {}).values():
                    for n in scfg.get("residents") or []:
                        if n not in names:
                            names.append(n)
                if names:
                    return names
            except Exception:
                pass
    return ["Alice", "Bob", "Charlie"]

FAMILY_NAMES = _load_member_names_from_env_or_cfg()
STRANGER_LABEL = os.getenv("STRANGER_LABEL", "Stranger(Neg)")
SKIP_LABEL = "误检跳过"
LABELS = FAMILY_NAMES + [STRANGER_LABEL, SKIP_LABEL]
BASELINE_PROTECTED = int(os.getenv("BASELINE_PROTECTED", "0"))

LOCK = threading.Lock()
INFER_LOCK = threading.Lock()
RUNTIME = {"engines": None, "cfg": None, "l2_cache": []}
CN_TZ = timezone(timedelta(hours=8))


def l2_norm(v: np.ndarray) -> np.ndarray:
    n = np.linalg.norm(v)
    return v / max(float(n), 1e-9)


def make_sess(model_path: Path):
    opts = ort.SessionOptions()
    opts.intra_op_num_threads = 2
    opts.inter_op_num_threads = 1
    return ort.InferenceSession(str(model_path), sess_options=opts, providers=["CPUExecutionProvider"])


def nms_boxes(boxes: np.ndarray, scores: np.ndarray, thresh: float = 0.4):
    if len(boxes) == 0:
        return []
    x1, y1, x2, y2 = boxes[:, 0], boxes[:, 1], boxes[:, 2], boxes[:, 3]
    areas = (x2 - x1 + 1) * (y2 - y1 + 1)
    order = scores.argsort()[::-1]
    keep = []
    while order.size > 0:
        i = order[0]
        keep.append(int(i))
        xx1 = np.maximum(x1[i], x1[order[1:]])
        yy1 = np.maximum(y1[i], y1[order[1:]])
        xx2 = np.minimum(x2[i], x2[order[1:]])
        yy2 = np.minimum(y2[i], y2[order[1:]])
        w = np.maximum(0.0, xx2 - xx1 + 1)
        h = np.maximum(0.0, yy2 - yy1 + 1)
        inter = w * h
        ovr = inter / np.maximum(areas[i] + areas[order[1:]] - inter, 1e-6)
        inds = np.where(ovr <= thresh)[0]
        order = order[inds + 1]
    return keep


class YOLOPersonDetector:
    def __init__(self, model_path: Path):
        self.session = make_sess(model_path)
        self.in_name = self.session.get_inputs()[0].name
        self.out_name = self.session.get_outputs()[0].name
        self.in_w, self.in_h = 960, 544

    def detect_persons(self, img: np.ndarray, conf_thresh: float = 0.35, min_area: float = 1200.0):
        h, w = img.shape[:2]
        scale = min(self.in_w / w, self.in_h / h)
        nw, nh = int(round(w * scale)), int(round(h * scale))
        pad_x, pad_y = (self.in_w - nw) // 2, (self.in_h - nh) // 2
        canvas = np.full((self.in_h, self.in_w, 3), 114, dtype=np.uint8)
        canvas[pad_y:pad_y + nh, pad_x:pad_x + nw] = cv2.resize(img, (nw, nh))
        blob = canvas[:, :, ::-1].transpose(2, 0, 1).astype(np.float32) / 255.0
        out = self.session.run([self.out_name], {self.in_name: blob[None]})[0][0]
        persons = []
        for row in out:
            x1, y1, x2, y2, conf, cls = row
            if int(round(cls)) == 0 and conf >= conf_thresh:
                ox1 = max(0.0, min(float(w), (float(x1) - pad_x) / scale))
                oy1 = max(0.0, min(float(h), (float(y1) - pad_y) / scale))
                ox2 = max(0.0, min(float(w), (float(x2) - pad_x) / scale))
                oy2 = max(0.0, min(float(h), (float(y2) - pad_y) / scale))
                pw, ph = ox2 - ox1, oy2 - oy1
                if pw >= 16 and ph >= 32 and (pw * ph) >= min_area:
                    persons.append({"bbox": [ox1, oy1, ox2, oy2], "conf": float(conf)})
        return persons


class SCRFDDetector:
    def __init__(self, model_path: Path, input_size=(640, 640)):
        self.session = make_sess(model_path)
        self.input_name = self.session.get_inputs()[0].name
        self.output_names = [o.name for o in self.session.get_outputs()]
        self.input_size = input_size
        self.feat_stride_fpn = [8, 16, 32]
        self.fmc = 3
        self.num_anchors = 2
        self.center_cache = {}

    def _get_anchors(self, height, width, stride):
        key = (height, width, stride)
        if key in self.center_cache:
            return self.center_cache[key]
        ac = np.stack(np.mgrid[:height, :width][::-1], axis=-1).astype(np.float32)
        ac = (ac * stride).reshape((-1, 2))
        ac = np.stack([ac] * self.num_anchors, axis=1).reshape((-1, 2))
        self.center_cache[key] = ac
        return ac

    def detect(self, img: np.ndarray, thresh: float = 0.45, nms_thresh: float = 0.4):
        im_ratio = img.shape[0] / img.shape[1]
        in_w, in_h = self.input_size
        if im_ratio > in_h / in_w:
            new_h, new_w = in_h, int(in_h / im_ratio)
        else:
            new_w, new_h = in_w, int(in_w * im_ratio)
        det_scale = float(new_h) / img.shape[0]
        det_img = np.zeros((in_h, in_w, 3), dtype=np.uint8)
        det_img[:new_h, :new_w, :] = cv2.resize(img, (new_w, new_h))
        blob = cv2.dnn.blobFromImage(det_img, 1.0 / 128.0, (in_w, in_h), (127.5, 127.5, 127.5), swapRB=True)
        outputs = self.session.run(self.output_names, {self.input_name: blob})

        scores_list, bboxes_list, kpss_list = [], [], []
        for idx, stride in enumerate(self.feat_stride_fpn):
            scores = outputs[idx].ravel()
            bbox_preds = outputs[idx + self.fmc].reshape((-1, 4)) * stride
            kps_preds = outputs[idx + self.fmc * 2].reshape((-1, 10)) * stride
            anchors = self._get_anchors(in_h // stride, in_w // stride, stride)
            pos = np.where(scores >= thresh)[0]
            if len(pos) == 0:
                continue
            ac, bp, kp = anchors[pos], bbox_preds[pos], kps_preds[pos]
            bboxes = np.stack([ac[:, 0] - bp[:, 0], ac[:, 1] - bp[:, 1], ac[:, 0] + bp[:, 2], ac[:, 1] + bp[:, 3]], axis=-1)
            kps = np.zeros((len(pos), 5, 2), dtype=np.float32)
            for k in range(5):
                kps[:, k, 0] = ac[:, 0] + kp[:, k * 2]
                kps[:, k, 1] = ac[:, 1] + kp[:, k * 2 + 1]
            scores_list.append(scores[pos])
            bboxes_list.append(bboxes)
            kpss_list.append(kps)
        if not scores_list:
            return []
        all_scores = np.concatenate(scores_list, axis=0)
        all_bboxes = np.concatenate(bboxes_list, axis=0) / det_scale
        all_kpss = np.concatenate(kpss_list, axis=0) / det_scale
        keep = nms_boxes(all_bboxes, all_scores, nms_thresh)
        return [{"bbox": all_bboxes[i].tolist(), "score": float(all_scores[i]), "kps": all_kpss[i]} for i in keep]


class ArcFaceRecognizer:
    def __init__(self, model_path: Path):
        self.session = make_sess(model_path)
        self.in_name = self.session.get_inputs()[0].name
        self.out_name = self.session.get_outputs()[0].name

    def align_face(self, img: np.ndarray, kps: np.ndarray):
        M, _ = cv2.estimateAffinePartial2D(kps.astype(np.float32), ARCFACE_DST, method=cv2.LMEDS)
        if M is None:
            return None
        return cv2.warpAffine(img, M, (112, 112), borderValue=0.0)

    def get_embedding(self, aligned: np.ndarray) -> np.ndarray:
        blob = cv2.dnn.blobFromImage(aligned, 1.0 / 127.5, (112, 112), (127.5, 127.5, 127.5), swapRB=True)
        feat = self.session.run([self.out_name], {self.in_name: blob})[0][0]
        return l2_norm(feat.astype(np.float32))


class OSNetReID:
    def __init__(self, model_path: Path):
        self.session = make_sess(model_path)
        self.in_name = self.session.get_inputs()[0].name
        self.out_name = self.session.get_outputs()[0].name
        self.mean = np.array([0.485, 0.456, 0.406], dtype=np.float32).reshape(1, 1, 3)
        self.std = np.array([0.229, 0.224, 0.225], dtype=np.float32).reshape(1, 1, 3)

    def get_embeddings(self, bgr_crops):
        if not bgr_crops:
            return np.zeros((0, 512), dtype=np.float32)
        batch = []
        for crop in bgr_crops:
            rgb = cv2.cvtColor(cv2.resize(crop, (128, 256)), cv2.COLOR_BGR2RGB).astype(np.float32) / 255.0
            normed = (rgb - self.mean) / self.std
            batch.append(normed.transpose(2, 0, 1))
        arr = np.stack(batch, axis=0).astype(np.float32)
        feats = self.session.run([self.out_name], {self.in_name: arr})[0]
        return np.stack([l2_norm(f) for f in feats], axis=0)


def bbox_iou(b1, b2):
    x1, y1 = max(b1[0], b2[0]), max(b1[1], b2[1])
    x2, y2 = min(b1[2], b2[2]), min(b1[3], b2[3])
    inter = max(0.0, x2 - x1) * max(0.0, y2 - y1)
    a1 = max(1.0, (b1[2] - b1[0]) * (b1[3] - b1[1]))
    a2 = max(1.0, (b2[2] - b2[0]) * (b2[3] - b2[1]))
    return inter / max(a1 + a2 - inter, 1.0)


def face_inside_person(fb, pb):
    fx, fy = (fb[0] + fb[2]) / 2.0, (fb[1] + fb[3]) / 2.0
    pw, ph = pb[2] - pb[0], pb[3] - pb[1]
    return (pb[0] - 0.10 * pw <= fx <= pb[2] + 0.10 * pw) and (pb[1] - 0.10 * ph <= fy <= pb[3] + 0.05 * ph)


def link_person_tracks(frame_records, max_gap_s=1.5):
    tracks = []
    for ts, persons in sorted(frame_records, key=lambda x: x[0]):
        used_tracks = set()
        for p in sorted(persons, key=lambda x: x["conf"], reverse=True):
            best_idx, best_score = None, -1e9
            px, py = (p["bbox"][0] + p["bbox"][2]) / 2.0, (p["bbox"][1] + p["bbox"][3]) / 2.0
            pw = max(p["bbox"][2] - p["bbox"][0], 20.0)
            for idx, tr in enumerate(tracks):
                if idx in used_tracks:
                    continue
                last = tr[-1]
                dt = ts - last["ts"]
                if dt <= 0 or dt > max_gap_s:
                    continue
                iou = bbox_iou(p["bbox"], last["bbox"])
                lx, ly = (last["bbox"][0] + last["bbox"][2]) / 2.0, (last["bbox"][1] + last["bbox"][3]) / 2.0
                lw = max(last["bbox"][2] - last["bbox"][0], 20.0)
                dist = math.hypot(px - lx, py - ly) / max(pw, lw)
                if iou > 0.20 or dist < 1.3:
                    score = iou * 2.0 - dist * 0.5
                    if score > best_score:
                        best_score = score
                        best_idx = idx
            item = {"ts": ts, **p}
            if best_idx is not None:
                tracks[best_idx].append(item)
                used_tracks.add(best_idx)
            else:
                tracks.append([item])
    return [tr for tr in tracks if len(tr) >= 2]


def load_env_feishu():
    env = {}
    if DOOR_ENV_PATH.exists():
        for line in DOOR_ENV_PATH.read_text(encoding="utf-8", errors="ignore").splitlines():
            line = line.strip()
            if not line or line.startswith("#") or "=" not in line:
                continue
            k, v = line.split("=", 1)
            env[k.strip()] = v.strip().strip('"').strip("'")
    app_id = os.getenv("FEISHU_APP_ID", "") or env.get("FEISHU_APP_ID", "")
    app_secret = os.getenv("FEISHU_APP_SECRET", "") or env.get("FEISHU_APP_SECRET", "")
    raw_ids = os.getenv("FEISHU_OPEN_IDS", "") or env.get("FEISHU_ALLOWED_OPEN_ID", "")
    open_ids = [x.strip() for x in raw_ids.split(",") if x.strip()]
    return app_id, app_secret, open_ids


def send_feishu_text(app_id: str, app_secret: str, open_ids: list, text: str):
    if not app_id or not app_secret or not open_ids:
        return False, "missing_credentials"
    try:
        req_tok = urllib.request.Request(
            "https://open.feishu.cn/open-apis/auth/v3/tenant_access_token/internal",
            data=json.dumps({"app_id": app_id, "app_secret": app_secret}).encode("utf-8"),
            headers={"Content-Type": "application/json"},
            method="POST",
        )
        with urllib.request.urlopen(req_tok, timeout=8) as resp:
            tok_data = json.loads(resp.read().decode("utf-8"))
        token = tok_data.get("tenant_access_token")
        if not token:
            return False, f"token_error:{tok_data.get('msg')}"

        for oid in open_ids[:2]:
            req_msg = urllib.request.Request(
                "https://open.feishu.cn/open-apis/im/v1/messages?receive_id_type=open_id",
                data=json.dumps({
                    "receive_id": oid,
                    "msg_type": "text",
                    "content": json.dumps({"text": text}, ensure_ascii=False),
                }, ensure_ascii=False).encode("utf-8"),
                headers={"Content-Type": "application/json", "Authorization": f"Bearer {token}"},
                method="POST",
            )
            with urllib.request.urlopen(req_msg, timeout=8) as resp:
                msg_res = json.loads(resp.read().decode("utf-8"))
                if msg_res.get("code", 0) != 0:
                    return False, f"send_error:{msg_res.get('msg')}"
        return True, "ok"
    except Exception as e:
        return False, str(e)[:120]


def load_gallery():
    with LOCK:
        if not GALLERY_NPZ.exists() or not GALLERY_META.exists():
            return [], []
        embs = np.load(GALLERY_NPZ)["embeddings"]
        meta = json.loads(GALLERY_META.read_text(encoding="utf-8"))
        entries = []
        for i, m in enumerate(meta):
            if i < len(embs):
                entries.append({"name": m["name"], "emb": l2_norm(embs[i].astype(np.float32))})
        return entries, meta


def score_gallery_map(emb: np.ndarray, entries: list) -> dict:
    by_name = {}
    for e in entries:
        s = float(emb @ e["emb"])
        n = e["name"]
        if n not in by_name or s > by_name[n]:
            by_name[n] = s
    return by_name


def score_gallery(emb: np.ndarray, entries: list):
    by_name = score_gallery_map(emb, entries)
    ranked = sorted(by_name.items(), key=lambda x: x[1], reverse=True)
    top1, s1 = ranked[0] if len(ranked) >= 1 else ("未知", 0.0)
    top2, s2 = ranked[1] if len(ranked) >= 2 else ("未知", 0.0)
    return top1, s1, top2, s2, (s1 - s2)


def _read_vision_key() -> str:
    env_key = os.getenv("VISION_API_KEY", "").strip()
    if env_key:
        return env_key
    if WIN_VISION_KEY.is_file():
        return WIN_VISION_KEY.read_text(encoding="ascii").strip()
    return ""


def _bg_warm_local():
    """Best-effort pre-warm of local Windows vision service."""
    key = _read_vision_key()
    if not WIN_VISION_URL or not key:
        return
    if not os.getenv("VISION_API_KEY", "").strip() and not WIN_VISION_FLAG.is_file():
        return
    try:
        if not re.fullmatch(r"[a-f0-9]{64}", key):
            return
        req = urllib.request.Request(
            WIN_VISION_URL + "/warm",
            data=b"",
            headers={"Authorization": "Bearer " + key, "Content-Type": "application/json"},
            method="POST",
        )
        urllib.request.build_opener(urllib.request.ProxyHandler({})).open(req, timeout=2.0).close()
    except Exception:
        pass


def query_local_vlm_yesno(crop_bgr: np.ndarray, prompt: str, timeout_s: float = 6.0):
    """Query local Windows Qwen4-35B-A3B for YES/NO/UNCLEAR on a BGR crop."""
    key = _read_vision_key()
    if not WIN_VISION_URL or not key:
        return None
    if not os.getenv("VISION_API_KEY", "").strip() and not WIN_VISION_FLAG.is_file():
        return None
    if crop_bgr is None or crop_bgr.size == 0:
        return None
    try:
        if not re.fullmatch(r"[a-f0-9]{64}", key):
            return None
        ch, cw = crop_bgr.shape[:2]
        min_side, max_side = min(ch, cw), max(ch, cw)
        img = crop_bgr
        if min_side < 160 and min_side > 0:
            scale = min(160.0 / min_side, 384.0 / max_side)
            img = cv2.resize(crop_bgr, (max(1, int(round(cw * scale))), max(1, int(round(ch * scale)))), interpolation=cv2.INTER_CUBIC)
        elif max_side > 512:
            scale = 512.0 / max_side
            img = cv2.resize(crop_bgr, (max(1, int(round(cw * scale))), max(1, int(round(ch * scale)))), interpolation=cv2.INTER_AREA)
        ok, buf = cv2.imencode(".jpg", img, [int(cv2.IMWRITE_JPEG_QUALITY), 90])
        if not ok:
            return None
        raw = buf.tobytes()
        if not (250 < len(raw) < 220000):
            return None
        payload = json.dumps(
            {"images": [base64.b64encode(raw).decode("ascii")], "prompt": prompt},
            ensure_ascii=False,
        ).encode("utf-8")
        req = urllib.request.Request(
            WIN_VISION_URL + "/caption",
            data=payload,
            headers={"Authorization": "Bearer " + key, "Content-Type": "application/json"},
            method="POST",
        )
        opener = urllib.request.build_opener(urllib.request.ProxyHandler({}))
        with opener.open(req, timeout=float(timeout_s)) as resp:
            obj = json.loads(resp.read(16384))
        ans = obj.get("answer")
        if not isinstance(ans, str):
            return None
        txt = re.sub(r"<think>.*?</think>", "", ans, flags=re.S).strip().upper()
        m = re.search(r"\b(YES|NO|UNCLEAR)\b", txt)
        return m.group(1) if m else None
    except Exception:
        return None


def check_glasses_local(crop_bgr: np.ndarray, cfg: dict):
    """Query local Windows Qwen4-35B-A3B for YES/NO/UNCLEAR glasses check on a face crop."""
    gcfg = cfg.get("glasses_prior") or {}
    return query_local_vlm_yesno(crop_bgr, GLASSES_PROMPT, timeout_s=float(gcfg.get("timeout_s", 6.0)))


def check_pink_clothing_local(crop_bgr: np.ndarray, cfg: dict):
    """Query local Windows Qwen4-35B-A3B for YES/NO/UNCLEAR pink clothing check on a body crop."""
    fcfg = cfg.get("family_child_prior") or {}
    timeout_s = 6.0
    for sc in fcfg.values():
        if isinstance(sc, dict) and sc.get("timeout_s") is not None:
            timeout_s = float(sc["timeout_s"])
            break
    return query_local_vlm_yesno(crop_bgr, PINK_PROMPT, timeout_s=timeout_s)


def apply_family_child_prior(track_results: list, site: str, cfg: dict, body_crops_by_tid: dict, pink_fn=None):
    """Identify accompanied child by height or pink clothing when a site adult resident is confirmed."""
    fcfg = (cfg.get("family_child_prior") or {}).get(site)
    if not fcfg or not fcfg.get("enabled"):
        return track_results

    adults = set(fcfg.get("accompanied_adults") or [])
    if not any(t.get("decision") == "confirmed" and t.get("final_name") in adults for t in track_results):
        return track_results

    child_name = str(fcfg.get("child_name") or "")
    if not child_name:
        return track_results
    if any(
        t.get("decision") in ("confirmed", "l2_relay") and child_name in str(t.get("final_name") or "")
        for t in track_results
    ):
        return track_results

    child_max_rel_h = float(fcfg.get("child_max_rel_h", 0.82))
    pink_enabled = bool(fcfg.get("pink_enabled", True))

    for t in track_results:
        if t.get("decision") != "unknown":
            continue
        rel_h = t.get("rel_h")
        if rel_h is not None and float(rel_h) <= child_max_rel_h:
            t["decision"] = "l2_relay"
            t["final_name"] = f"疑似{child_name}(同行儿童)"
            t["child_prior"] = "accompanied_child_height"
            break
        tid = t.get("tid")
        if pink_enabled and tid in body_crops_by_tid and body_crops_by_tid[tid] is not None:
            pink_ans = pink_fn(tid) if pink_fn else check_pink_clothing_local(body_crops_by_tid[tid], cfg)
            t["pink_clothing"] = pink_ans
            if pink_ans == "YES":
                t["decision"] = "l2_relay"
                t["final_name"] = f"疑似{child_name}(粉衣)"
                t["child_prior"] = "accompanied_pink_clothing"
                break
    return track_results


def apply_glasses_prior(decision, final_name, top1, s1, margin, max_px, rel_h, height_veto, cfg, glasses_fn):
    """Apply local glasses prior: gray-zone boost for wearers + low-conf cross-family/no-glasses veto."""
    gcfg = cfg.get("glasses_prior") or {}
    if not gcfg.get("enabled") or top1 is None or decision == "stranger":
        return decision, final_name, height_veto, None, None

    wearers = set(gcfg.get("wearers") or [])
    veto_cap = float(gcfg.get("veto_s1_cap", 0.55))

    need_boost = (
        decision == "unknown"
        and top1 in wearers
        and height_veto is None
        and max_px >= float(gcfg.get("boost_min_face_px", 24.0))
        and s1 >= float(gcfg.get("boost_s1_min", 0.26))
        and margin >= float(gcfg.get("boost_margin_min", 0.08))
    )
    need_veto_other = (
        decision == "confirmed"
        and final_name in FAMILY_NAMES
        and final_name not in wearers
        and s1 < veto_cap
    )
    need_veto_wearer = (
        decision == "confirmed"
        and final_name in wearers
        and bool(gcfg.get("veto_no_glasses", True))
        and s1 < veto_cap
    )
    if not (need_boost or need_veto_other or need_veto_wearer):
        return decision, final_name, height_veto, None, None

    glasses_ans = glasses_fn()
    glasses_note = None
    if need_boost and glasses_ans == "YES":
        hcfg = cfg.get("height_prior") or {}
        if hcfg.get("enabled") and rel_h is not None and s1 < hcfg.get("veto_s1_cap", 0.58):
            if top1 in (hcfg.get("child_names") or []) and rel_h > hcfg.get("child_max_rel_h", 0.82):
                height_veto = "too_tall_for_child"
            elif top1 in (hcfg.get("adult_names") or []) and rel_h < hcfg.get("adult_min_rel_h", 0.76):
                height_veto = "too_short_for_adult"
        if height_veto is None:
            decision = "confirmed"
            final_name = top1
            glasses_note = "boosted"
    elif need_veto_other and glasses_ans == "YES":
        decision = "unknown"
        final_name = "未确认"
        glasses_note = "veto_wearing_glasses_not_family"
    elif need_veto_wearer and glasses_ans == "NO":
        decision = "unknown"
        final_name = "未确认"
        glasses_note = "veto_no_glasses_for_wearer"

    return decision, final_name, height_veto, glasses_ans, glasses_note


def get_active_residents(site_cfg: dict, event_ts: float):
    """Return active resident set and mode label for a site at event_ts (Beijing time)."""
    residents = set(site_cfg.get("residents") or [])
    mode = "resident_only"
    ts_val = float(event_ts) if event_ts is not None else time.time()
    dt = datetime.fromtimestamp(ts_val, CN_TZ)
    wd = dt.weekday()
    hm = dt.hour + dt.minute / 60.0
    for win in (site_cfg.get("time_windows") or []):
        if wd in (win.get("weekdays") or []) and float(win.get("start_hour", 0)) <= hm <= float(win.get("end_hour", 24)):
            residents.update(win.get("extra_residents") or [])
            mode = str(win.get("label") or "window")
    return residents, mode


def pick_l1_candidate(emb: np.ndarray, entries: list, site: str, cfg: dict, max_px: float, event_ts=None):
    """Apply site-resident tiered margin while keeping stranger safety and rare-visitor override."""
    by_name = score_gallery_map(emb, entries)
    site_cfg = (cfg.get("site_residents") or {}).get(site)
    if not site_cfg:
        ranked = sorted(by_name.items(), key=lambda x: x[1], reverse=True)
        top1, s1 = ranked[0] if len(ranked) >= 1 else ("未知", 0.0)
        top2, s2 = ranked[1] if len(ranked) >= 2 else ("未知", 0.0)
        return top1, s1, top2, s2, (s1 - s2)

    residents, _ = get_active_residents(site_cfg, event_ts if event_ts is not None else time.time())
    stranger_lbl = cfg["l1_face"]["stranger_label"]

    res_ranked = sorted([(n, s) for n, s in by_name.items() if n in residents], key=lambda x: x[1], reverse=True)
    res_name, res_s1 = res_ranked[0] if res_ranked else ("未知", 0.0)

    comp_pool = [(n, s) for n, s in by_name.items() if (n in residents or n == stranger_lbl) and n != res_name]
    comp_ranked = sorted(comp_pool, key=lambda x: x[1], reverse=True)
    res_top2_name, res_s2 = comp_ranked[0] if comp_ranked else ("未知", 0.0)
    stranger_s = by_name.get(stranger_lbl, 0.0)

    vis_ranked = sorted([(n, s) for n, s in by_name.items() if n not in residents and n != stranger_lbl], key=lambda x: x[1], reverse=True)
    vis_name, vis_s1 = vis_ranked[0] if vis_ranked else (None, 0.0)

    if stranger_s > res_s1 and stranger_s >= vis_s1:
        other_s = max(res_s1, vis_s1)
        return stranger_lbl, stranger_s, res_name, other_s, (stranger_s - other_s)

    if vis_name is not None:
        base_s = max(res_s1, stranger_s)
        if (
            max_px >= float(site_cfg.get("visitor_min_face_px", 28.0))
            and vis_s1 >= float(site_cfg.get("visitor_s1_min", 0.52))
            and (vis_s1 - base_s) >= float(site_cfg.get("visitor_over_resident_margin", 0.12))
        ):
            return vis_name, vis_s1, res_name, base_s, (vis_s1 - base_s)

    compete_min = float(site_cfg.get("visitor_compete_s1_min", 0.42))
    eff_top2, eff_s2 = res_top2_name, res_s2
    if vis_name is not None and (vis_s1 >= res_s1 or vis_s1 >= compete_min) and vis_s1 > eff_s2:
        eff_top2, eff_s2 = vis_name, vis_s1

    return res_name, res_s1, eff_top2, eff_s2, (res_s1 - eff_s2)


def load_l2_cache():
    today_str = datetime.now(CN_TZ).strftime("%Y-%m-%d")
    with LOCK:
        if not L2_META_JSON.exists() or not L2_EMBS_NPZ.exists():
            return []
        try:
            meta = json.loads(L2_META_JSON.read_text(encoding="utf-8"))
            embs = np.load(L2_EMBS_NPZ)["embeddings"]
        except Exception:
            return []
        cache = []
        for i, m in enumerate(meta):
            if i < len(embs) and m.get("day") == today_str:
                item = dict(m)
                item["body_vec"] = l2_norm(embs[i].astype(np.float32))
                cache.append(item)
        return cache


def save_l2_cache(l2_cache: list, max_per_person: int = 6):
    today_str = datetime.now(CN_TZ).strftime("%Y-%m-%d")
    with LOCK:
        today_items = [x for x in l2_cache if x.get("day") == today_str and x.get("body_vec") is not None]
        grouped = {}
        for x in today_items:
            key = (x.get("site", ""), x.get("name", ""))
            grouped.setdefault(key, []).append(x)
        kept = []
        for items in grouped.values():
            items.sort(key=lambda z: float(z.get("ts") or 0.0))
            kept.extend(items[-max_per_person:])
        kept.sort(key=lambda z: float(z.get("ts") or 0.0))
        l2_cache[:] = kept

        meta = []
        vecs = []
        for x in kept:
            meta.append({
                "day": x["day"],
                "ts": float(x.get("ts") or 0.0),
                "eid": int(x.get("eid") or 0),
                "site": x.get("site", ""),
                "name": x.get("name", ""),
                "rel_h": x.get("rel_h"),
                "source": x.get("source", "l1"),
            })
            vecs.append(l2_norm(x["body_vec"].astype(np.float32)))
        arr = np.stack(vecs, axis=0) if vecs else np.zeros((0, 512), dtype=np.float32)
        np.savez(L2_EMBS_NPZ, embeddings=arr)
        L2_META_JSON.write_text(json.dumps(meta, ensure_ascii=False, indent=2), encoding="utf-8")


def maybe_auto_enrich(fvec: np.ndarray, name: str, s1: float, margin: float, max_px: float, eid: int, tid: int, camera: str, cfg: dict) -> bool:
    acfg = cfg.get("auto_enrich") or {}
    if not acfg.get("enabled") or name not in FAMILY_NAMES:
        return False
    if not (float(acfg.get("min_s1", 0.55)) <= s1 <= float(acfg.get("max_s1", 0.80))):
        return False
    if margin < float(acfg.get("min_margin", 0.25)) or max_px < float(acfg.get("min_face_px", 36.0)):
        return False
    max_auto = int(acfg.get("max_auto_per_person", 15))
    with LOCK:
        meta = json.loads(GALLERY_META.read_text(encoding="utf-8"))
        auto_cnt = sum(1 for m in meta if m.get("name") == name and m.get("auto"))
        if auto_cnt >= max_auto:
            return False
        if any(m.get("auto") and m.get("eid") == int(eid) and m.get("name") == name for m in meta):
            return False
        old = np.load(GALLERY_NPZ)["embeddings"]
        new_embs = np.concatenate([old, fvec[None, :].astype(np.float32)], axis=0)
        meta.append({
            "idx": len(meta),
            "name": name,
            "source": f"auto_evt_{eid}_tr_{tid}",
            "eid": int(eid),
            "camera": camera,
            "auto": True,
        })
        np.savez(GALLERY_NPZ, embeddings=new_embs)
        GALLERY_META.write_text(json.dumps(meta, ensure_ascii=False, indent=2), encoding="utf-8")
    print(f"[auto-enrich] +1 [{name}] <- #{eid} tr{tid} (s1={s1:.3f}, m={margin:.3f}, px={max_px:.1f})", flush=True)
    return True


def compute_track_rel_h(tr: list, frame_h: int, site: str, cfg: dict):
    """Compute ground-plane y2-normalized relative height for a person track."""
    hcfg = cfg.get("height_prior") or {}
    if not hcfg.get("enabled") or frame_h <= 0:
        return None
    cam = (hcfg.get("camera_ref") or {}).get(site)
    if not cam:
        return None
    slope = float(cam["slope"])
    intercept = float(cam["intercept"])
    min_y2 = float(cam["min_y2"])
    max_y2 = float(cam["max_y2"])
    vals = []
    for obs in tr:
        x1, y1, x2, y2 = obs["bbox"]
        y2_n = y2 / frame_h
        if y1 > 0.02 * frame_h and y2 < 0.97 * frame_h and min_y2 <= y2_n <= max_y2:
            denom = slope * y2_n + intercept
            if denom > 0.08:
                vals.append(((y2 - y1) / frame_h) / denom)
    min_obs = 1 if len(tr) <= 3 else 2
    if len(vals) < min_obs:
        return None
    return round(float(np.median(vals)), 2)


def process_clip(vpath: Path, engines: dict, entries: list, cfg: dict, l2_cache: list, ev_meta: dict):
    t0 = time.time()
    yolo, scrfd, arcface, osnet = engines["yolo"], engines["scrfd"], engines["arcface"], engines["osnet"]
    cap = cv2.VideoCapture(str(vpath))
    if not cap.isOpened():
        return {"eid": ev_meta["id"], "error": "open_failed", "tracks": [], "elapsed_s": 0.0}

    fps = cap.get(cv2.CAP_PROP_FPS) or 20.0
    n_frames = int(cap.get(cv2.CAP_PROP_FRAME_COUNT))
    w = int(cap.get(cv2.CAP_PROP_FRAME_WIDTH))
    h = int(cap.get(cv2.CAP_PROP_FRAME_HEIGHT))
    ycfg = cfg["yolo_gating"]
    l1cfg = cfg["l1_face"]
    l2cfg = cfg["l2_osnet"]
    if (cfg.get("glasses_prior") or {}).get("enabled") or any(
        isinstance(sc, dict) and sc.get("enabled") for sc in (cfg.get("family_child_prior") or {}).values()
    ):
        threading.Thread(target=_bg_warm_local, daemon=True).start()
    max_samples = int(ycfg.get("max_samples", 24))
    step = max(1, round(fps / 2.0))

    start_idx = 0
    if n_frames > int(round(12.5 * fps)):
        base_g = None
        first_motion_idx = None
        for idx in range(n_frames):
            ok, frame = cap.read()
            if not ok:
                break
            if idx % step != 0:
                continue
            g = cv2.GaussianBlur(cv2.cvtColor(cv2.resize(frame, (160, 90)), cv2.COLOR_BGR2GRAY), (5, 5), 0)
            if base_g is None:
                base_g = g
                continue
            if float((cv2.absdiff(g, base_g) > 18).mean()) >= 0.012:
                first_motion_idx = idx
                break
        cap.release()
        if first_motion_idx is not None:
            start_idx = max(0, first_motion_idx - int(round(3.0 * fps)))
        cap = cv2.VideoCapture(str(vpath))
        if not cap.isOpened():
            return {"eid": ev_meta["id"], "error": "open_failed", "tracks": [], "elapsed_s": 0.0}

    frame_records = []
    sampled = 0
    lowlight = 0

    for idx in range(n_frames):
        ok, frame = cap.read()
        if not ok:
            break
        if idx < start_idx or (idx - start_idx) % step != 0:
            continue
        sampled += 1
        if sampled > max_samples:
            break
        ts = idx / fps
        small = cv2.resize(frame, (160, 90))
        hsv = cv2.cvtColor(small, cv2.COLOR_BGR2HSV)
        is_low = (float(hsv[:, :, 2].mean()) < ycfg["lowlight_luma_thresh"]) or (
            float(hsv[:, :, 1].mean()) < ycfg["lowlight_sat_thresh"]
        )
        if is_low:
            lowlight += 1
        conf_th = ycfg["lowlight_conf"] if is_low else ycfg["day_conf"]
        min_area = ycfg["lowlight_min_area"] if is_low else ycfg["day_min_area"]

        persons = yolo.detect_persons(frame, conf_thresh=conf_th, min_area=min_area)
        faces = scrfd.detect(frame, thresh=l1cfg["scrfd_det_thresh"]) if persons else []

        for p in persons:
            pb = p["bbox"]
            pw, ph = pb[2] - pb[0], pb[3] - pb[1]
            x1, y1, x2, y2 = max(0, int(pb[0])), max(0, int(pb[1])), min(w, int(pb[2])), min(h, int(pb[3]))
            p["crop"] = frame[y1:y2, x1:x2].copy()
            p["area"] = pw * ph
            p["faces"] = []

        for f in faces:
            matched_p = None
            best_area = 1e12
            for p in persons:
                if face_inside_person(f["bbox"], p["bbox"]) and p["area"] < best_area:
                    best_area = p["area"]
                    matched_p = p
            if matched_p is not None:
                aligned = arcface.align_face(frame, f["kps"])
                if aligned is not None:
                    fb = f["bbox"]
                    f_side = min(fb[2] - fb[0], fb[3] - fb[1])
                    emb = arcface.get_embedding(aligned)
                    pad = int(max(fb[2] - fb[0], fb[3] - fb[1]) * 0.25)
                    fx1, fy1 = max(0, int(fb[0]) - pad), max(0, int(fb[1]) - pad)
                    fx2, fy2 = min(w, int(fb[2]) + pad), min(h, int(fb[3]) + pad)
                    f_crop = frame[fy1:fy2, fx1:fx2].copy()
                    qual = f["score"] * min(f_side, 120.0) / 80.0
                    matched_p["faces"].append({"score": f["score"], "px": f_side, "quality": qual, "emb": emb, "crop": f_crop})
        frame_records.append((ts, persons))
    cap.release()

    max_concurrent = max((len(ps) for _, ps in frame_records), default=0)
    tracks = link_person_tracks(frame_records, max_gap_s=1.5)
    now_ts = float(ev_meta.get("opened_at") or time.time())
    eid = ev_meta["id"]
    site = ev_meta.get("site", "")

    CROPS_DIR.mkdir(parents=True, exist_ok=True)
    track_results = []
    body_crops_by_tid = {}
    new_embs = {}

    today_str = datetime.now(CN_TZ).strftime("%Y-%m-%d")
    l2_dirty = False
    site_cfg = (cfg.get("site_residents") or {}).get(site)
    _, resident_mode = get_active_residents(site_cfg, now_ts) if site_cfg else (set(), "global")

    for tid, tr in enumerate(tracks):
        all_faces = []
        for obs in tr:
            all_faces.extend(obs["faces"])
        body_obs = sorted(tr, key=lambda x: x["area"], reverse=True)[:3]
        body_crops = [o["crop"] for o in body_obs if o["crop"].size > 0]
        body_vec = None
        if body_crops:
            body_vec = l2_norm(osnet.get_embeddings(body_crops).mean(axis=0))
            new_embs[f"{eid}_{tid}_body"] = body_vec.astype(np.float32)

        body_fname = f"evt_{eid}_tr_{tid}_body.jpg"
        if body_crops:
            cv2.imwrite(str(CROPS_DIR / body_fname), body_crops[0])
            body_crops_by_tid[tid] = body_crops[0]

        decision = "unknown"
        final_name = "未确认"
        top1, s1, margin, max_px = None, 0.0, 0.0, 0.0
        face_fname = None
        l2_from = None
        rel_h = compute_track_rel_h(tr, h, site, cfg)
        height_veto = None
        auto_enriched = False
        glasses_ans, glasses_note = None, None

        if all_faces:
            top_faces = sorted(all_faces, key=lambda x: x["quality"], reverse=True)[:3]
            face_fname = f"evt_{eid}_tr_{tid}_face.jpg"
            cv2.imwrite(str(CROPS_DIR / face_fname), top_faces[0]["crop"])
            anchor_emb = top_faces[0]["emb"]
            same_faces = [f for f in top_faces if float(f["emb"] @ anchor_emb) >= 0.45] or top_faces[:1]
            fw = np.array([f["quality"] for f in same_faces], dtype=np.float32)
            fe = np.stack([f["emb"] for f in same_faces], axis=0)
            fvec = l2_norm((fe * fw[:, None]).sum(axis=0))
            new_embs[f"{eid}_{tid}_face"] = fvec.astype(np.float32)
            max_px = max(f["px"] for f in same_faces)
            top1, s1, top2, s2, margin = pick_l1_candidate(fvec, entries, site, cfg, max_px, event_ts=now_ts)

            std_ok = (max_px >= l1cfg["min_face_px"] and s1 >= l1cfg["s1_min"] and margin >= l1cfg["margin_min"])
            small_ok = (
                l1cfg.get("small_face_min_px", 16.0) <= max_px < l1cfg["min_face_px"]
                and s1 >= l1cfg.get("small_face_s1_min", 0.44)
                and margin >= l1cfg.get("small_face_margin_min", 0.10)
            )
            suspect_ok = (
                max_px >= float(l1cfg.get("suspect_min_face_px", 18.0))
                and s1 >= float(l1cfg.get("suspect_s1_min", 0.34))
                and margin >= float(l1cfg.get("suspect_margin_min", 0.04))
            )
            if top1 == l1cfg["stranger_label"]:
                decision = "stranger"
                final_name = "陌生人"
            elif std_ok or small_ok or suspect_ok:
                hcfg = cfg.get("height_prior") or {}
                if hcfg.get("enabled") and rel_h is not None and s1 < hcfg.get("veto_s1_cap", 0.55):
                    if top1 in (hcfg.get("child_names") or []) and rel_h > hcfg.get("child_max_rel_h", 0.82):
                        height_veto = "too_tall_for_child"
                    elif top1 in (hcfg.get("adult_names") or []) and rel_h < hcfg.get("adult_min_rel_h", 0.76):
                        height_veto = "too_short_for_adult"
                if height_veto is None:
                    if std_ok or small_ok:
                        decision = "confirmed"
                        final_name = top1
                    else:
                        decision = "l2_relay"
                        final_name = f"疑似{top1}"

            decision, final_name, height_veto, glasses_ans, glasses_note = apply_glasses_prior(
                decision,
                final_name,
                top1,
                s1,
                margin,
                max_px,
                rel_h,
                height_veto,
                cfg,
                lambda: check_glasses_local(top_faces[0]["crop"], cfg),
            )
            if decision == "confirmed":
                if body_vec is not None:
                    l2_cache.append({
                        "day": today_str,
                        "ts": now_ts,
                        "eid": eid,
                        "site": site,
                        "name": final_name,
                        "rel_h": rel_h,
                        "source": "l1",
                        "body_vec": body_vec,
                    })
                    l2_dirty = True
                if glasses_note != "boosted":
                    auto_enriched = maybe_auto_enrich(
                        fvec, final_name, s1, margin, max_px, eid, tid, ev_meta.get("door_name", ""), cfg
                    )

        if decision == "unknown" and l2cfg["enabled"] and body_vec is not None:
            hcfg = cfg.get("height_prior") or {}
            child_set = set(hcfg.get("child_names") or [])
            adult_set = set(hcfg.get("adult_names") or [])
            same_day = bool(l2cfg.get("same_day_enabled", False))
            best_by_name = {}
            for prev in l2_cache:
                if prev.get("site") != site:
                    continue
                if same_day:
                    if prev.get("day") != today_str:
                        continue
                else:
                    if not (0 <= (now_ts - float(prev.get("ts") or 0.0)) <= l2cfg["max_time_gap_s"]):
                        continue
                prev_h = prev.get("rel_h")
                if rel_h is not None and prev_h is not None and abs(rel_h - float(prev_h)) > 0.22:
                    continue
                if rel_h is not None and hcfg.get("enabled"):
                    pname = prev.get("name", "")
                    if (pname in child_set and rel_h > hcfg.get("child_max_rel_h", 0.82)) or (
                        pname in adult_set and rel_h < hcfg.get("adult_min_rel_h", 0.76)
                    ):
                        continue
                sim = float(body_vec @ prev["body_vec"])
                pname = prev.get("name", "")
                if pname and (pname not in best_by_name or sim > best_by_name[pname][0]):
                    best_by_name[pname] = (sim, prev)
            ranked_l2 = sorted(best_by_name.values(), key=lambda x: x[0], reverse=True)
            best_l2, best_src = ranked_l2[0] if ranked_l2 else (0.0, None)
            second_l2 = ranked_l2[1][0] if len(ranked_l2) >= 2 else 0.0
            l2_margin_min = float(l2cfg.get("osnet_margin_min", 0.05))
            if best_src is not None and best_l2 >= l2cfg["osnet_cos_min"] and (len(ranked_l2) < 2 or (best_l2 - second_l2) >= l2_margin_min):
                decision = "l2_relay"
                final_name = f"疑似{best_src['name']}(跨镜)"
                l2_from = {"eid": best_src["eid"], "cos": round(best_l2, 4), "margin": round(best_l2 - second_l2, 4)}

        track_results.append({
            "tid": tid,
            "decision": decision,
            "final_name": final_name,
            "top1": top1,
            "s1": round(float(s1), 4),
            "margin": round(float(margin), 4),
            "max_face_px": round(float(max_px), 1),
            "rel_h": rel_h,
            "height_veto": height_veto,
            "glasses": glasses_ans,
            "glasses_note": glasses_note,
            "auto_enriched": auto_enriched,
            "body_img": body_fname if body_crops else None,
            "face_img": face_fname,
            "l2_from": l2_from,
        })

    apply_family_child_prior(track_results, site, cfg, body_crops_by_tid)

    if l2_dirty:
        save_l2_cache(l2_cache, max_per_person=int(l2cfg.get("max_entries_per_person", 6)))
    else:
        l2_cache[:] = [
            x for x in l2_cache
            if (x.get("day") == today_str if l2cfg.get("same_day_enabled") else (now_ts - float(x.get("ts") or 0.0)) <= l2cfg["max_time_gap_s"])
        ]
    if new_embs:
        with LOCK:
            old_embs = dict(np.load(EMBS_NPZ)) if EMBS_NPZ.exists() else {}
            old_embs.update(new_embs)
            if len(old_embs) > 300:
                keys = list(old_embs.keys())[-300:]
                old_embs = {k: old_embs[k] for k in keys}
            np.savez(EMBS_NPZ, **old_embs)

    return {
        "eid": eid,
        "site": site,
        "resident_mode": resident_mode,
        "camera": ev_meta.get("door_name", ""),
        "created_at": ev_meta.get("created_at", ""),
        "luma_mode": "lowlight" if lowlight > (sampled / 2.0) else "day",
        "elapsed_s": round(time.time() - t0, 2),
        "max_concurrent_persons": max_concurrent,
        "tracks": track_results,
    }


def load_state():
    if STATE_JSON.exists():
        return json.loads(STATE_JSON.read_text(encoding="utf-8"))
    return {"last_eid": None, "push_enabled": False}


def save_state(st):
    STATE_JSON.write_text(json.dumps(st, ensure_ascii=False, indent=2), encoding="utf-8")


def append_feed(rec: dict):
    with LOCK:
        feed = json.loads(FEED_JSON.read_text(encoding="utf-8")) if FEED_JSON.exists() else []
        feed = [x for x in feed if x.get("eid") != rec.get("eid")]
        feed.insert(0, rec)
        feed = feed[:60]
        FEED_JSON.write_text(json.dumps(feed, ensure_ascii=False, indent=2), encoding="utf-8")


def summarize_identity(rec: dict, cached: bool = False):
    if rec.get("error"):
        return {
            "ok": False,
            "error": str(rec.get("error")),
            "eid": rec.get("eid", 0),
            "cached": cached,
        }
    tracks = rec.get("tracks") or []
    confirmed, l2_names = [], []
    unknown_tracks = []
    for t in tracks:
        dec = t.get("decision")
        name = t.get("final_name", "")
        if dec == "confirmed" and name and name != STRANGER_LABEL:
            if name not in confirmed:
                confirmed.append(name)
        elif dec == "l2_relay" and name and name != STRANGER_LABEL:
            if name not in l2_names and name not in confirmed:
                l2_names.append(name)
        else:
            unknown_tracks.append(t)

    identified_base_names = set(confirmed)
    for ln in l2_names:
        base = re.sub(r"\([^)]*\)$", "", ln.removeprefix("疑似")).strip()
        if base:
            identified_base_names.add(base)

    max_concurrent = int(rec.get("max_concurrent_persons") or 0)
    identified_count = len(confirmed) + len(l2_names)
    unknown_count = 0
    for t in unknown_tracks:
        if t.get("decision") == "stranger":
            unknown_count += 1
        elif max_concurrent > 0 and identified_count >= max_concurrent:
            top1 = t.get("top1")
            if top1 is not None and top1 not in identified_base_names:
                unknown_count += 1
        else:
            unknown_count += 1

    return {
        "ok": True,
        "eid": rec.get("eid", 0),
        "cached": cached,
        "elapsed_s": rec.get("elapsed_s", 0.0),
        "confirmed_names": confirmed,
        "l2_names": l2_names,
        "unknown_count": unknown_count,
        "max_concurrent_persons": max_concurrent,
        "total_tracks": len(tracks),
    }


def allocate_api_eid() -> int:
    with LOCK:
        st = load_state()
        cur = int(st.get("next_api_eid") or 0)
        if cur <= 0:
            max_feed = 0
            if FEED_JSON.exists():
                try:
                    feed = json.loads(FEED_JSON.read_text(encoding="utf-8"))
                    max_feed = max((int(r.get("eid") or 0) for r in feed), default=0)
                except Exception:
                    max_feed = 0
            cur = max(max_feed + 1, 100000)
        st["next_api_eid"] = cur + 1
        save_state(st)
        return cur


def identify_clip(clip_path: str, site: str = "", eid: int = 0, force: bool = False, opened_at=None):
    if not eid and clip_path:
        m = re.search(r"evt_(\d+)", clip_path)
        if m:
            eid = int(m.group(1))
    if not force and eid > 0:
        with LOCK:
            if FEED_JSON.exists():
                feed = json.loads(FEED_JSON.read_text(encoding="utf-8"))
                for rec in feed:
                    if rec.get("eid") == eid:
                        return summarize_identity(rec, cached=True)

    rel = clip_path.lstrip("/")
    if not rel:
        return {"ok": False, "error": "empty_clip_path"}
    root_resolved = DOOR_DATA_DIR.resolve()
    vpath = (DOOR_DATA_DIR / rel).resolve()
    if not vpath.is_relative_to(root_resolved) or not vpath.is_file():
        return {"ok": False, "error": "clip_not_found"}
    if eid <= 0:
        eid = allocate_api_eid()

    if not RUNTIME["engines"] or not RUNTIME["cfg"]:
        return {"ok": False, "error": "engines_not_ready"}

    with INFER_LOCK:
        if not force and eid > 0 and FEED_JSON.exists():
            with LOCK:
                feed = json.loads(FEED_JSON.read_text(encoding="utf-8"))
                for rec in feed:
                    if rec.get("eid") == eid:
                        return summarize_identity(rec, cached=True)
        entries, _ = load_gallery()
        ev = {
            "id": eid,
            "site": site or "门禁",
            "door_name": site or "门禁",
            "opened_at": float(opened_at) if opened_at is not None else time.time(),
            "created_at": datetime.now().strftime("%Y-%m-%d %H:%M:%S"),
        }
        rec = process_clip(vpath, RUNTIME["engines"], entries, RUNTIME["cfg"], RUNTIME["l2_cache"], ev)
        rec["clip_path"] = rel

    append_feed(rec)
    LOGS_DIR.mkdir(parents=True, exist_ok=True)
    day_str = datetime.now().strftime("%Y%m%d")
    with (LOGS_DIR / f"identity_{day_str}.jsonl").open("a", encoding="utf-8") as lf:
        lf.write(json.dumps(rec, ensure_ascii=False) + "\n")
    print(f"[api/identify #{eid}] {rec['elapsed_s']}s -> {[t['final_name'] for t in rec['tracks']]}", flush=True)
    return summarize_identity(rec, cached=False)


def read_db_events_after(last_eid: int):
    if not DOOR_DB_PATH.exists():
        return []
    tmp_db = Path("/tmp/events_ro.db")
    shutil.copy2(DOOR_DB_PATH, tmp_db)
    conn = sqlite3.connect(str(tmp_db))
    conn.row_factory = sqlite3.Row
    rows = conn.execute(
        "SELECT id, site, door_name, opened_at, created_at, clip_path FROM events WHERE id > ? AND status='done' AND clip_path IS NOT NULL ORDER BY id ASC",
        (last_eid,),
    ).fetchall()
    conn.close()
    return [dict(r) for r in rows]


def read_db_max_eid():
    if not DOOR_DB_PATH.exists():
        return 0
    tmp_db = Path("/tmp/events_ro.db")
    shutil.copy2(DOOR_DB_PATH, tmp_db)
    conn = sqlite3.connect(str(tmp_db))
    row = conn.execute("SELECT MAX(id) FROM events").fetchone()
    conn.close()
    return int(row[0] or 0)


def lookup_db_event(eid: int):
    if not DOOR_DB_PATH.exists():
        return None
    tmp_db = Path("/tmp/events_ro.db")
    shutil.copy2(DOOR_DB_PATH, tmp_db)
    conn = sqlite3.connect(str(tmp_db))
    conn.row_factory = sqlite3.Row
    row = conn.execute(
        "SELECT id, site, door_name, opened_at, created_at, clip_path FROM events WHERE id = ?",
        (eid,),
    ).fetchone()
    conn.close()
    return dict(row) if row else None


def tag_sample(eid: str, tid: str, label: str, camera: str = "", site: str = ""):
    key = f"{eid}_{tid}"
    if label == SKIP_LABEL:
        return {"ok": True, "msg": f"已跳过 #{eid} tr{tid}"}
    face_key = f"{key}_face"
    body_key = f"{key}_body"
    updated_parts = []
    total_meta = 0
    with LOCK:
        if not EMBS_NPZ.exists():
            return {"ok": False, "msg": "向量缓存为空"}
        embs_cache = np.load(EMBS_NPZ)
        has_face = face_key in embs_cache
        has_body = body_key in embs_cache
        if not has_face and not (has_body and label in FAMILY_NAMES):
            return {"ok": False, "msg": f"#{eid} tr{tid} 无可用人脸或穿着向量"}

        if has_face:
            GALLERY_DIR.mkdir(parents=True, exist_ok=True)
            vec = embs_cache[face_key][None, :]
            if GALLERY_NPZ.exists() and GALLERY_META.exists():
                old = np.load(GALLERY_NPZ)["embeddings"]
                new_embs = np.concatenate([old, vec], axis=0) if len(old) else vec
                meta = json.loads(GALLERY_META.read_text(encoding="utf-8"))
            else:
                new_embs = vec
                meta = []
            meta.append({"idx": len(meta), "name": label, "source": f"router_ui_evt_{eid}_tr_{tid}", "eid": int(eid), "camera": camera})
            np.savez(GALLERY_NPZ, embeddings=new_embs)
            GALLERY_META.write_text(json.dumps(meta, ensure_ascii=False, indent=2), encoding="utf-8")
            total_meta = len(meta)
            updated_parts.append(f"人脸入库(共{total_meta}条)")

        body_vec_arr = l2_norm(embs_cache[body_key].astype(np.float32)) if has_body else None
        rel_h_val = None
        site_val = site
        if FEED_JSON.exists():
            try:
                feed = json.loads(FEED_JSON.read_text(encoding="utf-8"))
                for ev in feed:
                    if str(ev.get("eid")) == str(eid):
                        if not site_val:
                            site_val = ev.get("site") or ""
                        for t in ev.get("tracks") or []:
                            if str(t.get("tid")) == str(tid):
                                rel_h_val = t.get("rel_h")
                                break
                        break
            except Exception:
                pass

    if body_vec_arr is not None and label in FAMILY_NAMES:
        RUNTIME["l2_cache"].append({
            "day": datetime.now(CN_TZ).strftime("%Y-%m-%d"),
            "ts": time.time(),
            "eid": int(eid),
            "site": site_val or DEFAULT_SITE,
            "name": label,
            "rel_h": rel_h_val,
            "source": "manual",
            "body_vec": body_vec_arr,
        })
        max_pp = int(((RUNTIME.get("cfg") or {}).get("l2_osnet") or {}).get("max_entries_per_person", 6))
        save_l2_cache(RUNTIME["l2_cache"], max_per_person=max_pp)
        updated_parts.append("当日穿着缓存+1")

    return {"ok": True, "msg": f"已更新 [{label}] <- #{eid} tr{tid}（{' · '.join(updated_parts)}）"}


def undo_gallery():
    with LOCK:
        meta = json.loads(GALLERY_META.read_text(encoding="utf-8"))
        if len(meta) <= BASELINE_PROTECTED:
            return {"ok": False, "msg": f"已达基线保护上限（前 {BASELINE_PROTECTED} 条不可撤销）"}
        removed = meta.pop()
        old = np.load(GALLERY_NPZ)["embeddings"]
        np.savez(GALLERY_NPZ, embeddings=old[:-1])
        GALLERY_META.write_text(json.dumps(meta, ensure_ascii=False, indent=2), encoding="utf-8")
        return {"ok": True, "msg": f"已撤销 [{removed['name']}] ({removed['source']})，底库共 {len(meta)} 条"}


def render_html(token: str = ""):
    _, meta = load_gallery()
    st = load_state()
    feed = json.loads(FEED_JSON.read_text(encoding="utf-8")) if FEED_JSON.exists() else []
    push_txt = "已开启" if st.get("push_enabled", False) else "已暂停"
    tok_qs = f"?token={urllib.parse.quote(token, safe='')}" if token else ""

    cards = []
    for ev in feed[:40]:
        eid = ev["eid"]
        tr_html = []
        for tr in ev.get("tracks", []):
            tid = tr["tid"]
            b_img = f"<img src='/crops/{html.escape(str(tr['body_img']), quote=True)}{tok_qs}' class='body'/>" if tr.get("body_img") else ""
            f_img = f"<img src='/crops/{html.escape(str(tr['face_img']), quote=True)}{tok_qs}' class='face'/>" if tr.get("face_img") else "<div class='noface'>无人脸</div>"
            e_cam = html.escape(str(ev.get("camera") or ""), quote=True)
            e_site = html.escape(str(ev.get("site") or ""), quote=True)
            btns = "".join(
                f"<button data-eid='{html.escape(str(eid), quote=True)}' data-tid='{html.escape(str(tid), quote=True)}' "
                f"data-label='{html.escape(str(lb), quote=True)}' data-cam='{e_cam}' data-site='{e_site}' "
                f"onclick='tagBtn(this)'>{html.escape(str(lb))}</button>"
                for lb in LABELS
            ) if (tr.get("face_img") or tr.get("body_img")) else ""
            dec_cls = html.escape(str(tr.get("decision", "unknown")), quote=True)
            h_txt = f", h={tr['rel_h']:.2f}" if tr.get("rel_h") is not None else ""
            veto_txt = f" [身高否决:{html.escape(str(tr['height_veto']))}]" if tr.get("height_veto") else ""
            tr_html.append(f"""
            <div class='track {dec_cls}'>
              <div class='imgs'>{b_img}{f_img}</div>
              <div class='res'>{html.escape(str(tr.get('final_name') or ''))} (top1:{html.escape(str(tr.get('top1') or '-'))} {tr.get('s1',0):.3f}, m={tr.get('margin',0):.3f}, {tr.get('max_face_px',0)}px{h_txt}){veto_txt}</div>
              <div class='btns'>{btns}</div>
              <div class='st' id='st_{html.escape(str(eid), quote=True)}_{html.escape(str(tid), quote=True)}'></div>
            </div>""")
        cards.append(f"""
        <div class='event'>
          <div class='eh' style='display:flex;justify-content:space-between;align-items:center;'>
            <span><b>#{html.escape(str(eid))}</b> {html.escape(str(ev.get('site') or ''))} · {html.escape(str(ev.get('camera') or ''))} · {html.escape(str(ev.get('created_at') or ''))} · 耗时 {ev.get('elapsed_s')}s ({html.escape(str(ev.get('luma_mode') or ''))})</span>
            <button data-eid='{html.escape(str(eid), quote=True)}' onclick="rerun(this.dataset.eid, this)">重跑识别</button>
          </div>
          <div class='grid'>{''.join(tr_html) or '<div style="color:#888">无人体轨迹</div>'}</div>
        </div>""")

    return f"""<!doctype html><html lang='zh-CN'><head><meta charset='utf-8'/>
<title>Door Identity Review Console</title>
<style>
  body {{ background:#11141a; color:#e6e8ef; font-family:sans-serif; margin:16px; }}
  .bar {{ background:#181c24; border:1px solid #2b3242; border-radius:8px; padding:12px 16px; margin-bottom:14px; display:flex; gap:14px; align-items:center; flex-wrap:wrap; }}
  .event {{ background:#191d26; border:1px solid #2b3242; border-radius:8px; padding:12px; margin-bottom:12px; }}
  .eh {{ font-size:13px; color:#79c0ff; margin-bottom:8px; }}
  .grid {{ display:flex; flex-wrap:wrap; gap:12px; }}
  .track {{ background:#222733; border-radius:6px; padding:8px; width:260px; border:1px solid #333b4d; }}
  .track.confirmed {{ border-color:#2ea043; }}
  .track.l2_relay {{ border-color:#388bfd; }}
  .imgs {{ display:flex; gap:8px; height:120px; align-items:center; }}
  img.body {{ max-height:116px; max-width:120px; border-radius:4px; }}
  img.face {{ max-height:105px; max-width:105px; border-radius:4px; border:1px solid #555; }}
  .noface {{ width:90px; height:90px; background:#161922; color:#777; display:flex; align-items:center; justify-content:center; font-size:12px; border-radius:4px; }}
  .res {{ font-size:12px; margin:6px 0; color:#e6e8ef; }}
  .btns {{ display:flex; flex-wrap:wrap; gap:4px; }}
  button {{ background:#2c3344; color:#e6e8ef; border:1px solid #444d63; border-radius:4px; padding:4px 7px; cursor:pointer; font-size:12px; }}
  button:hover {{ background:#1f6feb; }}
  .st {{ font-size:12px; color:#7ee787; margin-top:4px; }}
</style></head>
<body>
  <div class='bar'>
    <b style='color:#7ee787;font-size:16px;'>门禁身份识别 24×7 实战纠错台</b>
    <span>底库: <b>{len(meta)}</b> 条（自动扩库: <b>{sum(1 for m in meta if m.get('auto'))}</b> 条）</span>
    <span>当日穿着缓存: <b>{len(RUNTIME.get('l2_cache') or [])}</b> 条</span>
    <span>游标: <b>#{st.get('last_eid')}</b></span>
    <span>飞书播报: <b id='ptxt'>{push_txt}</b></span>
    <button onclick='togglePush()'>切换飞书推送</button>
    <button onclick='undoLast()' style='background:#5a2323;'>撤销上一条入库</button>
    <button onclick='location.reload()'>刷新流水</button>
  </div>
  {''.join(cards) or '<p style="color:#888">暂无新识别记录，等待下一次门禁触发...</p>'}
  <script>
    const TOKEN = new URLSearchParams(location.search).get('token') || '';
    function apiHeaders(extra) {{
      const h = Object.assign({{}}, extra || {{}});
      if (TOKEN) h['Authorization'] = 'Bearer ' + TOKEN;
      return h;
    }}
    function tagBtn(btn) {{
      const d = btn.dataset;
      tag(d.eid, d.tid, d.label, d.cam, d.site, btn);
    }}
    async function tag(eid, tid, label, cam, site, btn) {{
      const r = await fetch('/api/tag', {{method:'POST', headers:apiHeaders({{'Content-Type':'application/json'}}), body:JSON.stringify({{eid, tid, label, camera:cam, site}})}});
      const j = await r.json();
      document.getElementById('st_'+eid+'_'+tid).innerText = j.msg;
      if (j.ok) btn.style.background = '#238636';
    }}
    async function undoLast() {{
      const r = await fetch('/api/undo', {{method:'POST', headers:apiHeaders()}});
      const j = await r.json();
      alert(j.msg);
      if (j.ok) location.reload();
    }}
    async function togglePush() {{
      const r = await fetch('/api/toggle_push', {{method:'POST', headers:apiHeaders()}});
      const j = await r.json();
      document.getElementById('ptxt').innerText = j.push_enabled ? '已开启' : '已暂停';
    }}
    async function rerun(eid, btn) {{
      btn.disabled = true;
      btn.innerText = '重跑中...';
      try {{
        const r = await fetch('/api/rerun', {{method:'POST', headers:apiHeaders({{'Content-Type':'application/json'}}), body:JSON.stringify({{eid: Number(eid)}})}});
        const j = await r.json();
        if (j.ok) location.reload();
        else alert(j.error || '重跑失败');
      }} finally {{
        btn.disabled = false;
        btn.innerText = '重跑识别';
      }}
    }}
  </script>
</body></html>"""


def lookup_feed_event(eid: int):
    if not FEED_JSON.exists():
        return None
    try:
        feed = json.loads(FEED_JSON.read_text(encoding="utf-8"))
        for ev in feed:
            if int(ev.get("eid") or 0) == eid and ev.get("clip_path"):
                return ev
    except Exception:
        pass
    return None


class Handler(BaseHTTPRequestHandler):
    def _is_authorized(self, parsed_query: str = "") -> bool:
        if not REVIEW_UI_TOKEN:
            return True
        auth = self.headers.get("Authorization", "")
        if auth.startswith("Bearer ") and hmac.compare_digest(auth[7:].strip(), REVIEW_UI_TOKEN):
            return True
        xkey = self.headers.get("X-API-Key", "").strip()
        if xkey and hmac.compare_digest(xkey, REVIEW_UI_TOKEN):
            return True
        qs = urllib.parse.parse_qs(parsed_query)
        qtok = (qs.get("token") or [""])[0]
        if qtok and hmac.compare_digest(qtok, REVIEW_UI_TOKEN):
            return True
        return False

    def do_GET(self):
        parsed = urllib.parse.urlparse(self.path)
        if parsed.path == "/health":
            entries, _ = load_gallery()
            payload = json.dumps({"ok": True, "gallery_count": len(entries)}).encode("utf-8")
            self.send_response(200)
            self.send_header("Content-Type", "application/json; charset=utf-8")
            self.end_headers()
            self.wfile.write(payload)
            return
        if not self._is_authorized(parsed.query):
            self.send_error(401)
            return
        if parsed.path in ("/", "/index.html"):
            qtok = (urllib.parse.parse_qs(parsed.query).get("token") or [""])[0]
            body = render_html(token=qtok if REVIEW_UI_TOKEN else "").encode("utf-8")
            self.send_response(200)
            self.send_header("Content-Type", "text/html; charset=utf-8")
            self.end_headers()
            self.wfile.write(body)
        elif parsed.path.startswith("/crops/"):
            fname = urllib.parse.unquote(parsed.path[len("/crops/"):])
            fpath = (CROPS_DIR / fname).resolve()
            if fpath.parent == CROPS_DIR.resolve() and fpath.exists():
                self.send_response(200)
                self.send_header("Content-Type", "image/jpeg")
                self.end_headers()
                self.wfile.write(fpath.read_bytes())
            else:
                self.send_error(404)
        else:
            self.send_error(404)

    def do_POST(self):
        parsed = urllib.parse.urlparse(self.path)
        if not self._is_authorized(parsed.query):
            self.send_error(401)
            return
        if not REVIEW_UI_TOKEN:
            origin = self.headers.get("Origin", "").strip()
            host = self.headers.get("Host", "").strip()
            if origin and host:
                origin_host = urllib.parse.urlparse(origin).netloc
                if origin_host != host:
                    self.send_error(403)
                    return
        if parsed.path in ("/api/tag", "/api/identify", "/api/rerun"):
            ctype = self.headers.get("Content-Type", "")
            if "application/json" not in ctype.lower():
                self.send_error(415)
                return
        length = int(self.headers.get("Content-Length", 0))
        if length < 0 or length > 1_048_576:
            self.send_error(413)
            return
        raw = self.rfile.read(length).decode("utf-8") if length else "{}"
        data = json.loads(raw)
        if self.path == "/api/tag":
            res = tag_sample(str(data["eid"]), str(data["tid"]), str(data["label"]), str(data.get("camera", "")), str(data.get("site", "")))
        elif self.path == "/api/undo":
            res = undo_gallery()
        elif self.path == "/api/identify":
            res = identify_clip(
                str(data.get("clip_path", "")),
                str(data.get("site", "")),
                int(data.get("eid") or 0),
                bool(data.get("force", False)),
                data.get("opened_at"),
            )
        elif self.path == "/api/rerun":
            eid_val = int(data.get("eid") or 0)
            ev = (lookup_db_event(eid_val) or lookup_feed_event(eid_val)) if eid_val > 0 else None
            if not ev or not ev.get("clip_path"):
                res = {"ok": False, "error": "event_or_clip_not_found"}
            else:
                res = identify_clip(
                    ev["clip_path"],
                    ev.get("site") or "",
                    eid_val,
                    force=True,
                    opened_at=ev.get("opened_at"),
                )
        elif self.path == "/api/toggle_push":
            st = load_state()
            st["push_enabled"] = not st.get("push_enabled", False)
            save_state(st)
            res = {"ok": True, "push_enabled": st["push_enabled"]}
        else:
            self.send_error(404)
            return
        payload = json.dumps(res, ensure_ascii=False).encode("utf-8")
        self.send_response(200)
        self.send_header("Content-Type", "application/json; charset=utf-8")
        self.end_headers()
        self.wfile.write(payload)

    def log_message(self, format, *args):
        pass


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument("--bench", type=str, default="", help="对指定本地视频跑 CPU 单事件压测")
    args = parser.parse_args()

    cfg_path = next((p for p in (THRESHOLDS_JSON, Path("/app/config/thresholds.json"), Path("/app/config/thresholds.example.json")) if p.exists()), None)
    if cfg_path is None:
        raise FileNotFoundError("No thresholds config found at /app/data/config/thresholds_v3.json or /app/config/thresholds.json")
    cfg = json.loads(cfg_path.read_text(encoding="utf-8"))
    engines = {
        "yolo": YOLOPersonDetector(YOLO_PATH),
        "scrfd": SCRFDDetector(SCRFD_PATH, input_size=(640, 640)),
        "arcface": ArcFaceRecognizer(ARCFACE_PATH),
        "osnet": OSNetReID(OSNET_PATH),
    }
    RUNTIME["cfg"] = cfg
    RUNTIME["engines"] = engines
    RUNTIME["l2_cache"] = load_l2_cache()
    entries, _ = load_gallery()
    print(f"[door-identity-v3] Loaded 4 engines + {len(entries)} gallery entries + {len(RUNTIME['l2_cache'])} l2_daily_cache")

    if args.bench:
        res = process_clip(Path(args.bench), engines, entries, cfg, [], {"id": 0, "site": "bench", "door_name": "bench"})
        print("BENCH_RESULT:", json.dumps(res, ensure_ascii=False))
        return

    app_id, app_secret, open_ids = load_env_feishu()
    print(f"[door-identity-v3] Feishu configured={bool(app_id and app_secret and open_ids)}, targets={len(open_ids)}")

    srv = ThreadingHTTPServer(("0.0.0.0", 18491), Handler)
    threading.Thread(target=srv.serve_forever, daemon=True).start()
    print("[door-identity-v3] Review UI listening on 0.0.0.0:18491")

    st = load_state()
    if st.get("last_eid") is None:
        st["last_eid"] = read_db_max_eid()
        save_state(st)
    print(f"[door-identity-v3] Polling /door-data/events.db from last_eid={st['last_eid']}")

    l2_cache = []
    LOGS_DIR.mkdir(parents=True, exist_ok=True)

    while True:
        try:
            st = load_state()
            rows = read_db_events_after(st["last_eid"])
            if rows:
                entries, _ = load_gallery()
                batch_by_site = {}
                for ev in rows:
                    clip_rel = ev.get("clip_path", "")
                    vpath = DOOR_DATA_DIR / clip_rel.lstrip("/")
                    if not vpath.exists():
                        st["last_eid"] = ev["id"]
                        save_state(st)
                        continue
                    with INFER_LOCK:
                        rec = process_clip(vpath, engines, entries, cfg, RUNTIME["l2_cache"], ev)
                    append_feed(rec)
                    day_str = datetime.now().strftime("%Y%m%d")
                    with (LOGS_DIR / f"identity_{day_str}.jsonl").open("a", encoding="utf-8") as lf:
                        lf.write(json.dumps(rec, ensure_ascii=False) + "\n")

                    hits = [
                        f"{t['final_name']}({t['s1']:.2f})" if t["decision"] == "confirmed" else t["final_name"]
                        for t in rec["tracks"]
                        if t["decision"] in ("confirmed", "l2_relay") and t["final_name"] != STRANGER_LABEL
                    ]
                    if hits:
                        site = rec["site"] or "门禁"
                        batch_by_site.setdefault(site, {"eids": [], "hits": [], "ts": rec["created_at"]})
                        batch_by_site[site]["eids"].append(f"#{rec['eid']}")
                        batch_by_site[site]["hits"].extend(hits)

                    st["last_eid"] = ev["id"]
                    save_state(st)
                    print(f"[evt #{rec['eid']}] {rec['elapsed_s']}s -> {[t['final_name'] for t in rec['tracks']]}")

                if st.get("push_enabled", False):
                    for site, info in batch_by_site.items():
                        uniq_hits = list(dict.fromkeys(info["hits"]))
                        msg = (
                            f"🪪 [门禁身份] {site} ({','.join(info['eids'])}) · "
                            f"{'、'.join(uniq_hits)} | {info['ts']}\n"
                            f"纠错台：{REVIEW_UI_URL}"
                        )
                        ok_send, msg_st = send_feishu_text(app_id, app_secret, open_ids, msg)
                        print(f"[Feishu] {site} -> ok={ok_send} ({msg_st})")
        except Exception as e:
            print(f"[Poll error] {e}")
        time.sleep(15)


if __name__ == "__main__":
    main()
