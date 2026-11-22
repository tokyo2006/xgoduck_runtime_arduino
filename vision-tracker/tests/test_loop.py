"""Integration smoke test: detector + tracker + servo on a real frame.

Skipped automatically when the model or the sample frame is missing, so the
unit suite still runs on a clean checkout.
"""
from pathlib import Path

import pytest

cv2 = pytest.importorskip("cv2")
pytest.importorskip("onnxruntime")

from app.controller import Limits, Servo
from app.detector import COCO_PERSON, YoloDetector
from app.tracker import Detection, IouTracker

MODEL = Path(__file__).resolve().parents[1] / "models/yolov8n.onnx"
SAMPLE = Path("/tmp/bus.jpg")


@pytest.mark.skipif(not MODEL.exists(), reason="yolov8n.onnx not exported")
@pytest.mark.skipif(not SAMPLE.exists(), reason="sample frame not available")
def test_person_detected_and_centred_target_does_not_turn():
    img = cv2.imread(str(SAMPLE))
    detector = YoloDetector(MODEL, imgsz=480)
    tracker = IouTracker(min_hits=1)
    servo = Servo(Limits(max_forward_delta=1.0))

    dets = detector.detect(img, class_ids=[COCO_PERSON])
    assert dets, "expected at least one person in the sample frame"

    tracks = tracker.update([Detection(c, s, b) for c, s, b in dets])
    assert tracks

    # Largest person in bus.jpg sits roughly centred; the servo must not turn hard.
    h, w = img.shape[:2]
    x1, y1, x2, y2 = tracks[0].box
    bbox = ((x1 + x2) / 2 / w, (y1 + y2) / 2 / h, (x2 - x1) / w, (y2 - y1) / h)
    cmd = servo.step(bbox, tof_mm=3000, dt=0.1)
    assert abs(cmd.yaw) < 0.8


@pytest.mark.skipif(not MODEL.exists(), reason="yolov8n.onnx not exported")
@pytest.mark.skipif(not SAMPLE.exists(), reason="sample frame not available")
def test_target_on_the_right_turns_right():
    img = cv2.imread(str(SAMPLE))
    h, w = img.shape[:2]
    # Fake a detection in the right third of the frame.
    bbox = (0.80, 0.50, 0.10, 0.35)
    servo = Servo(Limits(max_forward_delta=1.0))
    cmd = servo.step(bbox, tof_mm=3000, dt=0.1)
    assert cmd.yaw < 0
