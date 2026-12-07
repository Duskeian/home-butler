# home-door-identity

**English** | [简体中文](README.zh-CN.md)

> **Local-first door-access identity & scene-reporting system.**  
> 24×7 pure-CPU local identity recognition + on-demand local GPU vision summary + optional cloud VLM fallback.

---

## Who Is This For

- **Self-hosters with a mini-PC / side-router + IP camera + Home Assistant**: x86_64/ARM64 Linux with >= 2 GiB free RAM; runs 24×7 on CPU alone — no GPU, no cloud, and no subscription required.
- **Users avoiding cloud doorbells**: Unlike Ring or Nest, which upload footage and require subscriptions, everything runs locally by default and cloud fallback is disabled out of the box.
- **Precision-first users who prefer "I don't know" over a wrong guess**: V4.1 is designed specifically to prevent overconfidence — it would rather report `Suspected` or `Unknown` than misidentify someone.

## How It Compares

| Solution | Focus | Recognition | Hardware | Notes |
| --- | --- | --- | --- | --- |
| Frigate | Full NVR (recording + object detection) | Primarily object detection; no native face ID | Recommends Coral TPU/GPU; CPU works with higher load | Most feature-rich NVR, but not built specifically for entryway identity |
| Double Take | Face-recognition add-on for Frigate | Depends on Frigate + external face backend (CompreFace / DeepStack, etc.) | Follows Frigate | Requires setting up Frigate first, then wiring a face backend |
| CodeProject.AI | General-purpose face / object AI server | Multi-module (faces, objects, scenes) | Heavier; Windows/.NET-oriented | General AI backend rather than a turnkey door-identity pipeline |
| **home-door-identity (this project)** | **Dedicated entryway identity recognition** | **Face + clothing ReID with Confirmed / Suspected tiers** | **Pure-CPU mini-PC is enough** | **Standalone (no Frigate required); built-in review UI; stays inside LAN by default** |

In short: Frigate is for NVR recording, Double Take adds face recognition onto Frigate, and CodeProject.AI is a general AI backend; this project does one job — entryway identity — and only calls a name when it is confident.

---

## Core Features

1. **Pure-CPU 24×7 Standalone Recognition (`door-identity`)**
   - Runs 4 lightweight ONNX models continuously on a GPU-less side-router or mini-PC (x86_64/ARM64 Linux, >= 2 GiB free RAM recommended): **YOLOv8 person detection + SCRFD face detection + ArcFace 512-d face embedding + OSNet 512-d same-day clothing ReID**.
   - Identifies household members **without any LLM**, and includes a built-in web Review UI for one-click gallery enrollment.
2. **V4.1 Anti-Overconfidence Tiered Decision**
   - Strictly separates **`Confirmed` (`s1 >= 0.42, margin >= 0.08`)** from **`Suspected` (`0.34–0.42`, notify-only and never enters the same-day clothing cache)**.
   - Supports per-site resident time windows, competitive visitor blocking, L2 cross-identity margin checks (`osnet_cos >= 0.76, margin >= 0.05`), and an optional monocular perspective height prior.
3. **On-Demand Local GPU Vision Summary (`local-vision-pc`, optional experimental component)**
   - When a LAN GPU host is online, a lightweight daemon starts `llama-server` (e.g., `Qwen4-35B-A3B`) on demand to produce a 1–2 sentence action and outfit summary, then automatically unloads after 125s idle to free VRAM.
4. **Optional Cloud VLM Fallback (`door-reporter`, disabled by default)**
   - Triggered only when the local GPU host is offline and unconfirmed people remain, using an OpenAI-compatible multimodal API capped by daily/monthly SQLite quota ledgers.
   - **Data boundary notice**: Cloud requests **never** send names, face gallery embeddings, or site profiles — only timestamp-cropped, metadata-stripped low-res frames (`768px` JPEG) with a generic scene prompt. However, in **mixed events where the same clip contains both confirmed and unknown people**, enabling cloud fallback still sends the full event frame set (the images themselves may still contain recognizable faces or surroundings). Keep `CLOUD_VLM_ENABLED=false` if nothing may leave your LAN.

---

## V4.1 Thresholds & Tuning Guide

One design rule governs everything: **better a miss than a false positive** (precision over recall). All defaults live in `config/thresholds.example.json` (`l1_face` / `l2_osnet` / `site_residents` / `height_prior`).

### L1 Face: Three Decision Tiers

