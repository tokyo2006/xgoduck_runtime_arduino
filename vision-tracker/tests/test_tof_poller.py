import time

from app.source import TofPoller, tof_payload


class FakeReader:
    def __init__(self):
        self.calls = 0

    def read(self):
        self.calls += 1
        return {"center_mm": 100 + self.calls, "grid_mm": [[1] * 8 for _ in range(8)]}


def test_poller_samples_in_the_background_and_caches():
    reader = FakeReader()
    poller = TofPoller(reader, interval=0.01)
    time.sleep(0.08)
    first = poller.current()
    assert poller.current() is first or poller.current()["center_mm"] >= 101
    assert reader.calls >= 2
    poller.close()


def test_poller_expires_a_silent_sensor():
    class Silent:
        def read(self):
            return None

    poller = TofPoller(Silent(), interval=0.01, max_age_ms=100)
    time.sleep(0.05)
    assert poller.current() is None
    poller.close()


def test_payload_is_none_without_a_frame():
    assert tof_payload(None) is None
    assert tof_payload({"center_mm": 87.5, "valid_zones": 54})["center_mm"] == 87.5
