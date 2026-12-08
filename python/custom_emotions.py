"""Keyframe + synchronized WAV emotion manager for XGO Duck (standing head/mouth expressions).

Emotions live under ``data/custom_emotions/`` with a ``manifest.json``,
``keyframes/<name>.json``, and ``sounds/<name>.wav``. When the directory or
manifest is absent or empty, zero emotions are loaded and stock behavior is
unchanged.
"""
from __future__ import annotations

import array
from bisect import bisect_right
from dataclasses import dataclass
import hashlib
import json
import math
from pathlib import Path
import re
import sys
import time
from typing import Dict, List, Optional, Tuple
import wave

EMOTION_NAME_RE = re.compile(r'^[a-z0-9_]{1,32}$')
HEAD_AXIS_NAMES = ('neck', 'head_pitch', 'head_yaw', 'head_roll')
VALID_RISKS = ('low', 'medium', 'high')
VALID_END_MODES = ('keep', 'off', 'hold')

HEAD_LIMIT_RAD = 1.0
MOUTH_MAX_LIMIT_DEG = 30.0
MIN_DURATION_S = 0.2
MAX_DURATION_S = 12.0
MAX_WAV_DURATION_S = 12.0
MAX_WAV_BYTES = 4 * 1024 * 1024
MAX_MANIFEST_BYTES = 256 * 1024
MAX_KEYFRAMES_BYTES = 512 * 1024
MIN_HEAD_SCALE = 0.1
MAX_HEAD_SCALE = 1.0
MAX_MOTION_DELAY_MS = 2000
DEFAULT_CODEC_MOTION_DELAY_MS = 500
DEFAULT_OFFLINE_MOTION_DELAY_MS = 80


def default_emotions_dir() -> Path:
    try:
        from app_paths import DATA
        return Path(DATA) / 'custom_emotions'
    except Exception:
        return Path(__file__).resolve().parent.parent / 'data' / 'custom_emotions'


@dataclass(frozen=True)
class EmotionKeyframe:
    t: float
    head: Tuple[float, float, float, float]
    mouth: float  # normalized 0.0 .. 1.0


