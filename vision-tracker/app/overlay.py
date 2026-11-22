"""Annotated preview: boxes, locked target, deadband, HUD."""
try:
    import cv2
except ImportError:  # pragma: no cover - preview is optional
    cv2 = None

GREEN = (0, 200, 0)
YELLOW = (0, 220, 255)
GREY = (140, 140, 140)
WHITE = (245, 245, 245)


def draw(frame, tracks, target, command, fps, class_name="target"):
    """Return a copy of *frame* with tracking overlay drawn on it."""
    out = frame.copy()
    h, w = out.shape[:2]

    # deadband band around the centre
    half = int(0.10 * w)
    cv2.rectangle(out, (w // 2 - half, 0), (w // 2 + half, h), GREY, 1)
    cv2.line(out, (w // 2, 0), (w // 2, h), GREY, 1)

    for track in tracks:
        x1, y1, x2, y2 = (int(v) for v in track.box)
        is_target = target is not None and track.track_id == target.track_id
        color = GREEN if is_target else YELLOW
        thickness = 3 if is_target else 1
        cv2.rectangle(out, (x1, y1), (x2, y2), color, thickness)
        label = f"#{track.track_id} {track.score:.2f}"
        if is_target:
            label = f"{class_name} {label}"
        cv2.putText(out, label, (x1, max(14, y1 - 6)),
                    cv2.FONT_HERSHEY_SIMPLEX, 0.5, color, 2 if is_target else 1)

    state = "TRACKING" if target is not None else ("SEARCH" if command.searching else "IDLE")
    hud = [
        f"{state}  {fps:4.1f} fps",
        f"fwd {command.forward:+.2f} m/s  yaw {command.yaw:+.2f} rad/s",
        f"tracks {len(tracks)}",
    ]
    for i, text in enumerate(hud):
        cv2.putText(out, text, (10, 22 + i * 22), cv2.FONT_HERSHEY_SIMPLEX,
                    0.55, WHITE, 2)
        cv2.putText(out, text, (10, 22 + i * 22), cv2.FONT_HERSHEY_SIMPLEX,
                    0.55, (30, 30, 30), 1)
    return out
