from app.controller import Command, Limits, Servo


def test_centered_far_target_walks_forward():
    s = Servo()
    cmd = s.step((0.5, 0.5, 0.1, 0.10), tof_mm=2000, dt=0.1)
    assert cmd.yaw == 0.0
    assert cmd.forward > 0


def test_target_on_the_right_turns_right():
    s = Servo()
    cmd = s.step((0.80, 0.5, 0.1, 0.30), tof_mm=2000, dt=0.1)
    assert cmd.yaw < 0          # negative yaw = turn right on the board


def test_deadband_suppresses_small_offsets():
    s = Servo(Limits(yaw_deadband=0.10))
    cmd = s.step((0.55, 0.5, 0.1, 0.30), tof_mm=2000, dt=0.1)
    assert cmd.yaw == 0.0


def test_large_box_backs_off():
    s = Servo()
    cmd = s.step((0.5, 0.5, 0.5, 0.70), tof_mm=2000, dt=0.1)
    assert cmd.forward < 0


def test_tof_blocks_forward_motion():
    s = Servo(Limits(min_tof_mm=350, stop_tof_mm=250, max_forward_delta=1.0))
    cmd = s.step((0.5, 0.5, 0.1, 0.10), tof_mm=300, dt=0.1)
    assert cmd.forward == 0


def test_tof_close_range_reverses():
    s = Servo(Limits(min_tof_mm=350, stop_tof_mm=250, max_forward_delta=1.0))
    cmd = s.step((0.5, 0.5, 0.1, 0.10), tof_mm=200, dt=0.1)
    assert cmd.forward < 0


def test_lost_target_searches_after_grace():
    s = Servo(Limits(lost_grace_s=1.0))
    first = s.step(None, None, 0.4)
    assert not first.searching and first.yaw == 0.0
    s.step(None, None, 0.4)
    third = s.step(None, None, 0.4)
    assert third.searching and third.yaw > 0


def test_forward_speed_is_slewed():
    s = Servo(Limits(forward_speed=0.10, max_forward_delta=0.02))
    cmd = s.step((0.5, 0.5, 0.1, 0.10), tof_mm=5000, dt=0.1)
    assert cmd.forward <= 0.02 + 1e-9
    cmd = s.step((0.5, 0.5, 0.1, 0.10), tof_mm=5000, dt=0.1)
    assert cmd.forward <= 0.04 + 1e-9


def test_regaining_target_clears_search_mode():
    s = Servo(Limits(lost_grace_s=0.5))
    for _ in range(4):
        s.step(None, None, 0.3)
    cmd = s.step((0.5, 0.5, 0.1, 0.3), tof_mm=2000, dt=0.1)
    assert not cmd.searching