@dataclass(frozen=True)
class EmotionSpec:
    name: str
    label_zh: str
    label_en: str
    description: str
    tier: int
    risk: str
    duration_s: float
    keyframes_file: str
    sound_files: Tuple[str, ...]
    sound_at_s: float
    zero_axes: Tuple[str, ...]
    axis_signs: Tuple[float, float, float, float]
    head_scale: float
    mouth_max_deg: float
    codec_motion_delay_ms: int
    offline_motion_delay_ms: int
    times: Tuple[float, ...]
    frames: Tuple[EmotionKeyframe, ...]
    uses_mouth: bool
    fingerprint: str
    sit: bool = False
    soften_at_s: Optional[float] = None
    soften_duration_s: float = 1.0
    relax_at_s: Optional[float] = None
    push_knee_deg: float = 0.0
    reinit_at_s: Optional[float] = None
    reinit_ramp_s: float = 2.0
    end_mode: str = 'keep'

    @property
    def has_fall_stages(self) -> bool:
        return self.soften_at_s is not None or self.relax_at_s is not None

    def sample(self, elapsed_s: float) -> Optional[Tuple[List[float], float]]:
        """Linearly interpolate (head_4_rad, mouth_deg) at elapsed_s, or None when finished."""
        if not math.isfinite(elapsed_s):
            return [0.0, 0.0, 0.0, 0.0], 0.0
        if elapsed_s < 0.0:
            # Audio pre-roll lead-in: hold neutral head and closed beak until speaker catches up.
            return [0.0, 0.0, 0.0, 0.0], 0.0
        if elapsed_s >= self.duration_s:
            return None
        frames = self.frames
        times = self.times
        if len(frames) == 1 or elapsed_s <= times[0]:
            f0 = frames[0]
            return self._apply_limits(f0.head, f0.mouth)
        if elapsed_s >= times[-1]:
            fn = frames[-1]
            return self._apply_limits(fn.head, fn.mouth)
        idx = bisect_right(times, elapsed_s)
        a = frames[idx - 1]
        b = frames[idx]
        span = b.t - a.t
        u = 0.0 if span <= 1e-9 else (elapsed_s - a.t) / span
        raw_head = (
            a.head[0] + (b.head[0] - a.head[0]) * u,
            a.head[1] + (b.head[1] - a.head[1]) * u,
            a.head[2] + (b.head[2] - a.head[2]) * u,
            a.head[3] + (b.head[3] - a.head[3]) * u,
        )
        raw_mouth = a.mouth + (b.mouth - a.mouth) * u
        return self._apply_limits(raw_head, raw_mouth)

    def _apply_limits(
        self, raw_head: Tuple[float, float, float, float], raw_mouth: float
    ) -> Tuple[List[float], float]:
        head_out = []
        for idx in range(4):
            val = raw_head[idx] * self.axis_signs[idx] * self.head_scale
            head_out.append(max(-HEAD_LIMIT_RAD, min(HEAD_LIMIT_RAD, float(val))))
        mouth_norm = max(0.0, min(1.0, float(raw_mouth)))
        mouth_deg = max(0.0, min(MOUTH_MAX_LIMIT_DEG, mouth_norm * self.mouth_max_deg))
        return head_out, mouth_deg

    def metadata(self) -> dict:
        return {
            'name': self.name,
            'label_zh': self.label_zh,
            'label_en': self.label_en,
            'description': self.description,
            'tier': self.tier,
            'risk': self.risk,
            'duration_s': round(self.duration_s, 3),
            'keyframes': self.keyframes_file,
            'sounds': list(self.sound_files),
            'sound_at_s': round(self.sound_at_s, 3),
            'zero_axes': list(self.zero_axes),
            'head_scale': round(self.head_scale, 3),
            'mouth_max_deg': round(self.mouth_max_deg, 2),
            'uses_mouth': self.uses_mouth,
            'sit': self.sit,
            'has_fall_stages': self.has_fall_stages,
            'soften_at_s': None if self.soften_at_s is None else round(self.soften_at_s, 3),
            'soften_duration_s': round(self.soften_duration_s, 3),
            'relax_at_s': None if self.relax_at_s is None else round(self.relax_at_s, 3),
            'push_knee_deg': self.push_knee_deg,
            'reinit_at_s': None if self.reinit_at_s is None else round(self.reinit_at_s, 3),
            'reinit_ramp_s': round(self.reinit_ramp_s, 3),
            'end_mode': self.end_mode,
            'codec_motion_delay_ms': self.codec_motion_delay_ms,
            'offline_motion_delay_ms': self.offline_motion_delay_ms,
            'fingerprint': self.fingerprint,
        }


def _finite_float(val, field_name: str) -> float:
    if isinstance(val, bool) or not isinstance(val, (int, float)):
        raise ValueError(f'{field_name} must be a finite number')
    try:
        out = float(val)
    except OverflowError as exc:
        raise ValueError(f'{field_name} is out of float range') from exc
    if not math.isfinite(out):
        raise ValueError(f'{field_name} must be finite')
    return out


def _parse_delay_ms(val, field_name: str, default: int) -> int:
    if val is None:
        return default
    if isinstance(val, bool) or not isinstance(val, int):
        raise ValueError(f'{field_name} must be an integer in [0, {MAX_MOTION_DELAY_MS}]')
    if not 0 <= val <= MAX_MOTION_DELAY_MS:
        raise ValueError(f'{field_name} must be within [0, {MAX_MOTION_DELAY_MS}]')
    return int(val)


