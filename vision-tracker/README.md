# Duck vision tracker

Visual servoing for XGO-Duck: pulls the duck's MJPEG stream, detects a **person**
or a **ball**, and steers the duck through its leased cockpit-joystick API.

The duck itself runs no ML. All detection and control live here, on a machine
with spare CPU (the NAS is an Intel N100, which handles YOLOv8n at ~30-50 ms
per frame at 480 px).

## How it works

```
board 640x480 MJPEG ──HTTP──▶ YOLOv8n (every N frames) ──▶ IoU tracker
                                                              │
                          ToF range ──────────────┐           ▼
                                                  └──▶ Servo (yaw/forward)
                                                              │
                                              POST /api/cockpit/motion
                                              (lease, >=5 Hz or it expires)
```

- **Detection every N frames, tracking in between.** 12 fps detection is plenty
  for a walking person or a rolling ball and costs a third of per-frame inference.
- **Camera size is only a proxy for distance.** The ToF range has the final say:
  inside `stop_tof_mm` the duck backs off, inside `min_tof_mm` it stops walking.
- **The board's cockpit lease expires after 0.4 s.** The loop runs at 10-12 Hz and
  re-arms the lease if a tick is late, so the duck can never keep walking blind.
- **Lost target.** After `lost_grace_s` the duck stops and turns slowly to search
  (and turns the fill light on, if enabled).

## Setup

```bash
# 1. export the detector once (on a machine with torch)
python -c "from ultralytics import YOLO; YOLO('yolov8n.pt').export(format='onnx', imgsz=480, simplify=True, opset=12)"
mv yolov8n.onnx models/

# 2. run locally (observe-only by default: no motion commands)
pip install -r requirements.txt
python -m app.main --target person --serve --port 8099      # browser preview
python -m app.main --target ball --record out.mp4 --seconds 30
python -m app.main --target person --drive                   # only with servos

# 3. or in a container (this is how the NAS runs it)
docker build -t duck-vision:1.0.0 .
docker run -d --name duck-vision --restart unless-stopped -p 8099:8099 duck-vision:1.0.0
```

Open `http://<host>:8099/` for the annotated MJPEG view and `/status.json` for
machine-readable state (`state`, `fps`, `tracks`, `target`, `forward`, `yaw`, `tof_mm`).

### Flags

| Flag | Meaning |
|---|---|
| `--target person\|ball` | COCO class to follow |
| `--serve` / `--port` | annotated MJPEG preview server |
| `--record PATH` | write the annotated video |
| `--preview` | local OpenCV window (needs a display) |
| `--drive` | actually command the duck (needs standing servos) |
| `--seconds N` | stop after N seconds |

### Sources

`board.source: frame` (default) polls `/api/media/camera/frame` — the newest
frame every time, no buffering. `stream` subscribes to the MJPEG endpoint
instead; OpenCV's decoder buffers a few frames there, which shows up as lag.

## Measured on the target hardware

Intel N100 (the NAS), YOLOv8n @480, `detect_every: 3`, `target_fps: 12`:

| threads | inference | note |
|---|---|---|
| 1 | 115 ms | |
| **2 (default)** | **63 ms** | ~0.32 core total, leaves cores for ASR |
| 4 | 48 ms | starves the voice pipeline |

JPEG decode 3.3 ms, encode 2.4 ms. Camera frame fetch from the board: 35-58 ms.


`config.yaml` holds the board address, the target class and every gain/limit.
`--target` overrides `tracking.target` at runtime.

## Tests

```bash
python -m pytest tests -q
```

The controller and tracker are pure Python; no camera, model or network needed.

## Tuning cheatsheet

| Symptom | Knob |
|---|---|
| Turns too aggressively / oscillates | lower `yaw_gain`, raise `yaw_deadband` |
| Walks too close before stopping | raise `approach_below`, raise `min_tof_mm` |
| Never walks forward | lower `approach_below` (bbox height ratio is small when far) |
| Loses the target while turning | raise `lost_grace_s`, lower `max_yaw` |
| Jitters between forward and stop | raise `max_forward_delta` smoothing or widen the dead zone |

## Safety

- `forward_speed` is capped at 0.10 m/s (the board's voice limiter is 0.15).
- Any voice interaction takes the motion lease away; the loop stops within one tick.
- `SIGINT`/`SIGTERM` → `stop` command, light off.

## Licence note

`yolov8n` (Ultralytics) is AGPL-3.0. Fine for personal use. For anything
commercial, swap the detector for YOLOX-nano or RT-DETR (Apache-2.0); only
`app/detector.py` changes.
