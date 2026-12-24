"""Preview-only recovery contract. Run from repo root with python -m unittest discover."""
import sys
import unittest
from pathlib import Path
from datetime import date
from unittest.mock import Mock

root = Path(__file__).resolve().parent.parent
sys.path[:0] = [str(root / "browser-host"), str(root / "kyrex-cloud")]
import level6_post as host
import level6_weekly as weekly
import glofox_api as glofox


def poster():
    titles = ["Full Body Strength", "Balance, Core, & Agility", "Cardio Countdown",
              "Ho Ho Ho Holiday Special", "No classes - Merry Christmas!", "Metabolic Meltdown"]
    return dict(marker=host.MARKER, week="2026-12-21", rows=[
        dict(weekday=name, date=f"12.{21+i}", title=titles[i],
             note={3: "8:30 AM - class only", 5: "5 PM - meal packing event"}.get(i, ""))
        for i, name in enumerate(host.WEEKDAYS)])


class VisualWeek(unittest.TestCase):
    def test_disagreeing_dates(self):
        for index in range(6):
            image = poster()
            image["rows"][index]["date"] = "12.31"
            with self.assertRaises(ValueError):
                host._validate_visual_week(image, ())
        with self.assertRaises(ValueError):
            host._validate_visual_week(poster(), ("WEEK OF 12.14.26",))

    def test_visual_read_cannot_send(self):
        week, workouts = host._validate_visual_week(poster(), ())
        result = host._result_error("visual_preview", "review")
        result["level6_weekly"].update(partial_week=week, partial_workouts=workouts)
        read = Mock()
        with self.assertRaises(weekly.VisualPreview) as caught:
            weekly.run_weekly(dispatch=lambda _: (result, None), glofox_read=read)
        read.assert_not_called()
        read.return_value = [dict(date=d, class_name=glofox.SCHEDULED_CLASS_NAME) for d in workouts]
        def preview(day):
            return weekly.preview_glofox_schedule(glofox_read=read, today=day, incomplete_post=caught.exception)
        with self.assertRaises(weekly.Level6Error):
            preview(date(2026, 12, 14))
        lines, count = preview(date(2026, 12, 23))
        self.assertEqual(count, 6)
        self.assertIn("8:30 AM - class only", lines[3])
        self.assertIn("Conflict", lines[4])
        self.assertIn("5 PM - meal packing event", lines[5])
        read.return_value.pop(4)
        self.assertNotIn("Conflict", preview(date(2026, 12, 23))[0][4])

    def test_normal_closure_conflict(self):
        image = poster()
        text = "THE WEEKLY SIX\nWEEK OF 12.21.26\n" + "\n".join(
            f"{r['weekday']} {r['date']} {r['title']}" for r in image["rows"])
        result = dict(status="no_changes", level6_weekly=dict(ocr_text=text))
        read = Mock(side_effect=glofox.PublishedClosureConflict("holiday"))
        args = dict(dispatch=lambda _: (result, None), glofox_read=read, today=date(2026, 12, 23))
        with self.assertRaises(weekly.VisualPreview):
            weekly.run_weekly_preview(**args)
        self.assertEqual(read.call_args.kwargs["closed_dates"], ("2026-12-25",))
        with self.assertRaises(glofox.PublishedClosureConflict):
            weekly.run_weekly(**args)

    def test_reviewable_christmas_draft(self):
        week, titles = host._validate_visual_week(poster(), ())
        source = weekly.RecoveredWeek("review", partial_week=week, partial_workouts=titles)
        rows = [dict(date=day, class_name=glofox.SCHEDULED_CLASS_NAME, event_id=day,
                     trainer_id="1", trainer_name="Coach One")
                for day in titles if day != "2026-12-25"]

        def review():
            return weekly.review_glofox_schedule(glofox_read=lambda *a, **kw: rows,
                                                  today=date(2026, 12, 23), incomplete_post=source)[2]

        draft = review()
        self.assertEqual(len(draft), 6)
        self.assertEqual(draft[3].count("8:30 AM"), 1)
        self.assertIn("8:30 AM only", draft[3])
        self.assertNotIn("trainer:", draft[4])
        self.assertIn("5 PM - meal packing event", draft[5])
        self.assertNotIn("Weekly Six", str(draft))
        for field, value in (("trainer_id", None), ("trainer_name", ""), ("class_name", "Yoga")):
            original = rows[0][field]
            rows[0][field] = value
            self.assertIsNone(review())
            rows[0][field] = original
        rows.append(dict(rows[0], date="2026-12-25"))
        self.assertIsNone(review())
        rows.pop()
        titles["2026-12-26"] = "Metabolic Meltdown · Meal packing event - verify time"
        self.assertIsNone(review())
