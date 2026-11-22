"""Face detection/recognition (OpenCV YuNet + SFace) and local embedding store."""

from __future__ import annotations

import os
import sqlite3
import threading
import time
import uuid

import cv2
import numpy as np

DEFAULT_DET = "models/face_detection_yunet_2023mar.onnx"
DEFAULT_REC = "models/face_recognition_sface_2021dec.onnx"
DEFAULT_THRESHOLD = 0.45  # SFace cosine; require a margin over the runner-up
DEFAULT_MARGIN = 0.06


class FaceEngine:
    def __init__(self, det_path=DEFAULT_DET, rec_path=DEFAULT_REC, min_size=60):
        self.min_size = min_size
        self.detector = None
        self.recognizer = None
        try:
            if not (os.path.exists(det_path) and os.path.exists(rec_path)):
                return
            self.detector = cv2.FaceDetectorYN.create(det_path, "", (320, 320), 0.8, 0.3, 5000)
            self.recognizer = cv2.FaceRecognizerSF.create(rec_path, "")
        except Exception:
            self.detector = self.recognizer = None

    @property
    def available(self):
        return self.detector is not None and self.recognizer is not None

    def embed(self, jpeg: bytes):
        if not self.available or not jpeg:
            return None
        img = cv2.imdecode(np.frombuffer(jpeg, dtype=np.uint8), cv2.IMREAD_COLOR)
        if img is None:
            return None
        h, w = img.shape[:2]
        scale = min(1.0, 480.0 / max(1, w))
        if scale < 1.0:
            img = cv2.resize(img, (int(w * scale), int(h * scale)))
        ih, iw = img.shape[:2]
        self.detector.setInputSize((iw, ih))
        try:
            _, faces = self.detector.detect(img)
        except Exception:
            return None
        if faces is None or len(faces) == 0:
            return None
        face = max(faces, key=lambda f: float(f[2] * f[3]))
        if float(face[2]) < self.min_size or float(face[3]) < self.min_size:
            return None
        try:
            aligned = self.recognizer.alignCrop(img, face)
            vec = self.recognizer.feature(aligned).flatten().astype(np.float32)
        except Exception:
            return None
        norm = float(np.linalg.norm(vec))
        if norm <= 0 or not np.isfinite(norm):
            return None
        return vec / norm


class FaceStore:
    def __init__(self, db_path="data/faces.db"):
        self.db_path = db_path
        self._lock = threading.RLock()
        self._conn = None
        try:
            os.makedirs(os.path.dirname(db_path) or ".", exist_ok=True)
            conn = sqlite3.connect(db_path, check_same_thread=False, timeout=3)
            conn.row_factory = sqlite3.Row
            conn.execute("PRAGMA journal_mode=WAL")
            conn.execute(
                "CREATE TABLE IF NOT EXISTS faces (id TEXT PRIMARY KEY, name TEXT NOT NULL,"
                " embedding BLOB NOT NULL, created_at REAL NOT NULL)"
            )
            conn.commit()
            self._conn = conn
        except Exception:
            self._conn = None

    def add(self, name: str, embedding) -> str:
        name = " ".join(str(name or "").split())[:40]
        if self._conn is None or not name or embedding is None:
            return ""
        fid = uuid.uuid4().hex
        with self._lock:
            self._conn.execute(
                "INSERT INTO faces(id,name,embedding,created_at) VALUES (?,?,?,?)",
                (fid, name, np.asarray(embedding, dtype=np.float32).tobytes(), time.time()),
            )
            self._conn.commit()
        return fid

    def list_people(self) -> list[dict]:
        if self._conn is None:
            return []
        with self._lock:
            rows = self._conn.execute(
                "SELECT name, COUNT(*) AS samples, MAX(created_at) AS updated_at"
                " FROM faces GROUP BY name ORDER BY updated_at DESC"
            ).fetchall()
        return [dict(r) for r in rows]

    def delete(self, name: str) -> int:
        if self._conn is None or not name:
            return 0
        with self._lock:
            cur = self._conn.execute("DELETE FROM faces WHERE name=?", (name,))
            self._conn.commit()
            return cur.rowcount

    def identify(self, embedding, threshold=DEFAULT_THRESHOLD, margin=DEFAULT_MARGIN):
        if self._conn is None or embedding is None:
            return None
        query = np.asarray(embedding, dtype=np.float32)
        with self._lock:
            rows = self._conn.execute("SELECT name, embedding FROM faces").fetchall()
        per_name = {}
        for row in rows:
            vec = np.frombuffer(row["embedding"], dtype=np.float32)
            if vec.size != query.size:
                continue
            per_name[row["name"]] = max(per_name.get(row["name"], 0.0), float(np.dot(query, vec)))
        ranked = sorted(per_name.items(), key=lambda item: item[1], reverse=True)
        if not ranked:
            return None
        best_name, best_score = ranked[0]
        second = ranked[1][1] if len(ranked) > 1 else 0.0
        if best_score >= threshold and (best_score - second) >= margin:
            return {"name": best_name, "score": round(best_score, 3),
                    "second": round(second, 3)}
        return {"name": None, "score": round(best_score, 3), "second": round(second, 3)}


class FaceService:
    def __init__(self, det_path=DEFAULT_DET, rec_path=DEFAULT_REC,
                 db_path="data/faces.db", threshold=DEFAULT_THRESHOLD,
                 margin=DEFAULT_MARGIN):
        self.engine = FaceEngine(det_path, rec_path)
        self.store = FaceStore(db_path)
        self.threshold = threshold
        self.margin = margin

    @property
    def available(self):
        return self.engine.available

    def enroll(self, name, jpeg):
        vec = self.engine.embed(jpeg)
        if vec is None:
            return None
        self.store.add(name, vec)
        return {"name": name, "samples": self._samples(name)}

    def identify(self, jpeg):
        vec = self.engine.embed(jpeg)
        if vec is None:
            return {"name": None, "score": 0.0, "reason": "no_face"}
        hit = self.store.identify(vec, self.threshold, self.margin) or {
            "name": None, "score": 0.0
        }
        print(f"[faces] identify name={hit.get('name')} score={hit.get('score')} "
              f"second={hit.get('second')}", flush=True)
        return hit

    def _samples(self, name):
        for row in self.store.list_people():
            if row["name"] == name:
                return row["samples"]
        return 0
