"""YOLOv8 ONNX detector with letterbox preprocessing."""
import numpy as np

try:
    import cv2
except ImportError:  # tests can run without OpenCV
    cv2 = None

# COCO class ids we care about
COCO_PERSON = 0
COCO_SPORTS_BALL = 32
COCO_ORANGE = 49


class YoloDetector:
    def __init__(self, model_path, imgsz=480, score_threshold=0.35, providers=None,
                 num_threads=2):
        import onnxruntime as ort

        opts = ort.SessionOptions()
        opts.graph_optimization_level = ort.GraphOptimizationLevel.ORT_ENABLE_ALL
        # Cap threads: the NAS also runs ASR/TTS, and 2 threads already give
        # 16 fps here (4 threads only 21 fps for twice the cores).
        opts.intra_op_num_threads = int(num_threads)
        self.session = ort.InferenceSession(
            str(model_path), sess_options=opts,
            providers=providers or ["CPUExecutionProvider"],
        )
        self.input_name = self.session.get_inputs()[0].name
        self.imgsz = imgsz
        self.score_threshold = score_threshold

    def _letterbox(self, frame):
        h, w = frame.shape[:2]
        scale = min(self.imgsz / w, self.imgsz / h)
        nw, nh = int(round(w * scale)), int(round(h * scale))
        resized = cv2.resize(frame, (nw, nh))
        canvas = np.full((self.imgsz, self.imgsz, 3), 114, dtype=np.uint8)
        dx, dy = (self.imgsz - nw) // 2, (self.imgsz - nh) // 2
        canvas[dy:dy + nh, dx:dx + nw] = resized
        blob = canvas[:, :, ::-1].astype(np.float32) / 255.0     # BGR -> RGB
        return np.ascontiguousarray(blob.transpose(2, 0, 1)[None]), scale, dx, dy

    def detect(self, frame, class_ids=None):
        """Return [(class_id, score, (x1, y1, x2, y2))] in pixels of the input frame."""
        blob, scale, dx, dy = self._letterbox(frame)
        preds = self.session.run(None, {self.input_name: blob})[0]
        preds = np.squeeze(preds, 0).T                     # (N, 4+nc)
        boxes, scores = preds[:, :4], preds[:, 4:]
        class_ids_all = scores.argmax(1)
        conf = scores.max(1)

        keep = conf >= self.score_threshold
        if class_ids is not None:
            keep &= np.isin(class_ids_all, list(class_ids))
        if not keep.any():
            return []

        boxes, conf, class_ids_all = boxes[keep], conf[keep], class_ids_all[keep]
        # cx, cy, w, h -> x1, y1, x2, y2 in letterboxed coords
        xy = np.empty_like(boxes)
        xy[:, 0] = boxes[:, 0] - boxes[:, 2] / 2
        xy[:, 1] = boxes[:, 1] - boxes[:, 3] / 2
        xy[:, 2] = boxes[:, 0] + boxes[:, 2] / 2
        xy[:, 3] = boxes[:, 1] + boxes[:, 3] / 2

        indices = cv2.dnn.NMSBoxes(
            xy.tolist(), conf.tolist(), self.score_threshold, 0.45)
        out = []
        for i in np.array(indices).flatten():
            x1 = (xy[i, 0] - dx) / scale
            y1 = (xy[i, 1] - dy) / scale
            x2 = (xy[i, 2] - dx) / scale
            y2 = (xy[i, 3] - dy) / scale
            out.append((int(class_ids_all[i]), float(conf[i]), (x1, y1, x2, y2)))
        return out


class OrangeBlobDetector:
    """Colour fallback for the plush pumpkin: COCO has no pumpkin class and
    YOLOv8n misses it at close range even as 'orange'. A bright orange blob
    with a sane aspect ratio is a much stronger signal for this toy."""

    def __init__(self, min_area=300, min_saturation=150, min_value=80,
                 min_cx=0.15, max_cx=0.85, min_cy=0.50, max_cy=0.95):
        self.min_area = int(min_area)
        self.min_cx, self.max_cx = float(min_cx), float(max_cx)
        self.min_cy, self.max_cy = float(min_cy), float(max_cy)
        self.lower = np.array([5, int(min_saturation), int(min_value)], dtype=np.uint8)
        self.upper = np.array([25, 255, 255], dtype=np.uint8)
        self.kernel = np.ones((5, 5), np.uint8)
        self.close = np.ones((9, 9), np.uint8)

    def detect(self, frame, class_ids=None):
        if class_ids is not None and COCO_ORANGE not in class_ids:
            return []
        hsv = cv2.cvtColor(frame, cv2.COLOR_BGR2HSV)
        mask = cv2.inRange(hsv, self.lower, self.upper)
        mask = cv2.morphologyEx(mask, cv2.MORPH_OPEN, self.kernel)
        mask = cv2.morphologyEx(mask, cv2.MORPH_CLOSE, self.close)
        contours, _ = cv2.findContours(mask, cv2.RETR_EXTERNAL, cv2.CHAIN_APPROX_SIMPLE)
        frame_h, frame_w = frame.shape[:2]
        best = None
        best_area = 0.0
        for contour in contours:
            area = cv2.contourArea(contour)
            if area < self.min_area or area <= best_area:
                continue
            x, y, w, h = cv2.boundingRect(contour)
            if h <= 0 or not 0.5 <= w / h <= 2.0:
                continue
            cx, cy = (x + w / 2) / frame_w, (y + h / 2) / frame_h
            # The room has orange furniture at the left edge and on shelves;
            # the duck's floor target lives in the lower-middle of the frame.
            if not (self.min_cx <= cx <= self.max_cx and self.min_cy <= cy <= self.max_cy):
                continue
            best, best_area = (x, y, x + w, y + h), area
        if best is None:
            return []
        return [(COCO_ORANGE, 1.0, best)]
