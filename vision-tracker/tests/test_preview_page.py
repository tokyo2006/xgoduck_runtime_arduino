from app import preview_server, source


def test_page_has_cockpit_sections():
    html = preview_server.PAGE_HTML
    assert "DUCK VISION" in html
    assert "/stream.mjpg" in html
    assert "/status.json" in html
    assert 'id="heat"' in html
    assert 'id="tofCenter"' in html


def test_tof_reader_returns_grid(monkeypatch):
    class Resp:
        def json(self):
            return {
                "state": "ranging",
                "fresh": True,
                "age_ms": 100,
                "center_mm": 520,
                "min_mm": 380,
                "max_mm": 1200,
                "valid_zones": 40,
                "grid_mm": [[500] * 8 for _ in range(8)],
            }

    monkeypatch.setattr(source.requests, "get", lambda *a, **k: Resp())
    r = source.TofReader("http://board/api/tof/status")
    data = r.read()
    assert data and data["valid_zones"] == 40
    assert r.read_mm() == 520.0


def test_page_has_face_section():
    html = preview_server.PAGE_HTML
    assert "人脸识别" in html
    assert "/faces/enroll" in html
    assert "/faces/list" in html