def _safe_relative_path(emotions_dir: Path, raw: object, field_name: str, expected_suffix: str) -> Tuple[str, Path]:
    if not isinstance(raw, str) or not raw.strip():
        raise ValueError(f'{field_name} must be a non-empty relative path')
    if '\\' in raw:
        raise ValueError(f'{field_name} must use forward slashes')
    rel = Path(raw.strip())
    if rel.is_absolute() or '..' in rel.parts:
        raise ValueError(f'{field_name} must stay inside custom_emotions/')
    base = emotions_dir.resolve()
    full = (base / rel).resolve()
    try:
        rel_resolved = full.relative_to(base)
    except ValueError as exc:
        raise ValueError(f'{field_name} escapes custom_emotions/') from exc
    if full.suffix.lower() != expected_suffix:
        raise ValueError(f'{field_name} must be a {expected_suffix} file')
    if not full.is_file():
        raise ValueError(f'{field_name} file not found: {rel_resolved.as_posix()}')
    return rel_resolved.as_posix(), full


def resolve_emotion_wav_path(emotions_dir: Path, rel_path: str) -> Path:
    """Resolve and validate a relative WAV path strictly inside custom_emotions/."""
    _, full = _safe_relative_path(Path(emotions_dir), rel_path, 'sound', '.wav')
    return full


