"""Visual servoing loop: pull frames, detect every N frames, track, steer.

Run:
    python -m app.main --config config.yaml --target person
    python -m app.main --config config.yaml --target ball --dry-run
"""
import argparse
import signal
import sys
import time
from pathlib import Path

import cv2
import yaml

from .controller import Command, Limits, Servo
from .detector import COCO_ORANGE, COCO_PERSON, COCO_SPORTS_BALL, OrangeBlobDetector, YoloDetector
from .source import (CockpitDriver, FakeDriver, FramePollSource, Light, MjpegSource,
                     TofPoller, TofReader, Twist, tof_payload)
from .tracker import Detection, IouTracker

CLASS_IDS = {"person": COCO_PERSON, "ball": COCO_SPORTS_BALL,
             "orange": COCO_ORANGE, "pumpkin": COCO_ORANGE}


def load_config(path):
    with open(path, "r", encoding="utf-8") as fh:
        return yaml.safe_load(fh)


def pick_target(tracks, class_id):
    """Largest visible instance of the wanted class: standing in for 'closest'."""
    best = None
    best_area = 0.0
    for track in tracks:
        if track.class_id != class_id:
            continue
        x1, y1, x2, y2 = track.box
        area = max(0.0, x2 - x1) * max(0.0, y2 - y1)
        if area > best_area:
            best, best_area = track, area
    return best


