"""Minimal IoU tracker so the detector can run every N frames.

Deliberately dependency-free: for one or two targets of the same class a
Kalman filter is overkill, and this keeps the container small.
"""
from dataclasses import dataclass, field


@dataclass
class Detection:
    class_id: int
    score: float
    box: tuple            # (x1, y1, x2, y2) in pixels


@dataclass
class Track:
    track_id: int
    class_id: int
    box: tuple
    score: float
    age: int = 0
    hits: int = 1

    @property
    def normalized(self):
        x1, y1, x2, y2 = self.box
        w, h = x2 - x1, y2 - y1
        return ((x1 + x2) / 2, (y1 + y2) / 2, w, h)


def iou(a, b):
    ax1, ay1, ax2, ay2 = a
    bx1, by1, bx2, by2 = b
    ix1, iy1 = max(ax1, bx1), max(ay1, by1)
    ix2, iy2 = min(ax2, bx2), min(ay2, by2)
    iw, ih = max(0.0, ix2 - ix1), max(0.0, iy2 - iy1)
    inter = iw * ih
    if inter <= 0:
        return 0.0
    area_a = max(0.0, ax2 - ax1) * max(0.0, ay2 - ay1)
    area_b = max(0.0, bx2 - bx1) * max(0.0, by2 - by1)
    return inter / (area_a + area_b - inter)


class IouTracker:
    def __init__(self, iou_threshold=0.3, max_age=8, min_hits=2):
        self.iou_threshold = iou_threshold
        self.max_age = max_age
        self.min_hits = min_hits
        self._tracks: list[Track] = []
        self._next_id = 1

    def update(self, detections: list[Detection]) -> list[Track]:
        unmatched = list(detections)
        for track in self._tracks:
            best, best_iou = None, self.iou_threshold
            for det in unmatched:
                if det.class_id != track.class_id:
                    continue
                score = iou(track.box, det.box)
                if score >= best_iou:
                    best, best_iou = det, score
            if best is not None:
                track.box, track.score = best.box, best.score
                track.hits += 1
                track.age = 0
                unmatched.remove(best)
            else:
                track.age += 1

        for det in unmatched:
            self._tracks.append(Track(self._next_id, det.class_id, det.box, det.score))
            self._next_id += 1

        self._tracks = [t for t in self._tracks if t.age <= self.max_age]
        return [t for t in self._tracks if t.hits >= self.min_hits]

    def reset(self):
        self._tracks.clear()
        self._next_id = 1