def load_wav_pcm16_mono(path: Path, *, max_duration_s: float = MAX_WAV_DURATION_S) -> Tuple[bytes, int, float]:
    """Read a bounded 16-bit PCM WAV file into mono little-endian bytes."""
    p = Path(path)
    size = p.stat().st_size
    if size <= 44 or size > MAX_WAV_BYTES:
        raise ValueError(f'WAV size out of bounds: {p.name}')
    with wave.open(str(p), 'rb') as wf:
        channels = wf.getnchannels()
        sampwidth = wf.getsampwidth()
        sample_rate = wf.getframerate()
        nframes = wf.getnframes()
        comptype = wf.getcomptype()
        if comptype != 'NONE':
            raise ValueError(f'compressed WAV unsupported: {p.name}')
        if sampwidth != 2:
            raise ValueError(f'only 16-bit PCM WAV supported: {p.name}')
        if channels not in (1, 2):
            raise ValueError(f'only mono/stereo WAV supported: {p.name}')
        if sample_rate not in (8000, 16000, 22050, 24000, 32000, 44100, 48000):
            raise ValueError(f'unsupported WAV sample rate {sample_rate}: {p.name}')
        duration_s = nframes / float(sample_rate)
        if not 0.0 < duration_s <= max_duration_s:
            raise ValueError(f'WAV duration {duration_s:.2f}s out of bounds: {p.name}')
        raw = wf.readframes(nframes)
    expected_bytes = nframes * channels * 2
    if len(raw) != expected_bytes:
        raise ValueError(f'truncated WAV frames: {p.name}')
    if channels == 1:
        return raw, sample_rate, duration_s
    samples = array.array('h')
    samples.frombytes(raw)
    if sys.byteorder != 'little':
        samples.byteswap()
    mono = array.array('h', ((samples[i] + samples[i + 1]) // 2 for i in range(0, len(samples), 2)))
    if sys.byteorder != 'little':
        mono.byteswap()
    return mono.tobytes(), sample_rate, duration_s


def _parse_axis_signs(raw, default: Tuple[float, float, float, float]) -> Tuple[float, float, float, float]:
    if raw is None:
        return default
    if not isinstance(raw, list) or len(raw) != 4:
        raise ValueError('axis_signs must be a 4-element list of 1 or -1')
    out = []
    for item in raw:
        v = _finite_float(item, 'axis_signs')
        if v not in (-1.0, 1.0):
            raise ValueError('axis_signs values must be 1 or -1')
        out.append(v)
    return (out[0], out[1], out[2], out[3])


def _parse_zero_axes(raw) -> Tuple[str, ...]:
    if raw is None:
        return ()
    if not isinstance(raw, list):
        raise ValueError('zero_axes must be a list of head axis names')
    seen = []
    for item in raw:
        if not isinstance(item, str) or item not in HEAD_AXIS_NAMES:
            raise ValueError(f'zero_axes entry must be one of {HEAD_AXIS_NAMES}')
        if item not in seen:
            seen.append(item)
    return tuple(seen)


def _read_bounded_json(path: Path, max_bytes: int, label: str):
    size = path.stat().st_size
    if size > max_bytes:
        raise ValueError(f'{label} exceeds {max_bytes} bytes')
    text = path.read_text(encoding='utf-8')
    try:
        return json.loads(text)
    except RecursionError as exc:
        raise ValueError(f'{label} exceeds JSON nesting depth limit') from exc


def _load_keyframes(path: Path, zero_axes: Tuple[str, ...]) -> Tuple[Tuple[float, ...], Tuple[EmotionKeyframe, ...]]:
    try:
        payload = _read_bounded_json(path, MAX_KEYFRAMES_BYTES, path.name)
    except (OSError, UnicodeDecodeError, json.JSONDecodeError, ValueError) as exc:
        raise ValueError(f'invalid keyframes JSON ({path.name}): {exc}') from exc
    if not isinstance(payload, dict) or not isinstance(payload.get('keyframes'), list):
        raise ValueError(f'keyframes JSON must contain a keyframes list ({path.name})')
    raw_frames = payload['keyframes']
    if not raw_frames or len(raw_frames) > 2000:
        raise ValueError(f'keyframes count out of bounds ({path.name})')
    zero_set = set(zero_axes)
    frames: List[EmotionKeyframe] = []
    prev_t = -1.0
    for idx, item in enumerate(raw_frames):
        if not isinstance(item, dict):
            raise ValueError(f'keyframe[{idx}] must be an object')
        t = _finite_float(item.get('t'), f'keyframes[{idx}].t')
        if t < 0.0 or t <= prev_t:
            raise ValueError(f'keyframes[{idx}].t must be strictly increasing and >= 0')
        prev_t = t
        head_vals = []
        for axis in HEAD_AXIS_NAMES:
            if axis in zero_set or item.get(axis) is None:
                v = 0.0
            else:
                v = _finite_float(item[axis], f'keyframes[{idx}].{axis}')
                if abs(v) > 3.1416:
                    raise ValueError(f'keyframes[{idx}].{axis} exceeds ±pi rad')
            head_vals.append(v)
        mouth_raw = item.get('mouth', 0.0)
        mouth = 0.0 if mouth_raw is None else _finite_float(mouth_raw, f'keyframes[{idx}].mouth')
        if not -0.05 <= mouth <= 1.05:
            raise ValueError(f'keyframes[{idx}].mouth must be within [0, 1]')
        frames.append(EmotionKeyframe(
            t=t,
            head=(head_vals[0], head_vals[1], head_vals[2], head_vals[3]),
            mouth=max(0.0, min(1.0, mouth)),
        ))
    times = tuple(f.t for f in frames)
    return times, tuple(frames)


def _emotion_fingerprint(
    kf_path: Path, sound_paths: List[Path], *, duration_s: float, sound_at_s: float,
    zero_axes: Tuple[str, ...], axis_signs: Tuple[float, float, float, float],
    head_scale: float, mouth_max_deg: float, codec_delay_ms: int, offline_delay_ms: int,
    sit: bool = False, soften_at_s: Optional[float] = None, soften_duration_s: float = 1.0,
    relax_at_s: Optional[float] = None, reinit_at_s: Optional[float] = None,
    reinit_ramp_s: float = 2.0, end_mode: str = 'keep', push_knee_deg: float = 0.0,
) -> str:
    h = hashlib.sha256()
    h.update(kf_path.read_bytes())
    for sp in sound_paths:
        h.update(f'|{sp.name}:'.encode())
        h.update(sp.read_bytes())
    h.update(
        f'|{duration_s}|{sound_at_s}|{zero_axes}|{axis_signs}|'
        f'{head_scale}|{mouth_max_deg}|{codec_delay_ms}|{offline_delay_ms}|{sit}|'
        f'{soften_at_s}|{soften_duration_s}|{relax_at_s}|{reinit_at_s}|{reinit_ramp_s}|{end_mode}'.encode()
    )
    if push_knee_deg:
        h.update(f'|push_knee_deg={push_knee_deg}'.encode())
    return h.hexdigest()[:16]


def read_emotion_specs(emotions_dir: Optional[Path] = None) -> Tuple[Dict[str, EmotionSpec], Dict[str, str]]:
    """Read and validate custom_emotions/manifest.json along with keyframes & WAV headers."""
    root = Path(emotions_dir) if emotions_dir is not None else default_emotions_dir()
    if not root.exists():
        return {}, {}
    manifest_raw = root / 'manifest.json'
    if not manifest_raw.exists() and not manifest_raw.is_symlink():
        return {}, {}
    try:
        _, manifest_path = _safe_relative_path(root, 'manifest.json', 'manifest', '.json')
        raw = _read_bounded_json(manifest_path, MAX_MANIFEST_BYTES, 'manifest.json')
    except (OSError, UnicodeDecodeError, json.JSONDecodeError, ValueError) as exc:
        return {}, {'_manifest': f'failed to read manifest.json: {exc}'}
    if not isinstance(raw, dict):
        return {}, {'_manifest': 'manifest.json must be a JSON object'}
    if not raw:
        return {}, {}

    defaults_raw = raw.get('defaults') or {}
    if not isinstance(defaults_raw, dict):
        return {}, {'_manifest': 'defaults must be a JSON object'}
    try:
        default_signs = _parse_axis_signs(defaults_raw.get('axis_signs'), (1.0, 1.0, 1.0, 1.0))
        default_scale = _finite_float(defaults_raw.get('head_scale', 1.0), 'defaults.head_scale')
        if not MIN_HEAD_SCALE <= default_scale <= MAX_HEAD_SCALE:
            raise ValueError(f'defaults.head_scale must be within [{MIN_HEAD_SCALE}, {MAX_HEAD_SCALE}]')
        default_mouth_max = _finite_float(defaults_raw.get('mouth_max_deg', MOUTH_MAX_LIMIT_DEG), 'defaults.mouth_max_deg')
        if not 0.0 <= default_mouth_max <= MOUTH_MAX_LIMIT_DEG:
            raise ValueError(f'defaults.mouth_max_deg must be within [0, {MOUTH_MAX_LIMIT_DEG}]')
        default_codec_delay = _parse_delay_ms(
            defaults_raw.get('codec_motion_delay_ms'), 'defaults.codec_motion_delay_ms', DEFAULT_CODEC_MOTION_DELAY_MS
        )
        default_offline_delay = _parse_delay_ms(
            defaults_raw.get('offline_motion_delay_ms'), 'defaults.offline_motion_delay_ms', DEFAULT_OFFLINE_MOTION_DELAY_MS
        )
    except ValueError as exc:
        return {}, {'_manifest': str(exc)}

    emotions_raw = raw.get('emotions')
    if emotions_raw is None:
        return {}, {}
    if not isinstance(emotions_raw, dict):
        return {}, {'_manifest': 'emotions must be a JSON object'}

    specs: Dict[str, EmotionSpec] = {}
    errors: Dict[str, str] = {}
    for name, entry in emotions_raw.items():
        try:
            if not isinstance(name, str) or not EMOTION_NAME_RE.fullmatch(name):
                raise ValueError('emotion name must match ^[a-z0-9_]{1,32}$')
            if not isinstance(entry, dict):
                raise ValueError('emotion entry must be a JSON object')
            if entry.get('enabled', True) is False:
                continue
            if not isinstance(entry.get('enabled', True), bool):
                raise ValueError('enabled must be a boolean')

            label_zh = str(entry.get('label_zh') or name).strip() or name
            label_en = str(entry.get('label_en') or name).strip() or name
            description = str(entry.get('description') or '').strip()
            tier = entry.get('tier', 1)
            if isinstance(tier, bool) or not isinstance(tier, int) or tier not in (1, 2, 3, 4):
                raise ValueError('tier must be 1, 2, 3, or 4')
            risk = str(entry.get('risk') or 'low').strip().lower()
            if risk not in VALID_RISKS:
                raise ValueError(f'risk must be one of {VALID_RISKS}')
            raw_sit = entry.get('sit', False)
            if not isinstance(raw_sit, bool):
                raise ValueError('sit must be a JSON boolean (true/false)')
            sit = raw_sit

            zero_axes = _parse_zero_axes(entry.get('zero_axes'))
            axis_signs = _parse_axis_signs(entry.get('axis_signs'), default_signs)
            head_scale = _finite_float(entry.get('head_scale', default_scale), 'head_scale')
            if not MIN_HEAD_SCALE <= head_scale <= MAX_HEAD_SCALE:
                raise ValueError(f'head_scale must be within [{MIN_HEAD_SCALE}, {MAX_HEAD_SCALE}]')
            mouth_max_deg = _finite_float(entry.get('mouth_max_deg', default_mouth_max), 'mouth_max_deg')
            if not 0.0 <= mouth_max_deg <= MOUTH_MAX_LIMIT_DEG:
                raise ValueError(f'mouth_max_deg must be within [0, {MOUTH_MAX_LIMIT_DEG}]')
            codec_delay_ms = _parse_delay_ms(
                entry.get('codec_motion_delay_ms'), 'codec_motion_delay_ms', default_codec_delay
            )
            offline_delay_ms = _parse_delay_ms(
                entry.get('offline_motion_delay_ms'), 'offline_motion_delay_ms', default_offline_delay
            )

            kf_rel, kf_full = _safe_relative_path(root, entry.get('keyframes'), 'keyframes', '.json')
            times, frames = _load_keyframes(kf_full, zero_axes)

            raw_dur = entry.get('duration_s')
            duration_s = (times[-1] + 0.1) if raw_dur is None else _finite_float(raw_dur, 'duration_s')
            if not MIN_DURATION_S <= duration_s <= MAX_DURATION_S:
                raise ValueError(f'duration_s must be within [{MIN_DURATION_S}, {MAX_DURATION_S}]')
            if duration_s + 1e-6 < times[-1]:
                raise ValueError(f'duration_s ({duration_s:.2f}s) must be >= last keyframe time ({times[-1]:.2f}s)')

            soften_at_s = None if entry.get('soften_at_s') is None else _finite_float(entry.get('soften_at_s'), 'soften_at_s')
            soften_duration_s = _finite_float(entry.get('soften_duration_s', 1.0), 'soften_duration_s')
            relax_at_s = None if entry.get('relax_at_s') is None else _finite_float(entry.get('relax_at_s'), 'relax_at_s')
            push_knee_deg = _finite_float(entry.get('push_knee_deg', 0.0), 'push_knee_deg')
            reinit_at_s = None if entry.get('reinit_at_s') is None else _finite_float(entry.get('reinit_at_s'), 'reinit_at_s')
            reinit_ramp_s = _finite_float(entry.get('reinit_ramp_s', 2.0), 'reinit_ramp_s')
            end_mode = str(entry.get('end_mode') or 'keep').strip().lower()
            if end_mode not in VALID_END_MODES:
                raise ValueError(f'end_mode must be one of {VALID_END_MODES}')
            if soften_at_s is not None:
                if not sit:
                    raise ValueError('soften_at_s requires sit=true')
                if not 0.1 <= soften_duration_s <= 5.0:
                    raise ValueError('soften_duration_s must be within [0.1, 5.0]')
                if not 0.0 < soften_at_s < duration_s:
                    raise ValueError('soften_at_s must be within (0, duration_s)')
                if relax_at_s is None:
                    relax_at_s = soften_at_s + soften_duration_s
                elif relax_at_s + 1e-6 < soften_at_s + soften_duration_s:
                    raise ValueError('relax_at_s must be >= soften_at_s + soften_duration_s')
            if relax_at_s is not None:
                if not sit:
                    raise ValueError('relax_at_s requires sit=true')
                if not 0.0 < relax_at_s < duration_s:
                    raise ValueError('relax_at_s must be within (0, duration_s)')
            if not 0.0 <= push_knee_deg <= 45.0:
                raise ValueError('push_knee_deg must be within [0, 45]')
            if push_knee_deg and (relax_at_s is None or relax_at_s < 1.0):
                raise ValueError('push_knee_deg requires relax_at_s >= 1.0')
            if reinit_at_s is not None:
                if relax_at_s is None:
                    raise ValueError('reinit_at_s requires relax_at_s')
                if not 0.2 <= reinit_ramp_s <= 5.0:
                    raise ValueError('reinit_ramp_s must be within [0.2, 5.0]')
                if not (relax_at_s + 0.2 <= reinit_at_s < duration_s):
                    raise ValueError('reinit_at_s must be within [relax_at_s + 0.2, duration_s)')
            if end_mode == 'hold' and reinit_at_s is None:
                raise ValueError('end_mode="hold" requires reinit_at_s')
            if end_mode == 'off' and relax_at_s is None:
                raise ValueError('end_mode="off" requires relax_at_s')

            sound_at_s = _finite_float(entry.get('sound_at_s', 0.0), 'sound_at_s')
            raw_sounds = entry.get('sounds', [])
            if not isinstance(raw_sounds, list):
                raise ValueError('sounds must be a list of relative .wav paths')
            if raw_sounds:
                if not 0.0 <= sound_at_s < duration_s:
                    raise ValueError('sound_at_s must be within [0, duration_s)')
            elif not 0.0 <= sound_at_s <= duration_s:
                raise ValueError('sound_at_s must be within [0, duration_s]')

            sound_rels: List[str] = []
            sound_paths: List[Path] = []
            for idx, item in enumerate(raw_sounds):
                s_rel, s_full = _safe_relative_path(root, item, f'sounds[{idx}]', '.wav')
                load_wav_pcm16_mono(s_full)  # validate header & bounds up front
                sound_rels.append(s_rel)
                sound_paths.append(s_full)

            uses_mouth = bool(mouth_max_deg > 0.0 and any(f.mouth > 1e-4 for f in frames))
            fp = _emotion_fingerprint(
                kf_full, sound_paths, duration_s=duration_s, sound_at_s=sound_at_s,
                zero_axes=zero_axes, axis_signs=axis_signs,
                head_scale=head_scale, mouth_max_deg=mouth_max_deg,
                codec_delay_ms=codec_delay_ms, offline_delay_ms=offline_delay_ms,
                sit=sit, soften_at_s=soften_at_s, soften_duration_s=soften_duration_s,
                relax_at_s=relax_at_s, reinit_at_s=reinit_at_s,
                reinit_ramp_s=reinit_ramp_s, end_mode=end_mode, push_knee_deg=push_knee_deg,
            )
            specs[name] = EmotionSpec(
                name=name,
                label_zh=label_zh,
                label_en=label_en,
                description=description,
                tier=tier,
                risk=risk,
                duration_s=duration_s,
                keyframes_file=kf_rel,
                sound_files=tuple(sound_rels),
                sound_at_s=sound_at_s,
                zero_axes=zero_axes,
                axis_signs=axis_signs,
                head_scale=head_scale,
                mouth_max_deg=mouth_max_deg,
                codec_motion_delay_ms=codec_delay_ms,
                offline_motion_delay_ms=offline_delay_ms,
                times=times,
                frames=frames,
                uses_mouth=uses_mouth,
                fingerprint=fp,
                sit=sit,
                soften_at_s=soften_at_s,
                soften_duration_s=soften_duration_s,
                relax_at_s=relax_at_s,
                push_knee_deg=push_knee_deg,
                reinit_at_s=reinit_at_s,
                reinit_ramp_s=reinit_ramp_s,
                end_mode=end_mode,
            )
        except Exception as exc:
            errors[str(name)] = str(exc)
    return specs, errors


class CustomEmotionManager:
    """Loads, validates, and manages standing head+mouth+WAV emotions."""

    def __init__(self, emotions_dir: Optional[Path] = None):
        self.emotions_dir = Path(emotions_dir) if emotions_dir is not None else default_emotions_dir()
        self.specs: Dict[str, EmotionSpec] = {}
        self.errors: Dict[str, str] = {}
        self.version: int = 0
        self._sound_cursor: Dict[str, int] = {}

    def build_candidate(self) -> Tuple[Dict[str, EmotionSpec], Dict[str, str]]:
        return read_emotion_specs(self.emotions_dir)

    def publish(self, specs: Dict[str, EmotionSpec], errors: Dict[str, str]) -> None:
        self.specs = dict(specs)
        self.errors = dict(errors)
        self.version += 1
        self._sound_cursor = {
            name: self._sound_cursor.get(name, 0) % len(spec.sound_files)
            for name, spec in self.specs.items() if spec.sound_files
        }
        if self.specs:
            print(f'[custom-emotions] Loaded {len(self.specs)} emotion(s): {", ".join(self.specs)}', flush=True)
        for name, msg in self.errors.items():
            print(f'[custom-emotions] Error for {name}: {msg}', flush=True)

    def load_all(self) -> dict:
        specs, errors = self.build_candidate()
        self.publish(specs, errors)
        return self.summary()

    def get(self, name: str) -> EmotionSpec:
        if not isinstance(name, str) or name not in self.specs:
            raise ValueError(f'unknown custom emotion: {name}')
        return self.specs[name]

    def pick_sound(self, spec: EmotionSpec) -> Optional[str]:
        if not spec.sound_files:
            return None
        idx = self._sound_cursor.get(spec.name, 0) % len(spec.sound_files)
        self._sound_cursor[spec.name] = (idx + 1) % len(spec.sound_files)
        return spec.sound_files[idx]

    def list_metadata(self) -> List[dict]:
        return [spec.metadata() for spec in self.specs.values()]

    def summary(self) -> dict:
        return {
            'emotions': self.list_metadata(),
            'errors': dict(self.errors),
            'registry_version': self.version,
        }

    def active_status(self, active: Optional[dict], now: Optional[float] = None) -> dict:
        if not active:
            return {'active': False, 'name': None}
        cur_now = time.monotonic() if now is None else float(now)
        spec: EmotionSpec = active['spec']
        motion_start = active.get('motion_start_at')
        if motion_start is None:
            elapsed = 0.0
            remaining = spec.duration_s
        else:
            elapsed = max(0.0, cur_now - float(motion_start))
            remaining = max(0.0, (float(motion_start) + spec.duration_s) - cur_now)
        return {
            'active': True,
            'name': spec.name,
            'instance_id': active.get('instance_id'),
            'label_zh': spec.label_zh,
            'label_en': spec.label_en,
            'duration_s': round(spec.duration_s, 3),
            'elapsed_s': round(elapsed, 3),
            'remaining_s': round(remaining, 3),
            'sound': active.get('sound'),
            'silent': bool(active.get('silent')),
            'audio_mode': active.get('audio_mode'),
            'stage': active.get('stage'),
            'fingerprint': spec.fingerprint,
        }