| Tier | Condition | Meaning |
| --- | --- | --- |
| Confirmed | Face >= 22px and `s1 >= 0.42` and `margin >= 0.08` | Calls out a name only when score is high enough and clearly ahead of #2 |
| Confirmed (small-face lane) | Face 16–22px and `s1 >= 0.44` and `margin >= 0.10` | Smaller faces carry noisier features, so the bar is raised |
| Suspected | Face >= 18px and `s1 >= 0.34` and `margin >= 0.04` | Notify-only; excluded from same-day clothing cache and auto-enroll until confirmed in Review UI |
| Stranger / Unconfirmed | Below the suspected bar | Reports "Stranger" or "Unconfirmed" without guessing a name |

**Why `0.42 / 0.08`?** `s1` is the ArcFace cosine similarity; `0.42` is the practical floor that reliably separates household members from visitors under real doorway angles and lighting. Requiring `margin >= 0.08` (gap between #1 and #2) prevents two similar-looking people from trading places — a high absolute score alone is not enough; the winner must win cleanly. The small-face lane tightens this to `0.44 / 0.10` because fewer pixels mean higher collision risk.

### Stricter Rules for Visitors

Non-resident (visitor) profiles face a higher bar for direct naming: face `>= 24px`, `s1 >= 0.46`, and at least `0.08` above the top resident score. Because the system has no prior expectation of a visitor appearing, it prefers a miss over a false callout.

**Competition blocking**: Even when a visitor does not clear the direct-naming bar, any visitor score `>= 0.42` or above the top resident score still competes in the resident's `margin` calculation — preventing a strong visitor match from squeezing a resident into a false confirmation.

### L2 Same-Day Clothing Relay: Corroboration Only, Never Standalone

Clothing appearance (OSNet) is far weaker than face features, so L2 never identifies someone on its own. It only relays an identity when **all** of the following hold:

- A **confirmed** cache entry for that member already exists on the same day at the same site (`never_identify_alone=true`);
- Same calendar day, same site, and no cross-group matching between adults and children;
- Relative height difference `|Δrel_h| <= 0.22`;
- Clothing cosine similarity `osnet_cos >= 0.76`, with a Top-1 vs. Top-2 different-member margin `>= 0.05`.

If any single condition fails, the result degrades to `Suspected` or `Unknown`. Clothing is corroborating evidence, never primary proof.

### Perspective Height Prior (Optional, Off by Default)

Using per-site ground foot-point `y2` perspective calibration, when `s1 < 0.55`, this vetoes physically implausible adult/child misidentifications (such as mistaking a child for an adult). Disabled by default because each camera angle requires site-specific calibration.

### Tuning Tips

- **False positives (A misidentified as B)**: Tighten `s1_min` (e.g., `0.42 -> 0.45`) and `margin_min` (e.g., `0.08 -> 0.10`) first, then check whether two similar-looking gallery profiles need cleaner samples or extra angles.
- **False negatives (residents frequently marked Suspected/Unknown)**: Inspect gallery quality first (do they only have one frontal shot? any glasses/hat samples?), then lower `suspect_s1_min` slightly (e.g., `0.34 -> 0.32`) so more clips reach the Review UI for manual confirmation — avoid lowering the Confirmed threshold directly.
- **Visitors misidentified as residents**: Raise `visitor_s1_min` (e.g., `0.46 -> 0.48`) or increase `visitor_over_resident_margin`.
- After any threshold change, run `tests/test_v41_core.py` for regression and inspect a batch of real events in the Review UI before locking it in.

---

## Architecture

```mermaid
flowchart LR
    HA["Home Assistant Door/Motion Sensor"] --> Trigger["examples/ha_rtsp_trigger.py\nffmpeg captures 10s RTSP clip"]
    Trigger --> Reporter["door-reporter\nFusion & Notification"]
    Reporter -->|"POST /api/identify"| Identity["door-identity V4.1\nPure-CPU 4x ONNX + Review UI"]
    Identity -->|"confirmed / suspected / unknown"| Reporter

    Reporter -->|"Optional PC online: action summary"| LocalPC["local-vision-pc\nOn-demand llama-server\n125s idle unload"]
    Reporter -->|"Optional PC offline & unknown present"| Cloud["Cloud VLM API\nStripped frames only, zero names/profiles"]
    Reporter -->|"Final message"| Webhook["Webhook Notification"]
```

---

## Data Flow & Privacy Boundaries

| Data Type | Local Identity Service (`door-identity`) | Local GPU Host (`local-vision-pc`) | Third-Party Cloud (`door-reporter`, optional) |
| :--- | :---: | :---: | :---: |
| Raw door clips / face crops | ✅ Stored locally | ❌ 1–3 sampled frames only | ⚠️ When enabled: 2–3 stripped low-res frames |
| Face gallery embeddings (`.npz`) / daily cache | ✅ Stored locally | ❌ Never accessed | ❌ **Never sent** |
| Member names / site profiles | ✅ Local config | ⚠️ Text prompt hint only | ❌ **Never sent** |

> **Security notice**: `docker-compose.example.yml` binds the Review UI to `127.0.0.1:18491` by default. If you need LAN access from another device, set a strong random `REVIEW_UI_TOKEN` in `.env` first and pass `?token=...` in the URL or `Authorization: Bearer ...` in request headers.

---

## Quick Start (Minimal Zero-HA Loop)

> Run all commands below inside `deploy/door-identity/`. After cloning the root repository, enter this directory first:
>
> ```bash
> cd deploy/door-identity
> ```

### 1. Prepare the 4 ONNX Models (Place in `./models/`)

`door-identity` loads the following 4 models from `/app/data/models/` (mounted read-only from `./models` by Compose). Ensure your exported models match these exact input/output tensor contracts:

| Filename | Purpose | Input Tensor Contract | Output Tensor Contract | Source & License Notice |
| :--- | :--- | :--- | :--- | :--- |
| `yolo26l-dml-960x544.onnx` | Person detection | RGB `float32 [1,3,544,960]` (`0..1`) | `[1,N,6]` (`x1,y1,x2,y2,score,cls`, `cls==0` = person, end-to-end NMS included) | Ultralytics YOLO ONNX export (`imgsz=544,960 nms=True`); subject to upstream YOLO license |
| `det_10g.onnx` | SCRFD face detection | BGR->RGB `float32 [1,3,640,640]` (`(x-127.5)/128`) | 9 outputs (scores/bboxes/kps for strides 8/16/32, 2 anchors per cell) | InsightFace `buffalo_l` (**upstream weights restricted to non-commercial research use**) |
| `w600k_r50.onnx` | ArcFace face embedding | RGB `float32 [1,3,112,112]` (`(x-127.5)/127.5`) | `[1,512]` L2-normalized vector | InsightFace `buffalo_l` (**upstream weights restricted to non-commercial research use**) |
| `osnet_ain_x1_0_msmt17.onnx` | OSNet clothing ReID | RGB `float32 [N,3,256,128]` (dynamic batch, ImageNet mean/std) | `[N,512]` L2-normalized vector | Torchreid ONNX export (subject to upstream open-source license) |

### 2. Copy Configs & Environment File

```bash
cp .env.example .env
cp config/thresholds.example.json config/thresholds.json
cp config/site_profiles.example.json config/site_profiles.json
```

Edit `.env`, `config/thresholds.json`, and `config/site_profiles.json` for your sites and household members (all three are in `.gitignore`).

### 3. Start the CPU Identity Service & Wait for Ready

```bash
docker compose -f docker-compose.example.yml up -d --build door-identity
```

Check health:

```bash
curl http://127.0.0.1:18491/health
```

### 4. Single-Clip Dry-Run (No Home Assistant Required)

Place a test `.mp4` at `./data/clips/test.mp4` and run:

```bash
docker compose -f docker-compose.example.yml run --rm --no-deps --entrypoint python3 ha-trigger \
  -c "import sys; sys.path.insert(0, '/app/reporter'); import door_split_report as dsr; print(dsr.query_identity('clips/test.mp4', 'Entry-North'))"
```

With an empty initial gallery, the service returns `unknown` and saves face/body crops to the Review UI. Open `http://127.0.0.1:18491/` and click a member button to enroll your first gallery entries.

### 5. (Optional) Enable Live Home Assistant Listener

Set `HA_WS_URL`, `HA_TOKEN`, and `SENSOR_MAP_JSON` in `.env`, then start with `--profile ha`:

```bash
docker compose -f docker-compose.example.yml --profile ha up -d
```

---

## Offline Tests

The repository includes unit tests that require no model weights or internet access:

```bash
PYTHONDONTWRITEBYTECODE=1 python -m unittest discover -s tests -v
```

---

## License

First-party code in this repository is licensed under the [MIT License](LICENSE).  
The third-party ONNX model weights listed above are not included in this repository and remain subject to their respective upstream licenses (notably InsightFace `buffalo_l` non-commercial research terms).