def main(argv=None):
    ap = argparse.ArgumentParser()
    ap.add_argument("--config", default=str(Path(__file__).parent.parent / "config.yaml"))
    ap.add_argument("--target", choices=sorted(CLASS_IDS), default=None)
    ap.add_argument("--model", default=str(Path(__file__).parent.parent / "models/yolov8n.onnx"))
    ap.add_argument("--dry-run", action="store_true", help="print commands instead of driving")
    ap.add_argument("--drive", action="store_true",
                    help="actually command the duck (requires standing servos)")
    ap.add_argument("--preview", action="store_true", help="show annotated frames in a window")
    ap.add_argument("--serve", action="store_true", help="serve annotated MJPEG at --port")
    ap.add_argument("--port", type=int, default=8099, help="preview server port")
    ap.add_argument("--record", default="", help="write annotated video to this path")
    ap.add_argument("--seconds", type=float, default=0, help="stop after N seconds (0 = run forever)")
    args = ap.parse_args(argv)

    cfg = load_config(args.config)
    tracking = cfg["tracking"]
    target_name = args.target or tracking["target"]
    class_id = CLASS_IDS[target_name]

    detector = YoloDetector(args.model, imgsz=tracking.get("detect_imgsz", 480),
                            score_threshold=float(tracking.get("score_threshold", 0.35)),
                            num_threads=tracking.get("detect_threads", 2))
    color_detector = OrangeBlobDetector(
        min_area=tracking.get("color_min_area", 300),
        min_saturation=tracking.get("color_saturation", 150),
        min_cx=tracking.get("color_min_cx", 0.15), max_cx=tracking.get("color_max_cx", 0.85),
        min_cy=tracking.get("color_min_cy", 0.50), max_cy=tracking.get("color_max_cy", 0.95))
    tracker = IouTracker()
    servo = Servo(Limits(
        yaw_gain=tracking["yaw_gain"],
        yaw_deadband=tracking["yaw_deadband"],
        max_yaw=tracking["max_yaw"],
        approach_below=tracking["approach_below"],
        retreat_above=tracking["retreat_above"],
        forward_speed=tracking["forward_speed"],
        back_speed=tracking["back_speed"],
        search_yaw=tracking["search_yaw"],
        lost_grace_s=tracking["lost_grace_s"],
        min_tof_mm=tracking["min_tof_mm"],
        stop_tof_mm=tracking["stop_tof_mm"],
    ))

    source_kind = cfg["board"].get("source", "frame")
    if source_kind == "stream":
        source = MjpegSource(cfg["board"]["stream_url"],
                             start_url=cfg["board"].get("camera_start_url"),
                             stop_url=cfg["board"].get("camera_stop_url"))
    else:
        source = FramePollSource(cfg["board"]["frame_url"],
                                 start_url=cfg["board"].get("camera_start_url"),
                                 stop_url=cfg["board"].get("camera_stop_url"),
                                 fps=float(tracking["target_fps"]))
    tof = TofPoller(TofReader(cfg["board"]["tof_url"]))
    light = Light(cfg["board"]["light_url"])
    driver = FakeDriver() if (args.dry_run or not args.drive) else CockpitDriver(
        cfg["board"]["motion_url"], cfg["driver"]["controller_id"])

    running = True

    def shutdown(*_):
        nonlocal running
        running = False

    signal.signal(signal.SIGINT, shutdown)
    signal.signal(signal.SIGTERM, shutdown)

    every = max(1, int(tracking["detect_every"]))
    period = 1.0 / float(tracking["target_fps"])
    last_tof, tof_mm, tof_snapshot = 0.0, None, None
    frame_no = 0
    last_cmd = None
    writer = None
    paused = False

    if tracking.get("light_when_lost", True):
        light.set(True)

    print(f"[track] target={target_name} dry_run={args.dry_run}", flush=True)
    started_at = time.monotonic()
    frames_seen = 0
    preview = None
    if args.serve:
        from .preview_server import PreviewServer
        faces = None
        fcfg = cfg.get("faces", {}) or {}
        if fcfg.get("enabled", True):
            from .faces import FaceService
            faces = FaceService(
                det_path=fcfg.get("det_model", "models/face_detection_yunet_2023mar.onnx"),
                rec_path=fcfg.get("rec_model", "models/face_recognition_sface_2021dec.onnx"),
                db_path=fcfg.get("db_path", "data/faces.db"),
                threshold=float(fcfg.get("threshold", 0.45)),
                margin=float(fcfg.get("margin", 0.06)),
            )
            print(f"[faces] engine available={faces.available}", flush=True)
        preview = PreviewServer(
            port=args.port,
            faces=faces,
            frame_url=cfg["board"]["frame_url"],
            camera_start_url=cfg["board"].get("camera_start_url"),
            camera_stop_url=cfg["board"].get("camera_stop_url"),
            stream_url=cfg["board"].get("stream_url"),
        ).start()
        print(f"[track] preview: http://<this-host>:{args.port}/", flush=True)
    was_sending = False
    last_track_at = 0.0
    try:
        while running:
            if args.seconds and time.monotonic() - started_at >= args.seconds:
                break
            started = time.monotonic()
            sending = False
            if preview is not None:
                control = preview.hub.get_control()
                if control.get("target"):
                    target_name = control["target"]
                    class_id = CLASS_IDS[target_name]
                driving = bool(control.get("active"))
                # active=true runs detection/preview; drive=true is a second,
                # explicit gate before any cockpit command leaves the box.
                sending = driving and bool(control.get("drive"))
            else:
                driving = True
                sending = not (args.dry_run or not args.drive)
            if not driving:
                if not paused:
                    driver.stop()
                    paused = True
                    source.close()          # release the camera entirely
                    tracker.reset()
                    servo.reset()
                if preview is not None:
                    preview.publish_status({"state": "idle", "fps": 0, "tracks": 0,
                                            "target": None, "reason": "not_tracking",
                                            "tof": tof_payload(tof.current())})
                time.sleep(0.4)
                continue
            paused = False
            frame = source.read()
            if frame is None:
                driver.stop()
                servo.reset()
                if preview is not None:
                    preview.publish_status({"state": "no_camera", "fps": 0,
                                            "tracks": 0, "target": None,
                                            "tof": tof_payload(tof.current())})
                time.sleep(0.2)
                continue

            if frame_no % every == 0:
                active = color_detector if target_name in ("pumpkin", "orange") else detector
                dets = active.detect(frame, class_ids=[class_id])
                tracks = tracker.update([Detection(c, s, b) for c, s, b in dets])
            else:
                tracks = tracker.update([])
            frame_no += 1
            frames_seen += 1

            tof_snapshot = tof.current()
            tof_mm = None
            if tof_snapshot:
                # Only the centre zone is the target's range. The grid's min
                # value is usually the floor/table edge and made the duck
                # think the pumpkin was 0.5 m away. Above 1 m the camera drives.
                value = tof_snapshot.get("center_mm")
                if (isinstance(value, (int, float)) and value > 0
                        and value <= tracking.get("tof_engage_mm", 1000)):
                    tof_mm = float(value)

            track = pick_target(tracks, class_id)
            h, w = frame.shape[:2]
            if track is not None:
                x1, y1, x2, y2 = track.box
                bbox = ((x1 + x2) / 2 / w, (y1 + y2) / 2 / h,
                        (x2 - x1) / w, (y2 - y1) / h)
            else:
                bbox = None

            if track is not None:
                last_track_at = time.monotonic()
            elif (tof_mm is not None
                  and time.monotonic() - last_track_at <= tracking.get("tof_fallback_s", 2.0)):
                # The plush pumpkin fills the frame and the colour blob can drop
                # at ~30 cm. The range finder now sees it, so keep a straight
                # approach governed by ToF instead of spinning to search.
                bbox = (0.5, 0.5, 0.2, 0.5)
            cmd: Command = servo.step(bbox, tof_mm, period)
            if sending:
                # 先补一次租约，再发本帧速度；检测慢的时候也不会让板端超时归零
                if hasattr(driver, 'keepalive'):
                    driver.keepalive()
                driver.drive(Twist(cmd.forward, cmd.lateral, cmd.yaw))
            elif was_sending:
                driver.stop()
            was_sending = sending

            if args.preview or args.record or args.serve:
                from . import overlay
                fps_now = frames_seen / max(1e-6, time.monotonic() - started_at)
                annotated = overlay.draw(frame, tracks, track, cmd, fps_now, target_name)
                if args.serve:
                    ok, jpeg = cv2.imencode(".jpg", annotated, [cv2.IMWRITE_JPEG_QUALITY, 75])
                    if ok:
                        preview.publish_jpeg(jpeg.tobytes(), {
                            "state": "tracking" if track is not None else (
                                "search" if cmd.searching else "idle"),
                            "fps": round(fps_now, 1),
                            "tracks": len(tracks),
                            "target": None if track is None else track.track_id,
                            "forward": round(cmd.forward, 3),
                            "yaw": round(cmd.yaw, 3),
                            "tof_mm": tof_mm,
                            "tof": tof_payload(tof_snapshot),
                        })
                if writer is None and args.record:
                    fourcc = cv2.VideoWriter_fourcc(*"mp4v")
                    writer = cv2.VideoWriter(args.record, fourcc, 12.0,
                                             (annotated.shape[1], annotated.shape[0]))
                if writer is not None:
                    writer.write(annotated)
                if args.preview:
                    cv2.imshow("duck tracking", annotated)
                    if cv2.waitKey(1) & 0xFF == ord("q"):
                        running = False

            if last_cmd is None or (abs(cmd.forward - last_cmd[0]) > 0.02
                                    or abs(cmd.yaw - last_cmd[1]) > 0.1
                                    or cmd.searching != last_cmd[2]):
                print(f"[track] fwd={cmd.forward:+.2f} yaw={cmd.yaw:+.2f} "
                      f"{'SEARCH' if cmd.searching else ''} "
                      f"tof={tof_mm if tof_mm is not None else '-'} "
                      f"tracks={len(tracks)}", flush=True)
                last_cmd = (cmd.forward, cmd.yaw, cmd.searching)

            elapsed = time.monotonic() - started
            if elapsed < period:
                time.sleep(period - elapsed)
    finally:
        driver.stop()
        source.close()
        if writer is not None:
            writer.release()
        if preview is not None:
            preview.stop()
        if args.preview:
            cv2.destroyAllWindows()
        if tracking.get("light_when_lost", True):
            light.set(False)
        elapsed = max(1e-6, time.monotonic() - started_at)
        print(f"[track] stopped: {frames_seen} frames in {elapsed:.1f}s "
              f"= {frames_seen/elapsed:.1f} fps", flush=True)
    return 0


if __name__ == "__main__":
    sys.exit(main())
