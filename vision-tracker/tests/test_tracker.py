from app.tracker import Detection, IouTracker, iou


def test_iou_identity_and_disjoint():
    assert iou((0, 0, 10, 10), (0, 0, 10, 10)) == 1.0
    assert iou((0, 0, 10, 10), (20, 20, 30, 30)) == 0.0


def test_track_keeps_id_while_moving():
    t = IouTracker(min_hits=1)
    first = t.update([Detection(0, 0.9, (10, 10, 60, 60))])
    assert len(first) == 1 and first[0].track_id == 1
    moved = t.update([Detection(0, 0.9, (14, 10, 64, 60))])
    assert len(moved) == 1 and moved[0].track_id == 1


def test_track_expires_after_max_age():
    t = IouTracker(max_age=2, min_hits=1)
    t.update([Detection(0, 0.9, (10, 10, 60, 60))])
    for _ in range(3):
        alive = t.update([])
    assert alive == []


def test_different_classes_do_not_merge():
    t = IouTracker(min_hits=1)
    tracks = t.update([
        Detection(0, 0.9, (10, 10, 60, 60)),
        Detection(32, 0.9, (12, 12, 62, 62)),
    ])
    assert len(tracks) == 2
    assert {tr.class_id for tr in tracks} == {0, 32}


def test_min_hits_filters_single_frame_noise():
    t = IouTracker(min_hits=2)
    assert t.update([Detection(0, 0.9, (0, 0, 10, 10))]) == []
    assert len(t.update([Detection(0, 0.9, (0, 0, 10, 10))])) == 1


def test_normalized_box():
    t = IouTracker(min_hits=1)
    track = t.update([Detection(0, 0.9, (10, 20, 30, 60))])[0]
    cx, cy, w, h = track.normalized
    assert (cx, cy, w, h) == (20, 40, 20, 40)
