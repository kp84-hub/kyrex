import sys
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import Mock

from PIL import Image

sys.path.insert(0, str(Path(__file__).resolve().parent))
import kbot_ui as ui
from kbot_watch import Watch, changed


def test_watch_small_control_and_noise():
    frame = Image.new('RGB', (800, 540))
    turn = Mock()
    watch = Watch((1, 2, 3), turn, frame)
    frame.paste('white', (0, 0, 7, 9))
    watch.record(frame)
    assert watch.previous is None
    frame.paste('white', (0, 0, 8, 8))
    watch.record(frame)
    assert watch.previous.getbbox() is None
    watch.record(frame)
    turn.update.assert_called_once_with(None, watch_state='changed')
    turn.advice.assert_not_called()
    watch.close()
    watch.record(frame)
    assert watch.latest is watch.previous is None


def test_watch_preserves_existing_thresholds():
    a = Image.new('RGB', (800, 540))
    b = a.copy()
    b.paste((48, 48, 48), (0, 0, 35, 10))
    assert changed(a, b)
    assert changed(a, Image.new('RGB', a.size, (1, 1, 1)))
    assert changed(a, a.crop((0, 0, 100, 100)))
    assert not changed(a, a.copy())


def test_markers_avoid_controls_and_other_numbers(monkeypatch):
    boxes = [(10, 30, 26, 46), (28, 30, 44, 46), (10, 12, 26, 28)]
    original = ui.marker
    used = []
    def record(box, width, size, choices, prior):
        tag = original(box, 24, size, choices, prior)
        x, y, r, b = tag
        assert 0 <= x < r <= 120 and 0 <= y < b <= 100
        for l, t, right, bottom in boxes + used:
            assert x >= right or y >= bottom or r <= l or b <= t
        used.append(tag)
        return tag

    monkeypatch.setattr(ui, 'marker', record)
    crop = SimpleNamespace(image=Image.new('RGB', (120, 100)), origin=(0, 0))
    assert ui.scene(crop, boxes)[1] == boxes
    assert len(used) == 3


def test_scene_preserves_scaled_negative_monitor_targets():
    crop = SimpleNamespace(image=Image.new('RGB', (3200, 1200)), origin=(-3200, 0))
    raw, boxes = ui.scene(crop, [(-3200, 0, -3160, 40), (-80, 1160, 0, 1200)])
    assert boxes == [(0, 0, 20, 20), (1560, 580, 1600, 600)]
    assert raw and crop.image.getbbox() is None
