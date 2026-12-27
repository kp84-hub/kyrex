#!/usr/bin/env python3
"""Focused tests for the Browser Host Level 6 weekly operation.

Covers, against the REAL production code (no browser, no network):

  1. final-page identity validation — Facebook origin AND Level 6 page, with
     login/consent/other-origin/non-https rejected;
  2. the local OCR SUBPROCESS boundary — a real ``subprocess`` invocation
     against stub executables: success, non-zero exit, oversize output
     (truncated), hard timeout (child killed, bounded), and a missing engine;
  3. OCR-driven candidate discovery — the marker lives ONLY in the post image,
     so listing is CONTENT-BLIND: it never reads caption/DOM text and never
     requires the marker there. Newest-first: for each candidate the operation
     captures it, OCRs locally, and selects the FIRST/NEWEST well-formed
     Weekly Six. Bounded candidate count + bounded scrolling are enforced;
  4. malformed/ambiguous NEWER posts are refused — the operation never silently
     falls through to an older valid post;
  5. cleanup — every candidate PNG is deleted on success AND on every failure;
  6. the response contract — structured OCR text + post metadata only; no PNG
     bytes, no PNG path, no ``browser_artifacts``, no ``final_response`` text;
  7. explicit, DISTINCT failure codes — no_candidate, ambiguous,
     malformed_newest, ordering_untrusted, page_identity, capture_failed, the
     ``ocr_*`` set, and per-operation denials that stop before any later
     operation is announced;
  8. the real ``PlaywrightDriver.capture_level6_candidate`` prefers the largest
     visible post IMAGE and falls back to the article element.

Run: python3 test_level6_post.py
"""
import json
import os
import sys
import tempfile
import time
from pathlib import Path

HERE = Path(__file__).resolve().parent
REPO = HERE.parent
for _p in (str(HERE), str(REPO / "kyrex-cloud")):
    if _p not in sys.path:
        sys.path.insert(0, _p)

import browser_operator as bo  # noqa: E402 — production operator/constants
import level6_post as l6  # noqa: E402 — the host operation under test

failures = []


def check(name, cond, detail=""):
    if cond:
        print(f"  PASS  {name}")
    else:
        print(f"  FAIL  {name} {detail}")
        failures.append(name)


def expect_code(name, fn, code, *args, **kwargs):
    """Expect a Level6OcrError carrying *code*."""
    try:
        fn(*args, **kwargs)
    except l6.Level6OcrError as exc:
        check(name, exc.code == code, f"code={exc.code!r} expected {code!r}")
        return
    except Exception as exc:  # noqa: BLE001
        check(name, False, f"wrong error {type(exc).__name__}: {exc}")
        return
    check(name, False, "expected Level6OcrError, none raised")


PAGE = bo.LEVEL6_PAGE_URL
MARKER = bo.LEVEL6_POST_MARKER

#: A realistic, well-formed Weekly Six post as the OCR of its IMAGE would read.
VALID_OCR = "\n".join([
    "Level 6 Training",
    "THE WEEKLY SIX",
    "WEEK OF 09.21.26",
    "MONDAY 09.21 Back Squat",
    "TUESDAY 09.22 Front Squat",
    "WEDNESDAY 09.23 Deadlift",
    "THURSDAY 09.24 Bench Press",
    "FRIDAY 09.25 Clean & Jerk",
    "SATURDAY 09.26 Snatch",
])

#: The marker present but a malformed week (only five dated rows).
MALFORMED_OCR = "\n".join([
    "THE WEEKLY SIX",
    "WEEK OF 09.21.26",
    "MONDAY 09.21 Back Squat",
    "TUESDAY 09.22 Front Squat",
    "WEDNESDAY 09.23 Deadlift",
    "THURSDAY 09.24 Bench Press",
    "FRIDAY 09.25 Clean & Jerk",
])

#: The marker present but the marker twice (content from >1 post): ambiguous.
AMBIGUOUS_OCR = VALID_OCR + "\nTHE WEEKLY SIX"

#: A perfectly ordinary non-Weekly-Six post caption.
ORDINARY_OCR = "Level 6 Training\nNew class times posted, see you on the floor!"

CAND0 = {"index": 0, "permalink": "https://www.facebook.com/level6training/posts/1"}
CAND1 = {"index": 1, "permalink": "https://www.facebook.com/level6training/posts/2"}
CAND2 = {"index": 2, "permalink": "https://www.facebook.com/level6training/posts/3"}


# ══ 1. final-page identity ════════════════════════════════════════════

print("\nTest 1: final Facebook origin + Level 6 page identity")

# The pinned page is now the Level 6 PHOTOS tab (the newest "THE WEEKLY SIX"
# graphic appears as the FIRST photo there each week), NOT the timeline. Page
# identity is about the FINAL page being the Level 6 page at all, so the photos
# tab, a post under it, and a canonical variant are accepted, while any other
# page/origin is rejected.
check("the pinned page is the Level 6 photos tab (not the timeline)",
      PAGE == "https://www.facebook.com/level6training/photos", f"PAGE={PAGE!r}")

for url in (PAGE,
            "https://www.facebook.com/level6training/photos",
            "https://www.facebook.com/level6training/photos/",
            "https://www.facebook.com/level6training/photos?ref=page_internal",
            "https://www.facebook.com/level6training/posts/1234"):
    check(f"accepted: {url}", l6.page_identity_ok(url)[0] is True,
          f"{l6.page_identity_ok(url)}")

for url, why in (
    ("", "empty"),
    ("http://www.facebook.com/level6training/", "non-https"),
    ("https://evil.example/level6training/", "foreign origin"),
    ("https://www.facebook.com.evil.example/level6training/", "suffix spoof"),
    ("https://www.facebook.com/login/?next=%2Flevel6training%2F", "login wall"),
    ("https://www.facebook.com/checkpoint/?next=/level6training/", "checkpoint"),
    ("https://www.facebook.com/someotherpage/", "wrong page"),
    ("https://www.facebook.com/someotherpage/photos", "arbitrary page"),
    ("https://example.com/level6training/photos", "arbitrary origin"),
    ("https://www.facebook.com/level6trainingfake/", "look-alike path prefix"),
    ("https://www.facebook.com/level6trainingXYZ/posts/1", "look-alike prefix"),
    ("https://www.facebook.com/level6training-events/photos", "look-alike suffix"),
):
    check(f"rejected ({why}): {url!r}", l6.page_identity_ok(url)[0] is False,
          f"{l6.page_identity_ok(url)}")


# ══ 2. the OCR subprocess boundary ════════════════════════════════════

print("\nTest 2: local OCR subprocess boundary (real subprocess)")


def _stub(tmp, name, body):
    path = Path(tmp) / name
    path.write_text("#!/bin/sh\n" + body + "\n")
    path.chmod(0o755)
    return str(path)


with tempfile.TemporaryDirectory(prefix="l6-ocr-") as tmp:
    png = Path(tmp) / "shot.png"
    png.write_bytes(b"\x89PNG\r\n\x1a\nfake")

    ok = _stub(tmp, "tess_ok", 'printf "WEEK OF 09.21.26\\nMONDAY 09.21 Squat\\n"')
    text, truncated = l6.run_ocr(png, tesseract_bin=ok)
    check("stub OCR returns its text", text.startswith("WEEK OF 09.21.26"),
          f"text={text!r}")
    check("small output is not truncated", truncated is False)

    # A stub that echoes its argv proves the engine is handed the PNG path as
    # its first positional argument (with the FIXED language/psm flags after).
    argv_stub = _stub(tmp, "tess_argv", 'printf "%s\\n" "$@"')
    argv_text, _ = l6.run_ocr(png, tesseract_bin=argv_stub)
    argv = argv_text.splitlines()
    check("the OCR engine receives the PNG path as its first argument",
          argv[:1] == [str(png)], f"argv={argv!r}")
    check("OCR is invoked as: <bin> <png> stdout -l eng --psm 6",
          argv[:5] == [str(png), "stdout", "-l", "eng", "--psm"],
          f"argv={argv!r}")

    whitelist_text, _ = l6.run_ocr(
        png, tesseract_bin=argv_stub, psm="7",
        whitelist="0123456789./-",
    )
    whitelist_argv = whitelist_text.splitlines()
    check("focused date OCR can restrict recognition to date characters",
          whitelist_argv[-2:] == ["-c", "tessedit_char_whitelist=0123456789./-"],
          f"argv={whitelist_argv!r}")

    fail = _stub(tmp, "tess_fail", "exit 3")
    expect_code("non-zero exit fails closed", l6.run_ocr, "ocr_failed",
                png, tesseract_bin=fail)

    big = _stub(tmp, "tess_big",
                'i=0; while [ $i -lt 400 ]; do printf '
                '"AAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAA\\n"; i=$((i+1)); done')
    text, truncated = l6.run_ocr(png, tesseract_bin=big, max_bytes=64)
    check("oversize output is bounded and flagged",
          truncated is True and len(text) <= 64,
          f"truncated={truncated} len={len(text)}")

    slow = _stub(tmp, "tess_slow", "sleep 10")
    started = time.time()
    expect_code("timeout fails closed", l6.run_ocr, "ocr_timeout",
                png, tesseract_bin=slow, timeout=0.5)
    check("timeout is honoured (child killed, bounded)",
          time.time() - started < 5.0, f"elapsed={time.time() - started}")

    expect_code("missing engine fails closed", l6.run_ocr, "ocr_unavailable",
                png, tesseract_bin=str(Path(tmp) / "does-not-exist"))


# ══ 3. OCR classification of ONE candidate ════════════════════════════

print("\nTest 3: analyze_ocr_text — the candidate acceptance test")

check("a well-formed Weekly Six is valid",
      l6.analyze_ocr_text(VALID_OCR) == ("valid", ""),
      f"{l6.analyze_ocr_text(VALID_OCR)!r}")
check("a marker-free post is simply absent (not a candidate)",
      l6.analyze_ocr_text(ORDINARY_OCR)[0] == "absent")
check("no text at all is absent",
      l6.analyze_ocr_text("   ")[0] == "absent")
check("a marker present twice is ambiguous",
      l6.analyze_ocr_text(AMBIGUOUS_OCR)[0] == "ambiguous",
      f"{l6.analyze_ocr_text(AMBIGUOUS_OCR)!r}")
check("two WEEK OF labels are ambiguous",
      l6.analyze_ocr_text(VALID_OCR + "\nWEEK OF 09.28.26")[0] == "ambiguous")
check("a marker with no WEEK OF label is malformed",
      l6.analyze_ocr_text(VALID_OCR.replace("WEEK OF 09.21.26", ""))[0]
      == "malformed")
check("a marker with only five rows is malformed",
      l6.analyze_ocr_text(MALFORMED_OCR)[0] == "malformed",
      f"{l6.analyze_ocr_text(MALFORMED_OCR)!r}")
check("a repeated weekday (so not six distinct) is malformed",
      l6.analyze_ocr_text(VALID_OCR.replace("TUESDAY 09.22", "MONDAY 09.21"))[0]
      == "malformed")
check("truncated OCR cannot be trusted",
      l6.analyze_ocr_text(VALID_OCR, truncated=True)[0] == "truncated")
check("the case of the marker does not matter",
      l6.analyze_ocr_text(VALID_OCR.replace("THE WEEKLY SIX", "the weekly six"))[0]
      == "valid")


print("\nTest 4: real published-image OCR corruption is canonicalized")

OBSERVED_BLOCK_OCR = """Level6 Training is at Level6 Training
THE WEEKLY¥S> § >< WEEK OF
i. MON >> FULL BODY S&C “=
: s TUE >» ABS & GLUTES
| 2 WED >> UPPER BODY DROPSETS
7 7 TH >> ATHLETIC CONDITIONING
i 0° FRI >> LOWER BODY TRIPLESETS ¢
: SAT » CARDIO MAYHEM ©
LEVEL6TRAINING.COM
"""
OBSERVED_SPARSE_OCR = """WEEK OF

THE WEEKLY¥=> ff 3

09.14.26
"""
EXPECTED_CANONICAL = "\n".join([
    "THE WEEKLY SIX",
    "WEEK OF 09.14.26",
    "Monday 09.14 FULL BODY S&C",
    "Tuesday 09.15 ABS & GLUTES",
    "Wednesday 09.16 UPPER BODY DROPSETS",
    "Thursday 09.17 ATHLETIC CONDITIONING",
    "Friday 09.18 LOWER BODY TRIPLESETS",
    "Saturday 09.19 CARDIO MAYHEM",
])

canonical = l6.canonicalize_weekly_ocr(
    OBSERVED_BLOCK_OCR, OBSERVED_SPARSE_OCR)
single_arrow_block = OBSERVED_BLOCK_OCR.replace(
    "FRI >>", "FRI >").replace("SAT »", "SAT >")
check("single-chevron Friday/Saturday rows preserve all six workouts",
      l6.canonicalize_weekly_ocr(single_arrow_block, OBSERVED_SPARSE_OCR)
      == EXPECTED_CANONICAL)
expect_code("single-chevron support still rejects a missing row",
            l6.canonicalize_weekly_ocr, "workout_rows_5",
            "\n".join(single_arrow_block.splitlines()[:-2]),
            OBSERVED_SPARSE_OCR)
SCREENSHOT_ARROW_OCR = """THE WEEKLV¥S> & 3& WEEK OF
oF MON >> ABS & GLUTES 1
TUE >» PUSH/PULL
05 TAVIEID >> +MUSCULAR ENDURANCE TRAINING “32
mn UW >» COREDIO ©
2 Fil > LOWER BODY LOCKDOWN @
3 AT >» METABOLIC MELTDOWN &
LEVEL6TRAINING.COM EVENS
"""
SCREENSHOT_DATE_OCR = """WEEK OF
THE WEEKLY» fl 3€
09.28.26
"""
SCREENSHOT_EXPECTED_WORKOUTS = [
    "ABS & GLUTES", "PUSH/PULL", "MUSCULAR ENDURANCE TRAINING",
    "COREDIO", "LOWER BODY LOCKDOWN", "METABOLIC MELTDOWN",
]
check("the supplied screenshot OCR rows lose their trailing icon artifacts",
      l6._ordered_workouts(SCREENSHOT_ARROW_OCR) == SCREENSHOT_EXPECTED_WORKOUTS,
      repr(l6._ordered_workouts(SCREENSHOT_ARROW_OCR)))
check("the supplied screenshot OCR canonicalizes to its printed week",
      "\n".join(l6.canonicalize_weekly_ocr(
          SCREENSHOT_ARROW_OCR, SCREENSHOT_DATE_OCR).splitlines()[1:]) ==
      "\n".join([
          "WEEK OF 09.28.26",
          "Monday 09.28 ABS & GLUTES",
          "Tuesday 09.29 PUSH/PULL",
          "Wednesday 09.30 MUSCULAR ENDURANCE TRAINING",
          "Thursday 10.01 COREDIO",
          "Friday 10.02 LOWER BODY LOCKDOWN",
          "Saturday 10.03 METABOLIC MELTDOWN",
      ]))
check("the actual stylised-heading OCR normalizes to the strict contract",
      canonical == EXPECTED_CANONICAL, f"{canonical!r}")
check("the canonical output passes the existing strict analyzer",
      l6.analyze_ocr_text(canonical) == ("valid", ""))

# The Nov 30 graphic printed six titles, but its Tuesday title starts with
# a rep count. Tesseract read it even when the outlined weekday was garbled.
rep_count_block = """THE WEEKLY» fl 3€ 7
30 MON >> ABS & GLUTES
mW LUE >» 1000 REP CHALLENGE &
> WED >> FULL BODY S&C **
* THU » UPPER BODY DROPSETS
“Fel >» TABATA TRAINING ©
SAT >> ANYTHING BUT CARDIO WHITEBOARD
"""
rep_count_date = "WEEK OF\n11.30.26"
rep_count_expected = "\n".join([
    "THE WEEKLY SIX", "WEEK OF 11.30.26",
    "Monday 11.30 ABS & GLUTES",
    "Tuesday 12.01 1000 REP CHALLENGE",
    "Wednesday 12.02 FULL BODY S&C",
    "Thursday 12.03 UPPER BODY DROPSETS",
    "Friday 12.04 TABATA TRAINING",
    "Saturday 12.05 ANYTHING BUT CARDIO WHITEBOARD",
])
check("a published title starting with a rep count survives OCR",
      l6.canonicalize_weekly_ocr(rep_count_block, rep_count_date)
      == rep_count_expected)
expect_code("a lone number is still insufficient to identify a workout",
            l6.canonicalize_weekly_ocr, "workout_rows_5",
            rep_count_block.replace("1000 REP CHALLENGE &", "1000"), rep_count_date)
check("explicitly labeled OCR preserves a comma-formatted rep count",
      l6.canonicalize_weekly_ocr(
          "THE WEEKLY SIX\nMON ABS & GLUTES\nTUE 1,000 REP CHALLENGE\n"
          "WED FULL BODY S&C\nTHU UPPER BODY DROPSETS\nFRI TABATA TRAINING\n"
          "SAT ANYTHING BUT CARDIO WHITEBOARD", rep_count_date)
      == rep_count_expected.replace("1000", "1,000"))

holiday_block = """THE WEEKLY» f 3€ Pky
’ FULL BODY STRENGTH & ...
23 MON >> CONDITIONING —
TUE >» CARDIO IS HARDIO ©
* 1. WED'>> PUSH/PULL UPPER PYRAMIDS
TMU >>” NO CLASSES - STUDIO CLOSED @
"BR >> 830m BLACK FRIDAY FULL BODY ..
73 VAL >> METABOLIC MELTDOWN @
LEVELGTRAINING.COM® oo & oy owe [EVElS
"""
holiday_sparse = """(EER OF
THE WEEKLY» ff 3€
11.23.26
FULL BODY STRENGTH & -..
MON >>
CONDITIONING ~
QUE »
CARDIO IS HARDIO
WELD) >>
PUSH/PULL UPPER PYRAMIDS
HAPPY 4
THU »
NO CLASSES - STUDIO CLOSED @
BLACK FRIDAY FULL BODY .»  *
BRI » 8:30AM
H
GAY >
METABOLIC MELTDOWN 4
LEVEL6TRAINING.COM
"""
holiday_alternate = """THE WEEKLYSS I XX er
11 FULL BODY STRENGTH & ..
2 MON>> CONDITIONING
TUE >» CARDIO IS HARDIO ©
! WED >>... PUSH/PULL UPPER PYRAMIDS
TMU >>” NO CLASSES - STUDIO CLOSED @
73 VAL >> METABOLIC MELTDOWN 4
LEVELGTRANG.COMA a ie
"""
holiday_native = """THE WEEKLYS> § < io
i FULL BODY STRENGTH & -.
2 IMON>> CONDITIONING”
» LUE > CARDIO IS HARDIO ©
i  1QED)>>... PUSH/PULL UPPER PYRAMIDS ~
1 TEU >» as NO CLASSES - STUDIO CLOSED @
1 eon ys 830am BLACK FRIDAY FULL BODY .» «©
FR >> sso “STRENGTH
%e SAAT >> METABOLIC MELTDOWN 4
LEVEL6TRAINING.COM at | y [EVES
"""
holiday_expected = "\n".join([
    "THE WEEKLY SIX", "WEEK OF 11.23.26",
    "Monday 11.23 FULL BODY STRENGTH & CONDITIONING",
    "Tuesday 11.24 CARDIO IS HARDIO",
    "Wednesday 11.25 PUSH/PULL UPPER PYRAMIDS",
    "Thursday 11.26 NO CLASSES - STUDIO CLOSED",
    "Friday 11.27 BLACK FRIDAY FULL BODY STRENGTH",
    "Saturday 11.28 METABOLIC MELTDOWN",
])
expect_code("the holiday layout still needs evidence for the clipped title",
            l6.canonicalize_weekly_ocr, "workout_rows_5",
            holiday_block, holiday_sparse, holiday_alternate)
check("the Thanksgiving trace keeps the closure and reconstructs both wrapped titles",
      l6.canonicalize_weekly_ocr(holiday_block, holiday_sparse, holiday_alternate,
                                holiday_native) == holiday_expected)
expect_code("a timed title with a different continuation weekday is refused",
            l6.canonicalize_weekly_ocr, "workout_rows_5", holiday_block, holiday_sparse,
            holiday_alternate, holiday_native.replace("FR >> sso", "SAT >> sso"))
far_separated_sparse = "WEEK OF\n" + ("unrelated OCR noise " * 20) + "\n09.14.26"
fallback_canonical = l6.canonicalize_weekly_ocr(
    OBSERVED_BLOCK_OCR.replace("WEEK OF", ""), far_separated_sparse)
check("one explicit full printed date survives distant sparse OCR layout",
      "WEEK OF 09.14.26" in fallback_canonical, fallback_canonical)
expect_code("multiple full printed dates remain ambiguous",
            l6.canonicalize_weekly_ocr, "week_label_ambiguous",
            OBSERVED_BLOCK_OCR.replace("WEEK OF", "") + " 09.21.26",
            far_separated_sparse)
expect_code("a marker-free image remains an ordinary post",
            l6.canonicalize_weekly_ocr, "marker_absent",
            "ordinary gym post", "ordinary gym post")
expect_code("five arrow rows fail closed",
            l6.canonicalize_weekly_ocr, "workout_rows_5",
            "\n".join(OBSERVED_BLOCK_OCR.splitlines()[:-2]),
            OBSERVED_SPARSE_OCR)
five_rows = "\n".join(OBSERVED_BLOCK_OCR.splitlines()[:7])
recovery_rows = "FRIDAY 09.18 LOWER BODY TRIPLESETS\n19 SAT CARDIO MAYHEM"
check("complementary reads recover the sixth row by its printed weekday",
      l6.canonicalize_weekly_ocr(five_rows, OBSERVED_SPARSE_OCR, recovery_rows)
      == EXPECTED_CANONICAL)
split_recovery = "FRIDAY 09.18 LOWER BODY TRIPLESETS\n19 SAT >>\n\nCARDIO MAYHEM ©"
check("a weekday chevron anchors the split title from the same capture",
      l6.canonicalize_weekly_ocr(five_rows, OBSERVED_SPARSE_OCR, split_recovery)
      == EXPECTED_CANONICAL)
for label, unsafe in (
        ("conflicting title", recovery_rows.replace("LOWER BODY", "UPPER BODY")),
        ("mismatched date", recovery_rows.replace("19 SAT", "20 SAT")),
        ("duplicate weekday", recovery_rows + "\nSAT CARDIO MAYHEM"),
        ("unlabeled title", "FRIDAY 09.18 LOWER BODY TRIPLESETS\nCARDIO MAYHEM"),
        ("wrong split-row date", split_recovery.replace("19 SAT", "20 SAT")),
        ("weekday header with no title", split_recovery.replace("CARDIO MAYHEM ©", "THE WEEKLY SIX")),
        ("missing overlap", "19 SAT CARDIO MAYHEM")):
    expect_code(f"a {label} is insufficient to recover the sixth row",
                l6.canonicalize_weekly_ocr, "workout_rows_5",
                five_rows, OBSERVED_SPARSE_OCR, unsafe)
noisy_labeled_rows = """THE WEEKLY SIX
WEEK OF 11.30.26
30 MON>> FULL BODY S&C
01 TUE >> ABS & GLUTES
02 WED'>> ATHLETIC CONDITIONING
03 TH >> UPPER BODY DROPSETS
05 FRI >> LOWER BODY TRIPLESETS
"""
try:
    l6.canonicalize_weekly_ocr(noisy_labeled_rows, "SAT CARDIO MAYHEM",
                               "TUE >> PUSH/PULL")
except l6.Level6OcrError as exc:
    check("preview retains dated rows despite a bad date and a conflicting title",
          exc.code == "workout_rows_5" and exc.partial_week == "2026-11-30"
          and exc.partial_workouts == {
              "2026-11-30": "FULL BODY S&C",
              "2026-12-02": "ATHLETIC CONDITIONING",
              "2026-12-03": "UPPER BODY DROPSETS",
              "2026-12-05": "CARDIO MAYHEM",
          }, repr(exc.partial_workouts))
else:
    check("completing a week still requires consistent row evidence", False)
expect_code("two different printed weeks are ambiguous",
            l6.canonicalize_weekly_ocr, "week_label_ambiguous",
            OBSERVED_BLOCK_OCR + " WEEK OF 09.21.26",
            OBSERVED_SPARSE_OCR)
expect_code("a non-Monday printed week fails closed",
            l6.canonicalize_weekly_ocr, "week_label_not_monday",
            OBSERVED_BLOCK_OCR,
            OBSERVED_SPARSE_OCR.replace("09.14.26", "09.15.26"))


with tempfile.TemporaryDirectory(prefix="l6-layout-") as tmp:
    source = Path(tmp) / "candidate.png"
    source.write_bytes(b"fake")
    convert = _stub(tmp, "convert_ok", 'cp "$1" "$8"')
    tesseract = _stub(
        tmp, "tess_layout",
        'case "$*" in *"--psm 6"*) printf "%s" "$BLOCK" ;; '
        '*) printf "%s" "$SPARSE" ;; esac')
    env_before = dict(os.environ)
    os.environ["BLOCK"] = OBSERVED_BLOCK_OCR
    os.environ["SPARSE"] = OBSERVED_SPARSE_OCR
    try:
        text, truncated = l6.run_weekly_ocr(
            source, convert_bin=convert, tesseract_bin=tesseract)
    finally:
        os.environ.clear()
        os.environ.update(env_before)
    check("the two-pass runner returns canonical text",
          text == EXPECTED_CANONICAL and truncated is False, f"{text!r}")
    check("the preprocessed image is always deleted",
          not source.with_suffix(".ocr.png").exists())


print("\nTest 3b: two OCR layouts use the revised bounded CPU budget")
with tempfile.TemporaryDirectory(prefix="l6-diagnostic-") as tmp:
    source = Path(tmp) / "candidate.png"
    source.write_bytes(b"captured-image")
    old_dir = l6.OCR_DEBUG_DIR
    old_flag = os.environ.get("KYREX_LEVEL6_OCR_DEBUG")
    l6.OCR_DEBUG_DIR = Path(tmp) / "debug"
    try:
        os.environ.pop("KYREX_LEVEL6_OCR_DEBUG", None)
        l6._save_ocr_diagnostic(source, "block", "sparse", "week_label_missing",
                                capture_info={"width": 206, "srcset_candidates": 0})
        check("diagnostic capture is disabled by default",
              not l6.OCR_DEBUG_DIR.exists())
        os.environ["KYREX_LEVEL6_OCR_DEBUG"] = "1"
        l6._save_ocr_diagnostic(
            source, "block", "sparse", "week_label_missing",
            capture_info={"width": 206, "srcset_candidates": 0},
            alternate="alternate", native="native")
        check("enabled diagnostic retains the actual captured image",
              (l6.OCR_DEBUG_DIR / "latest.png").read_bytes() == b"captured-image")
        evidence = (l6.OCR_DEBUG_DIR / "latest.txt").read_text()
        check("diagnostic includes OCR layouts and failure code",
              all(value in evidence for value in
                  ("week_label_missing", "width", "206",
                   "PSM 6\nblock", "PSM 11\nsparse", "PSM 4\nalternate", "Original PSM 6\nnative")))
        l6._save_ocr_diagnostic(source, "replacement", "", "workout_rows_4")
        check("repeated failures overwrite exactly two private files",
              len(list(l6.OCR_DEBUG_DIR.iterdir())) == 2 and
              (l6.OCR_DEBUG_DIR / "latest.png").stat().st_mode & 0o777 == 0o600)
        check("newest diagnostic replaces prior OCR evidence",
              "replacement" in (l6.OCR_DEBUG_DIR / "latest.txt").read_text())
        for position in range(1, 7):
            l6._save_ocr_diagnostic(
                source, f"candidate {position}", "", "marker_absent",
                capture_info={"candidate_position": position})
        check("missing-marker diagnostics retain the six bounded scan positions",
              len(list(l6.OCR_DEBUG_DIR.iterdir())) == 14 and
              "candidate 2" in (l6.OCR_DEBUG_DIR / "candidate-02.txt").read_text())
        l6._save_ocr_diagnostic(
            source, "invalid slot", "", "marker_absent",
            capture_info={"candidate_position": "../../outside"})
        check("diagnostic slots cannot create arbitrary filenames",
              len(list(l6.OCR_DEBUG_DIR.iterdir())) == 14)
        l6._reset_ocr_diagnostics()
        check("a new scan clears prior candidate and latest evidence",
              list(l6.OCR_DEBUG_DIR.iterdir()) == [])
    finally:
        l6.OCR_DEBUG_DIR = old_dir
        if old_flag is None:
            os.environ.pop("KYREX_LEVEL6_OCR_DEBUG", None)
        else:
            os.environ["KYREX_LEVEL6_OCR_DEBUG"] = old_flag

with tempfile.TemporaryDirectory(prefix="l6-marker-diagnostic-") as tmp:
    source = Path(tmp) / "candidate.png"
    source.write_bytes(b"captured pixels with no heading")
    old_dir, old_flag = l6.OCR_DEBUG_DIR, os.environ.get("KYREX_LEVEL6_OCR_DEBUG")
    real_preprocess, real_ocr = l6._run_preprocess, l6.run_ocr
    l6.OCR_DEBUG_DIR = Path(tmp) / "debug"
    l6._run_preprocess = lambda *_args, **_kwargs: None
    l6.run_ocr = lambda *_args, **_kwargs: ("no readable heading", False)
    os.environ["KYREX_LEVEL6_OCR_DEBUG"] = "1"
    try:
        expect_code("missing marker stays fail-closed while saving evidence",
                    l6.run_weekly_ocr, "marker_absent", source,
                    capture_info={"candidate_position": 2, "width": 1080})
        check("real missing-marker OCR path retains its actual candidate image",
              (l6.OCR_DEBUG_DIR / "candidate-02.png").read_bytes() == source.read_bytes()
              and "marker_absent" in (l6.OCR_DEBUG_DIR / "candidate-02.txt").read_text())
    finally:
        l6.OCR_DEBUG_DIR = old_dir
        l6._run_preprocess, l6.run_ocr = real_preprocess, real_ocr
        if old_flag is None:
            os.environ.pop("KYREX_LEVEL6_OCR_DEBUG", None)
        else:
            os.environ["KYREX_LEVEL6_OCR_DEBUG"] = old_flag

with tempfile.TemporaryDirectory(prefix="l6-budget-") as tmp:
    source = Path(tmp) / "candidate.png"
    source.write_bytes(b"fake")
    real_preprocess, real_run_ocr = l6._run_preprocess, l6.run_ocr
    calls = []

    def fake_ocr(_path, **kwargs):
        calls.append((kwargs.get("psm"), kwargs.get("timeout")))
        return (OBSERVED_BLOCK_OCR if kwargs.get("psm") == "6"
                else OBSERVED_SPARSE_OCR), False

    l6._run_preprocess = lambda *_args, **_kwargs: None
    l6.run_ocr = fake_ocr
    try:
        text, truncated = l6.run_weekly_ocr(source)
    finally:
        l6._run_preprocess, l6.run_ocr = real_preprocess, real_run_ocr
    check("both OCR layouts complete with the strict canonical result",
          text == EXPECTED_CANONICAL and truncated is False, f"{text!r}")
    check("both Tesseract passes keep a hard 30-second timeout",
          calls == [("6", 30.0), ("11", 30.0)], repr(calls))


with tempfile.TemporaryDirectory(prefix="l6-row-recovery-") as tmp:
    source = Path(tmp) / "candidate.png"
    source.write_bytes(b"fake")
    four_rows = "\n".join(OBSERVED_BLOCK_OCR.splitlines()[:6])
    rows = [line.split(" ", 2) for line in EXPECTED_CANONICAL.splitlines()[2:]]
    labeled = "\n".join(f"{day} {workout}" for day, _, workout in rows)
    calls = []
    real_preprocess, real_run_ocr = l6._run_preprocess, l6.run_ocr

    def retry_ocr(_path, **kwargs):
        calls.append(kwargs['psm'])
        return {"6": four_rows, "11": OBSERVED_SPARSE_OCR, "4": labeled}[kwargs['psm']], False

    l6._run_preprocess = lambda *_args, **_kwargs: None
    l6.run_ocr = retry_ocr
    try:
        check("four initial rows recover from one complete labeled layout",
              l6.run_weekly_ocr(source) == (EXPECTED_CANONICAL, False))
        check("row recovery uses only one alternate OCR pass", calls == ["6", "11", "4"])
        labeled = "\n".join(labeled.splitlines()[:-1])
        expect_code("row recovery still refuses five workouts", l6.run_weekly_ocr,
                    "workout_rows_4", source)
    finally:
        l6._run_preprocess, l6.run_ocr = real_preprocess, real_run_ocr


with tempfile.TemporaryDirectory(prefix="l6-native-recovery-") as tmp:
    source = Path(tmp) / "candidate.png"
    source.write_bytes(b"fake")
    calls = []
    real_preprocess, real_run_ocr = l6._run_preprocess, l6.run_ocr
    native_result = (recovery_rows, False)

    def native_retry(path, **kwargs):
        psm = kwargs['psm']
        calls.append((Path(path), psm, kwargs['timeout']))
        if Path(path) == source:
            return native_result
        return (OBSERVED_SPARSE_OCR if psm == '11' else five_rows), False

    l6._run_preprocess = lambda *_args, **_kwargs: None
    l6.run_ocr = native_retry
    try:
        check("one native-image retry can recover a row hidden by preprocessing",
              l6.run_weekly_ocr(source) == (EXPECTED_CANONICAL, False))
        check("the additional pass reuses the exact capture and a bounded timeout",
              [psm for _, psm, _ in calls] == ['6', '11', '4', '6']
              and calls[-1] == (source, '6', l6.OCR_PASS_TIMEOUT), repr(calls))
        saved_rows = five_rows
        five_rows = "\n".join(OBSERVED_BLOCK_OCR.splitlines()[:4])
        native_result = ("\n".join(EXPECTED_CANONICAL.splitlines()[2:]), False)
        check("two initial rows can recover from six dated native rows",
              l6.run_weekly_ocr(source) == (EXPECTED_CANONICAL, False))
        five_rows = saved_rows
        native_result = ("", True)
        check("a truncated native pass cannot validate the preview",
              l6.run_weekly_ocr(source) == ("", True))
        native_result = ("WEEK OF 09.21.26\n" + recovery_rows, False)
        expect_code("the native pass cannot change the verified printed week",
                    l6.run_weekly_ocr, "week_label_ambiguous", source)
        native_result = ("FRIDAY 09.18 LOWER BODY TRIPLESETS", False)
        expect_code("the native pass never invents an absent workout",
                    l6.run_weekly_ocr, "workout_rows_5", source)
    finally:
        l6._run_preprocess, l6.run_ocr = real_preprocess, real_run_ocr



# A broken row must not shift the remaining workouts across the year boundary.
from unittest.mock import patch
with tempfile.TemporaryDirectory() as tmp:
    source = Path(tmp) / "poster.png"
    source.touch()
    reads = iter(["12 28", "SQUAT", "12 29", "RUN", "12 31", "12 31",
                  "CORE", "01 01", "CLOSED", "01 02", "STRENGTH"])
    with patch.object(l6.subprocess, "run"), patch.object(
            l6, "run_ocr", side_effect=lambda *a, **kw: (next(reads), False)):
        found = l6._read_individual_rows(source, l6.date(2026, 12, 28))
    check("cropped titles require matching dates even across New Year",
          found == {"2026-12-28": "SQUAT", "2026-12-29": "RUN", "2026-12-31": "CORE",
                    "2027-01-01": "CLOSED", "2027-01-02": "STRENGTH"})
    with patch.object(l6, "_run_preprocess"), patch.object(l6, "_layout_read", return_value=None), \
            patch.object(l6, "_local_vision", return_value=None), \
            patch.object(l6, "_read_individual_rows", return_value=found), \
            patch.object(l6, "run_ocr", return_value=("THE WEEKLY SIX\nWEEK OF 12.28.26", False)):
        try:
            l6.run_weekly_ocr(source)
        except l6.Level6OcrError as exc:
            check("individual reads remain preview-only", exc.code == "workout_rows_0"
                  and exc.partial_week == "2026-12-28" and exc.partial_workouts == found)
        else:
            check("unexpected automatic recovery from cropped rows", False)


# Actual 12/28 capture. Sparse segmentation preserved all six titles, but
# three wrap onto the following line and not one weekday is clearly legible.
year_end = ("""THE WEEKLYS> fl OC ss WEEK oF
re ION » UPPER BODY LADDERS
— GR] >> NEW YEAR, NEW GOALS, NEW YOu “
Mismamnc.com Fi ELD [SVErS..""",
"""WEEK OF

12.28.26

THE wees EXC 4

rey

avon »

UPPER BODY LADDERS

Ee »> PUSH/PULL =

jo WAVED >> MUSCULAR ENDURANCE TRAINING *

a UW>>

ROCKIN’ NYE FULL BODY SPECIAL ®%

(>| >> NEW YEAR, NEW GOALS. NEW YOU“

SAY >>

METABOLIC MAYHEM

Be.

oy tail

L _— COM""",
"""THE WEEKS EX 4 wan

ri 5 aN » UPPER BODY LADDERS /
SSL
°! [EP] >> NEW YEAR, NEW GOALS, NEW YOU.

a SAY >> _ METABOLIC MAYHEM ©)”

: agli: [EVELS...""",
"""aS => dn. >
Fe aon » UPPER BODY LADDERS ©
a
3 gp roger gy real
_. GR] >> NEW YEAR, NEW GOALS, NEW YOU ~
why > anon»
a>
re arkamnvieen af a iy 2 [SVELG. -""")
expected_year_end = {
    "2026-12-28": "UPPER BODY LADDERS", "2026-12-29": "PUSH/PULL",
    "2026-12-30": "MUSCULAR ENDURANCE TRAINING",
    "2026-12-31": "ROCKIN’ NYE FULL BODY SPECIAL",
    "2027-01-01": "NEW YEAR, NEW GOALS, NEW YOU", "2027-01-02": "METABOLIC MAYHEM",
}
with tempfile.TemporaryDirectory() as tmp:
    source = Path(tmp) / "poster.png"
    source.touch()
    with patch.object(l6, "_run_preprocess"), patch.object(l6, "_layout_read", return_value=None), \
            patch.object(l6, "_local_vision", return_value=None), \
            patch.object(l6, "_read_individual_rows", return_value={}), \
            patch.object(l6, "run_ocr", side_effect=[(s, False) for s in year_end]):
        try:
            l6.run_weekly_ocr(source)
        except l6.Level6OcrError as exc:
            check("sparse New Year capture recovers six titles for review only",
                  exc.code == "visual_preview" and exc.partial_workouts == expected_year_end,
                  repr((exc.code, exc.partial_workouts)))
        else:
            check("sparse titles must never authorize a direct send", False)


for reason, altered in [
    ("missing arrow", year_end[1].replace("SAY >>", "SAY")),
    ("extra arrow", year_end[1] + "\nDAY >> EXTRA"),
    ("conflicting weekday", year_end[1].replace("avon »", "TUE »")),
    ("special hours", year_end[1].replace("PUSH/PULL", "8:30 AM CLASS ONLY PUSH/PULL")),
    ("missing title", year_end[1].replace("UPPER BODY LADDERS", "")),
    ("unconfirmed last workout", year_end[1].replace("METABOLIC MAYHEM", "CORE TRAINING")),
]:
    check("sparse fallback rejects " + reason,
          not l6._sparse_week_preview(l6.date(2026, 12, 28), (year_end[0], altered, *year_end[2:]), {}))
check("sparse fallback rejects contradictory dated crops",
      not l6._sparse_week_preview(l6.date(2026, 12, 28), year_end, {}, {"2026-12-29": "CORE"}))
check("sparse fallback rejects a different requested week",
      not l6._sparse_week_preview(l6.date(2026, 12, 21), year_end, {}))

# Real OCR from the Nov 9 graphic. The first pass merges or loses two rows,
# while the alternate pass has all six chevrons and a wrapped Saturday title.
november_block = """THE WEEKLY¥S> § € ey
o9 MI@IN >> LOWER BODY LOCKDOWN a
"TUE >> MUSCULAR ENDURANCE & ABS
“WED>  — METCON @
1, GMT >> PANCREATIC CANCER AWARENESS
WORKOUT
LEVEL6GTRAINING.COM [EVELS
"""
november_sparse = "WEEK OF\n\nTHE WEEKLY» fl 3€\n\n11.09.26"
november_alternate = """THE WEEKLY fl S€

09 MON >> LOWER BODY LOCKDOWN

" TUE >> MUSCULAR ENDURANCE & ABS
7 WED >> METCON
» THU >» BACK & GLUTES

3 FA >> ANYTHING BUT CARDIO DROPSETS
1, SET >> PANCREATIC CANCER AWARENESS
WORKOUT

LEVEL6TRAINING.COM [SVEL6
"""
expect_code("the November first pass reproduces the four-row failure",
            l6.canonicalize_weekly_ocr, "workout_rows_4",
            november_block, november_sparse)
november_expected = "\n".join([
    "THE WEEKLY SIX",
    "WEEK OF 11.09.26",
    "Monday 11.09 LOWER BODY LOCKDOWN",
    "Tuesday 11.10 MUSCULAR ENDURANCE & ABS",
    "Wednesday 11.11 METCON",
    "Thursday 11.12 BACK & GLUTES",
    "Friday 11.13 ANYTHING BUT CARDIO DROPSETS",
    "Saturday 11.14 PANCREATIC CANCER AWARENESS WORKOUT",
])
check("the November alternate layout recovers all six complete titles",
      l6.canonicalize_weekly_ocr(
          november_block, november_sparse, november_alternate) == november_expected)
check("a separate sparse title can identify an OCR icon mistaken for a letter",
      l6.canonicalize_weekly_ocr(
          november_block, f"{november_sparse}\n\nMETCON @",
          november_alternate.replace("WED >> METCON\n", "WED >> METCON A\n"))
      == november_expected)
expect_code("alternate chevrons still require six titles from one layout",
            l6.canonicalize_weekly_ocr, "workout_rows_4",
            november_block, november_sparse,
            november_alternate.replace("3 FA >> ANYTHING BUT CARDIO DROPSETS\n", ""))


with tempfile.TemporaryDirectory(prefix="l6-week-label-crop-") as tmp:
    source = Path(tmp) / "candidate.png"
    source.write_bytes(b"fake")
    real_preprocess = l6._run_preprocess
    real_crop, real_run_ocr = l6._run_week_label_crop, l6.run_ocr
    crop_calls, ocr_calls = [], []

    def fake_crop(*args, **kwargs):
        crop_calls.append((args, kwargs))

    def fake_ocr(_path, **kwargs):
        psm = kwargs.get("psm")
        ocr_calls.append((psm, kwargs.get("whitelist"), kwargs.get("timeout")))
        if psm == "6":
            return SCREENSHOT_ARROW_OCR, False
        if psm == "11":
            return "THE WEEKLY SIX", False
        return "09.28.26", False

    l6._run_preprocess = lambda *_args, **_kwargs: None
    l6._run_week_label_crop = fake_crop
    l6.run_ocr = fake_ocr
    try:
        text, truncated = l6.run_weekly_ocr(source)
    finally:
        l6._run_preprocess = real_preprocess
        l6._run_week_label_crop, l6.run_ocr = real_crop, real_run_ocr
    check("missing whole-image label triggers the focused date crop",
          len(crop_calls) == 1, f"crop_calls={len(crop_calls)}")
    check("focused date OCR recovers the explicitly printed Monday",
          text == "\n".join([
              "THE WEEKLY SIX", "WEEK OF 09.28.26",
              "Monday 09.28 ABS & GLUTES", "Tuesday 09.29 PUSH/PULL",
              "Wednesday 09.30 MUSCULAR ENDURANCE TRAINING",
              "Thursday 10.01 COREDIO", "Friday 10.02 LOWER BODY LOCKDOWN",
              "Saturday 10.03 METABOLIC MELTDOWN",
          ]) and truncated is False, repr(text))
    check("focused crop uses bounded date-only OCR settings",
          ocr_calls == [("6", None, 30.0), ("11", None, 30.0),
                        ("7", "0123456789./-", 30.0)], repr(ocr_calls))

    def wrong_weekday_ocr(_path, **kwargs):
        if kwargs.get("psm") == "6":
            return SCREENSHOT_ARROW_OCR, False
        if kwargs.get("psm") == "11":
            return "THE WEEKLY SIX", False
        return "09.29.26", False

    l6._run_preprocess = lambda *_args, **_kwargs: None
    l6._run_week_label_crop = fake_crop
    l6.run_ocr = wrong_weekday_ocr
    try:
        expect_code("focused crop still rejects a date that is not Monday",
                    l6.run_weekly_ocr, "week_label_not_monday", source)
    finally:
        l6._run_preprocess = real_preprocess
        l6._run_week_label_crop, l6.run_ocr = real_crop, real_run_ocr


# ══ 4. content-blind, newest-first candidate listing ══════════════════

print("\nTest 4: bounded, content-blind, newest-first candidate listing")


class _Href:
    def __init__(self, href):
        self._href = href

    def get_attribute(self, name, timeout=None):
        return self._href


class _NoHref:
    def get_attribute(self, name, timeout=None):
        raise RuntimeError("no href")


class _Link:
    def __init__(self, href):
        self.first = _Href(href) if href else _NoHref()


class _El:
    """A visible post element with an OPTIONAL permalink — never any text."""

    def __init__(self, visible=True, permalink=""):
        self._visible = visible
        self._permalink = permalink

    def is_visible(self):
        return self._visible

    def locator(self, selector):  # noqa: ARG002
        return _Link(self._permalink)


class _Articles:
    def __init__(self, page):
        self._page = page

    def count(self):
        return len(self._page.elements())

    def nth(self, index):
        return self._page.elements()[index]


class _Mouse:
    def __init__(self, page):
        self._page = page
        self.calls = []

    def wheel(self, dx, dy):
        self.calls.append((dx, dy))
        self._page.advance()


class _Page:
    """A scripted lazy-loading feed: one element list per scan."""

    def __init__(self, script):
        self._script = script
        self._index = 0
        self.mouse = _Mouse(self)
        self.waits = 0

    def elements(self):
        return self._script[min(self._index, len(self._script) - 1)]

    def advance(self):
        self._index = min(self._index + 1, len(self._script) - 1)

    def locator(self, selector):  # noqa: ARG002
        return _Articles(self)

    def wait_for_timeout(self, ms):  # noqa: ARG002
        self.waits += 1


page = _Page([[_El(permalink="p1"), _El(permalink="p2"), _El(permalink="p3")]])
listed = bo._list_level6_candidates(page, max_candidates=6, max_scrolls=4,
                                    scan_pause_ms=0)
check("candidates are listed in DOM (newest-first) order",
      listed == [{"index": 0, "permalink": "p1"},
                 {"index": 1, "permalink": "p2"},
                 {"index": 2, "permalink": "p3"}], f"{listed!r}")
check("listing is CONTENT-BLIND — no DOM text is read for the marker",
      all(isinstance(c, dict) and "text" not in c for c in listed), f"{listed!r}")

invisible = _Page([[_El(visible=False), _El(permalink="p2")]])
ls2 = bo._list_level6_candidates(invisible, max_candidates=6, max_scrolls=0,
                                 scan_pause_ms=0)
check("invisible articles are skipped",
      ls2 == [{"index": 1, "permalink": "p2"}], f"{ls2!r}")

many = _Page([[_El(permalink=f"p{i}") for i in range(5)]])
ls3 = bo._list_level6_candidates(many, max_candidates=2, max_scrolls=0,
                                 scan_pause_ms=0)
check("listing is bounded to max_candidates",
      len(ls3) == 2 and ls3[0]["index"] == 0 and ls3[1]["index"] == 1,
      f"{ls3!r}")

late = _Page([[_El(visible=False)], [_El(visible=False)],
              [_El(permalink="p9")]])
ls4 = bo._list_level6_candidates(late, max_candidates=6, max_scrolls=5,
                                 scan_pause_ms=0)
check("a lazy-loaded post is found after internal scrolling",
      ls4 == [{"index": 0, "permalink": "p9"}], f"{ls4!r}")
check("scrolls stayed within the bound", len(late.mouse.calls) <= 5,
      f"calls={late.mouse.calls!r}")

empty = _Page([[_El(visible=False)]])
check("no visible articles -> no candidates",
      bo._list_level6_candidates(empty, max_candidates=6, max_scrolls=3,
                                 scan_pause_ms=0) == [])
check("scrolling is exactly bounded by max_scrolls",
      len(empty.mouse.calls) == 3, f"calls={empty.mouse.calls!r}")


class _FlipEl:
    """Visible on the listing pass, gone on the re-read (a re-render)."""

    def __init__(self):
        self._n = 0

    def is_visible(self):
        self._n += 1
        return self._n == 1

    def locator(self, selector):  # noqa: ARG002
        return _Link("")


flip = _Page([[_FlipEl()]])
try:
    bo._list_level6_candidates(flip, max_candidates=6, max_scrolls=0)
    check("a mid-read re-render is refused", False, "no DriverError raised")
except bo.DriverError as exc:
    check("a mid-read re-render is refused (ordering_untrusted)",
          exc.code == "ordering_untrusted", f"code={exc.code!r}")


# ══ 5. the real capture seam: primary IMAGE, article fallback ═════════

print("\nTest 5: PlaywrightDriver.capture_level6_candidate picks the image")


class _Img:
    def __init__(self, area, visible=True, src="https://img.example/a.png"):
        self._area = area
        self._visible = visible
        self._src = src
        self.shots = []
        self.evaluations = []
        self.style = "display:block"

    def is_visible(self):
        return self._visible

    def bounding_box(self):
        if self._area is None:
            return None
        return {"width": self._area, "height": 1}

    def get_attribute(self, name):
        return self._src if name == "src" else None

    def screenshot(self, path=None, timeout=None):  # noqa: ARG002
        self.shots.append(path)
        Path(path).write_bytes(b"\x89PNG\r\n\x1a\nimage")

    def evaluate(self, expression, arg=None):
        self.evaluations.append((expression, arg))
        if arg is None:
            prior = {"cssText": self.style, "sizes": None,
                     "srcsetCount": 1, "naturalWidth": 400,
                     "naturalHeight": 400}
            self.style = "expanded-natural-image"
            return prior
        self.style = arg.get("cssText", "") if isinstance(arg, dict) else arg
        return None


class _ImgList:
    def __init__(self, imgs):
        self._imgs = imgs

    def count(self):
        return len(self._imgs)

    def nth(self, index):
        return self._imgs[index]


class _ArticleFull:
    def __init__(self, imgs):
        self._imgs = imgs
        self.article_shots = []

    def locator(self, selector):  # noqa: ARG002
        return _ImgList(self._imgs)

    def screenshot(self, path=None, timeout=None):  # noqa: ARG002
        self.article_shots.append(path)
        Path(path).write_bytes(b"\x89PNG\r\n\x1a\narticle")


class _Nth:
    def __init__(self, items):
        self._items = items

    def nth(self, index):
        return self._items[index]


class _PageFull:
    def __init__(self, article):
        self._article = article

    def locator(self, selector):  # noqa: ARG002
        return _Nth([self._article])


with tempfile.TemporaryDirectory(prefix="l6-cap-") as tmp:
    avatar, graphic = _Img(40), _Img(900)
    article = _ArticleFull([avatar, graphic])
    driver = bo.PlaywrightDriver(Path(tmp))
    driver._page = _PageFull(article)
    shot = str(Path(tmp) / "a.png")
    driver.capture_level6_candidate({"index": 0}, shot)
    check("the LARGEST visible image is captured (the workout graphic)",
          graphic.shots == [shot] and avatar.shots == [] and
          article.article_shots == [], f"{graphic.shots!r} {avatar.shots!r}")

    no_images = _ArticleFull([])
    driver._page = _PageFull(no_images)
    shot2 = str(Path(tmp) / "b.png")
    driver.capture_level6_candidate({"index": 0}, shot2)
    check("with no usable image the whole article is captured",
          no_images.article_shots == [shot2], f"{no_images.article_shots!r}")

    check("only visible images are considered",
          bo._largest_visible_image(_ArticleFull([_Img(900, visible=False)]))
          is None)
    big, small = _Img(60), _Img(20)
    check("_largest_visible_image returns the biggest visible box",
          bo._largest_visible_image(_ArticleFull([small, big])) is big)
    check("_largest_visible_image tolerates boxless images",
          bo._largest_visible_image(_ArticleFull([_Img(None), small]))
          is small)


class _PhotoPage:
    def __init__(self, images):
        self._images = images
        self.waits = 0

    def locator(self, selector):
        assert selector == "img"
        return _ImgList(self._images)

    def wait_for_timeout(self, ms):  # noqa: ARG002
        self.waits += 1


class _DelayedPhotoViewer:
    def __init__(self, image, reveal=True):
        self.image = image
        self.reveal = reveal
        self.waits = 0

    def locator(self, selector):
        assert selector == "img"
        return _ImgList([self.image])

    def wait_for_timeout(self, ms):  # noqa: ARG002
        self.waits += 1
        if self.reveal and self.waits == 1:
            self.image._area = 400


class _PhotoImg(_Img):
    def __init__(self, area, visible=True, src="https://img.example/a.png",
                 href=""):
        super().__init__(area, visible=visible, src=src)
        self.href = href

    def bounding_box(self):
        if self._area is None:
            return None
        return {"width": self._area, "height": self._area}

    def evaluate(self, expression, arg=None):
        if "closest('a[href]')" in expression:
            return self.href
        return super().evaluate(expression, arg)

    def element_handle(self, timeout=None):  # noqa: ARG002
        return self


small, hidden, first, second = (_PhotoImg(80), _PhotoImg(900, False),
                                _PhotoImg(400, src="https://img.example/first",
                                          href="https://www.facebook.com/photo/?fbid=123456"),
                                _PhotoImg(500, src="https://img.example/second",
                                          href="https://www.facebook.com/photo/?fbid=654321"))
photos = bo._list_level6_photos(_PhotoPage([small, hidden, first, second]),
                                max_candidates=6)
check("Photos listing ignores small/hidden images and preserves DOM order",
      [p["index"] for p in photos] == [2, 3], f"{photos!r}")
check("Photos listing is bounded", len(bo._list_level6_photos(
      _PhotoPage([first, second]), max_candidates=1)) == 1)
messenger = _PhotoImg(400, href=(
    "https://www.facebook.com/messages/e2ee/t/1111111111111111/"))
linkless = _PhotoImg(400)
photos = bo._list_level6_photos(
    _PhotoPage([messenger, linkless, first]), max_candidates=6)
check("Photos listing excludes Messenger previews and linkless images",
      [p["viewer_url"] for p in photos] ==
      ["https://www.facebook.com/photo/?fbid=123456"] and
      photos[0]["index"] == 2, f"{photos!r}")


class _MovingPhotoList(_ImgList):
    def nth(self, index):
        original = self._imgs[index]

        class _MovingLocator:
            def element_handle(inner, timeout=None):  # noqa: ARG002
                # Once pinned, a Facebook feed update can change what
                # nth(index) resolves to. The descriptor must keep original.
                self._imgs[index] = messenger
                return original

        return _MovingLocator()


class _MovingPhotoPage(_PhotoPage):
    def locator(self, selector):
        assert selector == "img"
        return _MovingPhotoList(self._images)


moving = _MovingPhotoPage([first])
photos = bo._list_level6_photos(moving)
check("Photos listing reads a pinned node despite grid retargeting",
      len(photos) == 1 and
      photos[0]["viewer_url"] == "https://www.facebook.com/photo/?fbid=123456" and
      moving._images[0] is messenger, f"{photos!r}")


class _HydratingPhotoPage(_PhotoPage):
    def __init__(self, snapshots):
        super().__init__(snapshots[0])
        self.snapshots = snapshots
        self.waits = []

    def wait_for_timeout(self, ms):
        self.waits.append(ms)
        self._images = self.snapshots[min(len(self.waits), len(self.snapshots) - 1)]


with tempfile.TemporaryDirectory(prefix="l6-photo-hydration-") as tmp:
    driver = bo.PlaywrightDriver(Path(tmp))
    # The first visible photo is old while Facebook is still hydrating.
    # The correct newest photo must appear and stay in the same first slot.
    hydrating = _HydratingPhotoPage([
        [], [second], [first, second], [first, second],
    ])
    driver._page = hydrating
    settled = driver.scan_level6_photos()
    check("Photos scan waits for the newest verified photo order to settle",
          [p["viewer_url"] for p in settled] == [
              "https://www.facebook.com/photo/?fbid=123456",
              "https://www.facebook.com/photo/?fbid=654321"] and
          hydrating.waits == [3000, 1500, 1500],
          f"photos={settled!r} waits={hydrating.waits!r}")

    never_ready = _HydratingPhotoPage([[], [], [], [], []])
    driver._page = never_ready
    check("Photos scan returns no candidate only after its bounded wait",
          driver.scan_level6_photos() == [] and
          never_ready.waits == [3000, 1500, 1500, 1500],
          f"waits={never_ready.waits!r}")

    flapping = _HydratingPhotoPage([
        [], [first], [second], [first], [second],
    ])
    driver._page = flapping
    try:
        driver.scan_level6_photos()
    except bo.DriverError as exc:
        check("Photos scan rejects a persistently changing newest photo",
              exc.code == "ordering_untrusted")
    else:
        check("Photos scan rejects a persistently changing newest photo", False)
rotating_a = _PhotoImg(400, src="https://scontent.example/photo.jpg?token=one")
rotating_b = _PhotoImg(400, src="https://other-cdn.example/photo.jpg?token=two")
different = _PhotoImg(400, src="https://scontent.example/other.jpg?token=one")
check("rotating Facebook CDN query/host values do not change identity",
      bo._level6_photo_key(rotating_a) == bo._level6_photo_key(rotating_b))
check("different Facebook image paths retain different identities",
      bo._level6_photo_key(rotating_a) != bo._level6_photo_key(different))
check("a numeric Facebook photo id becomes a sanitized viewer URL",
      bo._safe_level6_photo_viewer_url(
          "https://www.facebook.com/photo/?fbid=123456&set=a.1&token=secret")
      == "https://www.facebook.com/photo/?fbid=123456")
check("non-Facebook photo viewer URLs are rejected",
      bo._safe_level6_photo_viewer_url(
          "https://evil.example/photo/?fbid=123456") == "")
check("photo viewer URLs without a numeric id are rejected",
      bo._safe_level6_photo_viewer_url(
          "https://www.facebook.com/photo/?fbid=secret") == "")
check("photo viewer redirects must preserve the selected photo ID",
      bo._same_level6_photo_viewer(
          "https://www.facebook.com/photo/?fbid=123456",
          "https://www.facebook.com/photo/?fbid=123456&set=a.1") and
      not bo._same_level6_photo_viewer(
          "https://www.facebook.com/photo/?fbid=123456",
          "https://www.facebook.com/photo/?fbid=654321"))


class _SlowViewerNavigation:
    def __init__(self, landed):
        self.url = landed
        self.timeout = None

    def goto(self, url, *, wait_until, timeout):
        self.timeout = timeout
        raise TimeoutError("Facebook viewer load stalled")


selected_url = "https://www.facebook.com/photo/?fbid=123456"
committed_viewer = _SlowViewerNavigation(selected_url)
check("viewer may continue after a timeout only on the selected photo",
      bo._open_level6_photo_viewer(committed_viewer, selected_url) and
      committed_viewer.timeout == 25000)
wrong_viewer = _SlowViewerNavigation(
    "https://www.facebook.com/photo/?fbid=654321")
try:
    bo._open_level6_photo_viewer(wrong_viewer, selected_url)
except TimeoutError:
    check("viewer timeout on another photo is rejected", True)
else:
    check("viewer timeout on another photo is rejected", False)

delayed_image = _PhotoImg(None)
delayed_viewer = _DelayedPhotoViewer(delayed_image)
check("photo viewer waits briefly for the selected image to render",
      bo._find_level6_photo_viewer_image(delayed_viewer) is delayed_image and
      delayed_viewer.waits == 1,
      f"waits={delayed_viewer.waits}")
empty_viewer = _DelayedPhotoViewer(_PhotoImg(None), reveal=False)
check("photo viewer image polling stays bounded",
      bo._find_level6_photo_viewer_image(
          empty_viewer, attempts=3, wait_ms=100) is None and
      empty_viewer.waits == 2,
      f"waits={empty_viewer.waits}")
selected_viewer_image = _PhotoImg(
    600, src="https://cdn.example/weekly-six.jpg?token=viewer")
selected_grid_image = _PhotoImg(
    206, src="https://img.example/weekly-six.jpg?token=grid")
unrelated_cover = _PhotoImg(
    920, src="https://cdn.example/level6-cover.jpg?token=viewer")
check("photo viewer image must match the selected grid image fingerprint",
      bo._find_level6_photo_viewer_image(
          _PhotoPage([unrelated_cover, selected_viewer_image]),
          expected_key=bo._level6_photo_key(selected_grid_image))
      is selected_viewer_image)
check("photo viewer rejects a large unrelated cover image",
      bo._find_level6_photo_viewer_image(
          _PhotoPage([unrelated_cover]),
          expected_key=bo._level6_photo_key(selected_grid_image),
          attempts=1) is None)
media_path = "/v/t39.30808-6/"
media_file = "12345_67890_55555_n.jpg"
grid_rendition = _PhotoImg(
    206, src="https://scontent-atl.fbcdn.net" + media_path + "p206x206/" + media_file)
viewer_rendition = _PhotoImg(
    900, src="https://scontent-nyc.fbcdn.net" + media_path + media_file + "?token=viewer")
different_rendition = _PhotoImg(
    950, src="https://scontent-nyc.fbcdn.net" + media_path + "12345_67890_99999_n.jpg")
unrelated_domain = _PhotoImg(
    960, src="https://other.example" + media_path + media_file)
check("the viewer accepts a larger rendition of the same Facebook media file",
      bo._find_level6_photo_viewer_image(
          _PhotoPage([different_rendition, unrelated_domain, viewer_rendition]),
          expected_key=bo._level6_photo_key(grid_rendition), attempts=1)
      is viewer_rendition)

linked = _PhotoImg(400, href=(
    "https://www.facebook.com/photo/?fbid=123456&set=a.1&token=secret"))
linked_candidate = bo._list_level6_photos(_PhotoPage([linked]))[0]
check("Photos listing binds only the sanitized viewer photo ID",
      linked_candidate["viewer_url"] ==
      "https://www.facebook.com/photo/?fbid=123456" and
      "token" not in repr(linked_candidate), repr(linked_candidate))

with tempfile.TemporaryDirectory(prefix="l6-photo-cap-") as tmp:
    driver = bo.PlaywrightDriver(Path(tmp))
    # A selected viewer URL is a stable handle even if Facebook has already
    # virtualized the corresponding tile out of the Photos grid.
    unavailable = _PhotoImg(None, src="https://img.example/unavailable")
    driver._page = _PhotoPage([unavailable])
    viewer_info = {"width": 1080, "height": 1080,
                   "capture_mode": "photo_viewer"}
    driver._capture_photo_viewer = lambda url, path, expected_key="": viewer_info
    shot = str(Path(tmp) / "viewer.png")
    direct_info = driver.capture_level6_photo(
        {"index": 0, "key": bo._level6_photo_key(unavailable)}, shot,
        viewer_url="https://www.facebook.com/photo/?fbid=123456")
    check("a valid viewer capture survives a virtualized grid tile",
          direct_info == viewer_info and unavailable.shots == [],
          f"info={direct_info!r} shots={unavailable.shots!r}")

    # A slow viewer falls back only when the same photo ID is still attached
    # to the original grid slot; a reordered slot remains fail-closed.
    driver = bo.PlaywrightDriver(Path(tmp))
    grid_photo = _PhotoImg(
        400, href="https://www.facebook.com/photo/?fbid=123456&set=a.1")
    driver._page = _PhotoPage([grid_photo])
    driver._capture_photo_viewer = lambda url, path, expected_key="": (_ for _ in ()).throw(
        TimeoutError("viewer timed out"))
    fallback_info = driver.capture_level6_photo(
        {"index": 0, "key": bo._level6_photo_key(grid_photo)}, shot,
        viewer_url="https://www.facebook.com/photo/?fbid=123456")
    check("viewer timeout falls back to the same verified grid photo",
          grid_photo.shots == [shot] and
          fallback_info["capture_mode"] == "grid_tile",
          f"shots={grid_photo.shots!r} info={fallback_info!r}")

    driver = bo.PlaywrightDriver(Path(tmp))
    other_photo = _PhotoImg(400, href="https://www.facebook.com/photo/?fbid=654321")
    moved_photo = _PhotoImg(400, href="https://www.facebook.com/photo/?fbid=123456")
    driver._page = _PhotoPage([other_photo, moved_photo])
    driver._capture_photo_viewer = lambda url, path, expected_key="": None
    driver.capture_level6_photo(
        {"index": 0, "key": bo._level6_photo_key(moved_photo)}, shot,
        viewer_url="https://www.facebook.com/photo/?fbid=123456")
    check("viewer fallback finds the selected photo after grid reorder",
          moved_photo.shots == [shot] and other_photo.shots == [],
          f"moved={moved_photo.shots!r} other={other_photo.shots!r}")

    driver._page = _PhotoPage([
        _PhotoImg(400, href="https://www.facebook.com/photo/?fbid=123456"),
        _PhotoImg(400, href="https://www.facebook.com/photo/?fbid=123456"),
    ])
    try:
        driver.capture_level6_photo(
            {"index": 0, "key": bo._level6_photo_key(
                driver._page._images[0])}, shot,
            viewer_url="https://www.facebook.com/photo/?fbid=123456")
        check("duplicate photo IDs fail closed", False, "no DriverError raised")
    except bo.DriverError as exc:
        check("duplicate photo IDs fail closed without capturing a tile",
              exc.code == "ordering_untrusted" and
              all(not image.shots for image in driver._page._images),
              f"code={exc.code!r}")

    driver = bo.PlaywrightDriver(Path(tmp))
    changed_photo = _PhotoImg(
        400, href="https://www.facebook.com/photo/?fbid=654321")
    driver._page = _PhotoPage([changed_photo])
    driver._capture_photo_viewer = lambda url, path, expected_key="": (_ for _ in ()).throw(
        TimeoutError("viewer timed out"))
    try:
        driver.capture_level6_photo(
            {"index": 0}, shot,
            viewer_url="https://www.facebook.com/photo/?fbid=123456")
        check("viewer timeout refuses a grid slot with a different photo ID",
              False, "no DriverError raised")
    except bo.DriverError as exc:
        check("viewer timeout refuses a grid slot with a different photo ID",
              exc.code == "ordering_untrusted" and changed_photo.shots == [],
              f"code={exc.code!r} shots={changed_photo.shots!r}")

    driver = bo.PlaywrightDriver(Path(tmp))
    # Facebook may rotate every part of the signed image URL between listing
    # and capture. The bounded grid slot, not URL identity, is the handle.
    moved = _PhotoImg(400, src="https://img.example/completely-new?token=2")
    chrome = _PhotoImg(300, src="https://img.example/chrome")
    driver._page = _PhotoPage([chrome, moved])
    shot = str(Path(tmp) / "moved.png")
    driver.capture_level6_photo(
        {"index": 1, "key": "an-intentionally-stale-fingerprint"}, shot)
    check("Photos capture uses the bounded slot despite URL rotation",
          moved.shots == [shot] and chrome.shots == [],
          f"moved={moved.shots!r} chrome={chrome.shots!r}")
    check("Photos capture expands to natural aspect then restores style",
          moved.style == "display:block" and len(moved.evaluations) == 2,
          f"style={moved.style!r} evals={len(moved.evaluations)}")
    check("Photos capture asks Facebook srcset for its largest display source",
          "setAttribute('sizes', '1600px')" in moved.evaluations[0][0] and
          "el.decode()" in moved.evaluations[0][0])

    class _FailingScreenshot(_PhotoImg):
        def screenshot(self, path=None, timeout=None):  # noqa: ARG002
            raise RuntimeError("screenshot failed")

    failing = _FailingScreenshot(400)
    driver._page = _PhotoPage([failing])
    try:
        driver.capture_level6_photo({"index": 0}, shot)
        check("style restores after a screenshot failure", False,
              "no RuntimeError raised")
    except RuntimeError:
        check("style restores after a screenshot failure",
              failing.style == "display:block" and
              len(failing.evaluations) == 2,
              f"style={failing.style!r} evals={len(failing.evaluations)}")

    unavailable = _PhotoImg(None, src="https://img.example/unavailable")
    driver._page = _PhotoPage([unavailable])
    try:
        driver.capture_level6_photo({"index": 0}, shot)
        check("an unavailable grid slot fails closed", False,
              "no DriverError raised")
    except bo.DriverError as exc:
        check("an unavailable grid slot fails closed",
              exc.code == "ordering_untrusted", f"code={exc.code!r}")


# ══ 6. the operation: newest selection + response contract ════════════

print("\nTest 6: the operation selects the NEWEST well-formed Weekly Six")


class FakeDriver:
    def __init__(self, candidates=None, final_url=PAGE, scan_error=None,
                 capture="write", capture_raises=False):
        self._candidates = list(candidates if candidates is not None
                                else [CAND0])
        self._final_url = final_url
        self._scan_error = scan_error
        self._capture = capture
        self._capture_raises = capture_raises
        self.navigated = []
        self.scan_calls = []
        self.captured = []
        self.screenshots = []

    def open(self):
        return None

    def close(self):
        return None

    def navigate(self, url):
        self.navigated.append(url)

    def current_url(self):
        return self._final_url

    def scan_level6_candidates(self, *, max_candidates=6, max_scrolls=8,
                               **kwargs):  # noqa: ARG002
        self.scan_calls.append({"max_candidates": max_candidates,
                                "max_scrolls": max_scrolls})
        if self._scan_error is not None:
            raise self._scan_error
        return [dict(c) for c in self._candidates]

    def scan_level6_photos(self, *, max_candidates=6):
        self.scan_calls.append({"max_candidates": max_candidates})
        if self._scan_error is not None:
            raise self._scan_error
        return [dict(c) for c in self._candidates]

    def capture_level6_candidate(self, descriptor, path):
        self.captured.append(dict(descriptor))
        self.screenshots.append(path)
        if self._capture_raises:
            if isinstance(self._capture_raises, Exception):
                raise self._capture_raises
            raise RuntimeError("element capture blew up")
        if self._capture == "write":
            Path(path).parent.mkdir(parents=True, exist_ok=True)
            Path(path).write_bytes(b"\x89PNG\r\n\x1a\nfake")

    def level6_photo_viewer_target(self, descriptor):  # noqa: ARG002
        return "https://www.facebook.com/photo/?fbid=123456"

    def capture_level6_photo(self, descriptor, path, viewer_url=""):
        self.capture_level6_candidate(descriptor, path)
        self.viewer_url = viewer_url


def ocr_sequence(items):
    """An ocr_runner that yields pre-scripted results, one per capture."""
    stream = list(items)

    def runner(path):  # noqa: ARG001
        if not stream:
            return ("", False)
        item = stream.pop(0)
        if isinstance(item, tuple):
            return item
        if isinstance(item, Exception):
            raise item
        return (item, False)

    return runner


def run_op(driver=None, proto=None, ocr_runner=None,
           allowlist=("facebook.com",), root=None, **kwargs):
    driver = FakeDriver() if driver is None else driver
    proto = bo.FakeProto() if proto is None else proto
    ocr_runner = ocr_runner or ocr_sequence([VALID_OCR])
    return l6.run_level6_weekly(driver, proto, root=root,
                                allowlist=list(allowlist),
                                ocr_runner=ocr_runner, **kwargs)


def all_cleaned(driver):
    return bool(driver.screenshots) and all(
        not os.path.exists(p) for p in driver.screenshots)


with tempfile.TemporaryDirectory(prefix="l6-op-") as root:
    driver = FakeDriver(candidates=[CAND0, CAND1, CAND2])
    proto = bo.FakeProto()
    res = run_op(driver=driver, proto=proto, root=root)
    payload = res["level6_weekly"]
    check("status is a clean no_changes", res["status"] == "no_changes",
          f"{res!r}")
    check("the NEWEST candidate (index 0) was selected",
          payload["scan_index"] == 0 and payload["post_ref"], f"{payload!r}")
    check("only the selected candidate was captured (no wasted work)",
          [c["index"] for c in driver.captured] == [0], f"{driver.captured!r}")
    check("candidates_scanned is 1", payload["candidates_scanned"] == 1)
    check("browser_artifacts is empty (no image metadata crosses)",
          res["browser_artifacts"] == [], f"{res['browser_artifacts']!r}")
    check("final_response carries NO page text", res["final_response"] == "",
          f"{res['final_response']!r}")
    check("no .png reference anywhere in the response",
          ".png" not in json.dumps(res), f"{json.dumps(res)[:200]!r}")
    check("structured OCR text is returned",
          payload["ocr_text"] == VALID_OCR, f"{payload['ocr_text']!r}")
    check("ocr_engine is recorded", payload["ocr_engine"] == "tesseract")
    check("ocr_truncated is False", payload["ocr_truncated"] is False)
    check("marker metadata is present", payload["marker"] == MARKER)
    check("pinned page recorded", payload["page_url"] == PAGE)
    check("Photos page metadata preserved", payload["permalink"] == PAGE)
    check("only the granted read-only ops are announced",
          proto.operations == ["browser.navigate", "browser.read",
                               "browser.screenshot", "browser.navigate"],
          f"{proto.operations!r}")
    check("navigation used the PINNED url", driver.navigated == [PAGE],
          f"{driver.navigated!r}")
    check("the candidate cap was passed to the Photos driver",
          driver.scan_calls == [{"max_candidates": l6.MAX_CANDIDATES}],
          f"{driver.scan_calls!r}")
    check("the PNG was cleaned up after OCR", all_cleaned(driver),
          f"shots={driver.screenshots!r}")


print("\nTest 7: the marker is NOT in the caption/DOM — only in the image OCR")


with tempfile.TemporaryDirectory(prefix="l6-op-") as root:
    # The driver is asked for candidates with NO marker argument at all: the
    # operation must never rely on DOM text to find the post.
    driver = FakeDriver(candidates=[CAND0])
    res = run_op(driver=driver, ocr_runner=ocr_sequence([VALID_OCR]), root=root)
    check("discovery succeeds with the marker present ONLY in the OCR",
          res["status"] == "no_changes", f"{res!r}")
    check("the driver was never handed the marker for DOM matching",
          set(driver.scan_calls[0]) == {"max_candidates"},
          f"{driver.scan_calls!r}")


print("\nTest 8: newer non-Weekly-Six posts are skipped (bounded) then found")


with tempfile.TemporaryDirectory(prefix="l6-op-") as root:
    driver = FakeDriver(candidates=[CAND0, CAND1])
    res = run_op(driver=driver,
                 ocr_runner=ocr_sequence([ORDINARY_OCR, VALID_OCR]), root=root)
    payload = res["level6_weekly"]
    check("an ordinary newer post is skipped for the weekly-six below it",
          payload["scan_index"] == 1 and payload["candidates_scanned"] == 2,
          f"{payload!r}")
    check("both candidates were captured, in order",
          [c["index"] for c in driver.captured] == [0, 1], f"{driver.captured!r}")
    check("both PNGs were cleaned up", all_cleaned(driver),
          f"shots={driver.screenshots!r}")


print("\nTest 9: bounded scanning — the cap is enforced")


with tempfile.TemporaryDirectory(prefix="l6-op-") as root:
    ten = [{"index": i,
            "permalink": f"https://www.facebook.com/level6training/posts/{i}"}
           for i in range(10)]
    driver = FakeDriver(candidates=ten)
    # The only valid post sits past the default cap -> never reached.
    res = run_op(driver=driver, root=root,
                 ocr_runner=ocr_sequence([ORDINARY_OCR] * 7 + [VALID_OCR]))
    check("a valid post beyond the cap is not found (bounded scan)",
          res["level6_weekly"]["error_code"] == "no_candidate",
          f"{res['level6_weekly']!r}")
    check("capture is bounded to exactly MAX_CANDIDATES",
          len(driver.captured) == l6.MAX_CANDIDATES, f"{len(driver.captured)}")
    check("every bounded PNG was cleaned up", all_cleaned(driver))

    driver = FakeDriver(candidates=ten)
    res = run_op(driver=driver, root=root, max_candidates=3,
                 ocr_runner=ocr_sequence([ORDINARY_OCR] * 3 + [VALID_OCR]))
    check("a caller-side (test) cap of 3 is honoured",
          len(driver.captured) == 3, f"{driver.captured!r}")


print("\nTest 10: a malformed NEWER post is refused — never an older valid one")

with tempfile.TemporaryDirectory(prefix="l6-op-") as root:
    driver = FakeDriver(candidates=[CAND0, CAND1])
    partial = "\n".join([
        "THE WEEKLY SIX", "WEEK OF 09.14.26",
        "Monday 09.14 >> BACK SQUAT",
        "Tuesday 09.15 >> FRONT SQUAT",
        "Wednesday 09.16 >> DEADLIFT",
        "Friday 09.18 >> BENCH PRESS",
        "Saturday 09.19 >> CARDIO MAYHEM",
    ])
    def read_partial(_path):
        return l6.canonicalize_weekly_ocr(partial, ""), False

    res = run_op(driver=driver, root=root, ocr_runner=read_partial)
    payload = res["level6_weekly"]
    check("only the printed week's readable dates leave the failed capture",
          res["status"] == "error" and payload["error_code"] == "workout_rows_5"
          and payload["partial_week"] == "2026-09-14"
          and payload["partial_workouts"] == {
              "2026-09-14": "BACK SQUAT", "2026-09-15": "FRONT SQUAT",
              "2026-09-16": "DEADLIFT", "2026-09-18": "BENCH PRESS",
              "2026-09-19": "CARDIO MAYHEM",
          }
          and "ocr_text" not in payload and not res["browser_artifacts"])
    check("a partial result remains on the newest capture",
          [c["index"] for c in driver.captured] == [0] and all_cleaned(driver))
    partial = "\n".join(partial.splitlines()[:3] + partial.splitlines()[-1:])
    driver = FakeDriver(candidates=[CAND0, CAND1])
    res = run_op(driver=driver, root=root, ocr_runner=read_partial)
    payload = res["level6_weekly"]
    check("two nonadjacent workouts retain dates without borrowing another post",
          res["status"] == "error" and payload["error_code"] == "workout_rows_2"
          and payload.get("partial_workouts") == {
              "2026-09-14": "BACK SQUAT", "2026-09-19": "CARDIO MAYHEM"}
          and len(driver.captured) == 1 and all_cleaned(driver))



with tempfile.TemporaryDirectory(prefix="l6-op-") as root:
    driver = FakeDriver(candidates=[CAND0, CAND1])
    res = run_op(driver=driver, root=root,
                 ocr_runner=ocr_sequence([MALFORMED_OCR, VALID_OCR]))
    check("a malformed newest Weekly Six fails closed",
          res["level6_weekly"]["error_code"] == "malformed_newest",
          f"{res['level6_weekly']!r}")
    check("the message says the newest post is not well formed",
          "not well formed" in res["errors"][0], f"{res['errors']!r}")
    check("the OLDER valid post is never even captured",
          [c["index"] for c in driver.captured] == [0], f"{driver.captured!r}")
    check("the malformed candidate PNG was cleaned up", all_cleaned(driver))


print("\nTest 11: an AMBIGUOUS newest post is refused")


with tempfile.TemporaryDirectory(prefix="l6-op-") as root:
    driver = FakeDriver(candidates=[CAND0, CAND1])
    res = run_op(driver=driver, root=root,
                 ocr_runner=ocr_sequence([AMBIGUOUS_OCR, VALID_OCR]))
    check("an ambiguous newest candidate fails closed",
          res["level6_weekly"]["error_code"] == "ambiguous",
          f"{res['level6_weekly']!r}")
    check("the message says the newest candidates are ambiguous",
          "ambiguous" in res["errors"][0], f"{res['errors']!r}")
    check("the older valid post is never captured",
          [c["index"] for c in driver.captured] == [0], f"{driver.captured!r}")
    check("the ambiguous candidate PNG was cleaned up", all_cleaned(driver))


# ══ 7. failure codes, denials, cleanup ════════════════════════════════

print("\nTest 12: no candidate / ordering / page identity")


with tempfile.TemporaryDirectory(prefix="l6-op-") as root:
    driver = FakeDriver(candidates=[])
    res = run_op(driver=driver, root=root)
    check("no visible candidates -> no_candidate",
          res["level6_weekly"]["error_code"] == "no_candidate",
          f"{res['level6_weekly']!r}")
    check("the no-candidate message names the marker",
          MARKER in res["errors"][0], f"{res['errors']!r}")
    check("no candidate -> nothing captured", driver.captured == [])

    # Visible posts, but none is a Weekly Six -> no_candidate after the scan.
    driver = FakeDriver(candidates=[CAND0, CAND1])
    res = run_op(driver=driver, root=root,
                 ocr_runner=ocr_sequence([ORDINARY_OCR, ORDINARY_OCR]))
    check("no credible candidate -> no_candidate",
          res["level6_weekly"]["error_code"] == "no_candidate")
    check("the non-credible PNGs were all cleaned up", all_cleaned(driver))

    driver = FakeDriver(scan_error=bo.DriverError("feed moved",
                                                  code="ordering_untrusted"))
    res = run_op(driver=driver, root=root)
    check("an untrustworthy feed order fails closed",
          res["level6_weekly"]["error_code"] == "ordering_untrusted",
          f"{res['level6_weekly']!r}")

    class ForeignDriverError(Exception):
        """Models browser_operator executed as __main__ in production."""
        code = "ordering_untrusted"

    driver = FakeDriver(scan_error=ForeignDriverError("must not leak"))
    res = run_op(driver=driver, root=root)
    check("foreign DriverError class preserves its structured code",
          res["level6_weekly"]["error_code"] == "ordering_untrusted",
          f"{res['level6_weekly']!r}")
    check("foreign DriverError message is not exposed",
          "must not leak" not in json.dumps(res), json.dumps(res)[:300])

    driver = FakeDriver(scan_error=RuntimeError("boom"))
    res = run_op(driver=driver, root=root)
    check("a generic scan error -> locate_failed",
          res["level6_weekly"]["error_code"] == "locate_failed",
          f"{res['level6_weekly']!r}")
    check("generic scan diagnostic exposes only phase + exception class",
          res["errors"] == ["photos_list:RuntimeError"],
          f"{res['errors']!r}")
    leaked = json.dumps(res)
    check("generic scan diagnostic leaks no exception detail or artifact",
          all(token not in leaked for token in (
              "boom", "scontent", "/tmp/", ".png", "<html", "OCR text")),
          leaked[:300])

    driver = FakeDriver(final_url="https://www.facebook.com/login/?next=/x")
    res = run_op(driver=driver, root=root)
    check("login wall -> page_identity",
          res["level6_weekly"]["error_code"] == "page_identity")

    proto = bo.FakeProto()
    driver = FakeDriver(final_url="https://evil.example/x")
    res = run_op(driver=driver, proto=proto, root=root)
    check("foreign origin -> page_identity",
          res["level6_weekly"]["error_code"] == "page_identity")
    check("no read/capture after a failed identity check",
          proto.operations == ["browser.navigate"], f"{proto.operations!r}")


print("\nTest 13: per-operation denial stops before any later op")


with tempfile.TemporaryDirectory(prefix="l6-op-") as root:
    driver, proto = FakeDriver(), bo.FakeProto(allow=set())
    res = run_op(driver=driver, proto=proto, root=root)
    check("navigate denial -> navigate_denied",
          res["level6_weekly"]["error_code"] == "navigate_denied")
    check("navigate denial stops immediately",
          proto.operations == ["browser.navigate"], f"{proto.operations!r}")

    driver = FakeDriver()
    proto = bo.FakeProto(allow={"browser.navigate"})
    res = run_op(driver=driver, proto=proto, root=root)
    check("read denial -> read_denied",
          res["level6_weekly"]["error_code"] == "read_denied")
    check("read denial announces only navigate+read",
          proto.operations == ["browser.navigate", "browser.read"],
          f"{proto.operations!r}")

    driver = FakeDriver()
    proto = bo.FakeProto(allow={"browser.navigate", "browser.read"})
    res = run_op(driver=driver, proto=proto, root=root)
    check("screenshot denial -> screenshot_denied",
          res["level6_weekly"]["error_code"] == "screenshot_denied")
    check("screenshot denial never captures",
          driver.screenshots == [], f"{driver.screenshots!r}")

    driver = FakeDriver()
    proto = bo.FakeProto()
    res = run_op(driver=driver, proto=proto, root=root)
    check("photo viewer navigation uses its sanitized Facebook URL",
          proto.operation_targets[-1] ==
          "https://www.facebook.com/photo/?fbid=123456",
          repr(proto.operation_targets))
    check("the selected photo viewer URL reaches only the browser driver",
          driver.viewer_url == proto.operation_targets[-1],
          repr(getattr(driver, "viewer_url", None)))

    res = run_op(allowlist=(), root=root)
    check("empty allowlist -> not_allowlisted",
          res["level6_weekly"]["error_code"] == "not_allowlisted")


print("\nTest 14: capture + OCR failure paths, all cleaned up")


with tempfile.TemporaryDirectory(prefix="l6-op-") as root:
    driver = FakeDriver(capture_raises=True)
    res = run_op(driver=driver, root=root)
    check("capture failure -> capture_failed",
          res["level6_weekly"]["error_code"] == "capture_failed")
    check("a failed capture leaves no PNG behind", all_cleaned(driver))

    class ForeignCaptureError(Exception):
        code = "ordering_untrusted"

    driver = FakeDriver(capture_raises=ForeignCaptureError("must not leak"))
    res = run_op(driver=driver, root=root)
    check("foreign capture error preserves its structured code",
          res["level6_weekly"]["error_code"] == "ordering_untrusted",
          f"{res['level6_weekly']!r}")
    check("foreign capture error message is not exposed",
          "must not leak" not in json.dumps(res), json.dumps(res)[:300])

    driver = FakeDriver(capture="none")
    res = run_op(driver=driver, root=root)
    check("capture produced no file -> capture_missing",
          res["level6_weekly"]["error_code"] == "capture_missing")

    def boom(path):  # noqa: ARG001
        raise l6.Level6OcrError("ocr_timeout", "the OCR engine exceeded its budget")

    driver = FakeDriver()
    res = run_op(driver=driver, ocr_runner=boom, root=root)
    check("OCR timeout -> ocr_timeout",
          res["level6_weekly"]["error_code"] == "ocr_timeout")
    check("the PNG was cleaned up after an OCR failure", all_cleaned(driver))

    driver = FakeDriver()
    res = run_op(driver=driver,
                 ocr_runner=ocr_sequence([l6.Level6OcrError("ocr_unavailable",
                                                           "no engine")]),
                 root=root)
    check("OCR unavailable -> ocr_unavailable",
          res["level6_weekly"]["error_code"] == "ocr_unavailable")
    check("the PNG was cleaned up after OCR unavailability", all_cleaned(driver))

    driver = FakeDriver()
    res = run_op(driver=driver, ocr_runner=ocr_sequence([RuntimeError("x")]),
                 root=root)
    check("a non-OCR exception in the runner -> ocr_failed",
          res["level6_weekly"]["error_code"] == "ocr_failed")
    check("the PNG was cleaned up after a generic OCR failure",
          all_cleaned(driver))

    driver = FakeDriver()
    res = run_op(driver=driver,
                 ocr_runner=ocr_sequence([(VALID_OCR, True)]), root=root)
    check("oversize/truncated OCR fails closed (ocr_truncated)",
          res["level6_weekly"]["error_code"] == "ocr_truncated",
          f"{res['level6_weekly']!r}")
    check("the truncated candidate PNG was cleaned up", all_cleaned(driver))


# ══ 8. operator integration: spec, preflight, run_actions routing ═════

print("\nTest 15: operator integration — spec, preflight, run_actions routing")

import host_allowlist  # noqa: E402 — the host's own defense-in-depth preflight

spec_text = json.dumps({"level6_weekly": True, "url": PAGE})
actions = bo.parse_spec(spec_text)
check("parse_spec yields the single fixed-purpose action",
      actions == [{"action": "level6_weekly", "url": PAGE}], f"{actions!r}")
check("parse_spec accepts the Level 6 photos URL (the pinned page)",
      bo.parse_spec(json.dumps({
          "level6_weekly": True,
          "url": "https://www.facebook.com/level6training/photos"}))
      == [{"action": "level6_weekly", "url": PAGE}])

for bad, why in (
    (json.dumps({"level6_weekly": False, "url": PAGE}), "flag not True"),
    (json.dumps({"level6_weekly": True,
                 "url": "https://www.facebook.com/level6training/"}),
     "the OLD timeline url is no longer accepted"),
    (json.dumps({"level6_weekly": True,
                 "url": "https://www.facebook.com/level6training/photos/"}),
     "photos url must match exactly (trailing slash rejected)"),
    (json.dumps({"level6_weekly": True,
                 "url": "https://www.facebook.com/level6training/photos?x=1"}),
     "photos url must match exactly (query rejected)"),
    (json.dumps({"level6_weekly": True,
                 "url": "https://evil.example/level6training/photos"}),
     "arbitrary origin"),
    (json.dumps({"level6_weekly": True, "url": "https://evil.example/x"}),
     "caller-supplied url"),
    (json.dumps({"level6_weekly": True, "url": PAGE, "date": "2026-09-21"}),
     "caller-supplied date"),
    (json.dumps({"level6_weekly": True, "url": PAGE, "max_candidates": 99}),
     "caller-supplied cap"),
    (json.dumps({"level6_weekly": True, "url": PAGE, "actions": []}),
     "extra actions key"),
):
    try:
        bo.parse_spec(bad)
        check(f"rejected spec ({why})", False, "no SpecError raised")
    except bo.SpecError:
        check(f"rejected spec ({why})", True)

check("cloud preflight allows the pinned page when allowlisted",
      bo.preflight(spec_text, ["facebook.com"]) == (True, ""))
allowed, reason = bo.preflight(spec_text, ["example.com"])
check("cloud preflight blocks the pinned page when not allowlisted",
      allowed is False and "allowlist" in reason, f"{reason!r}")
check("host preflight allows the pinned page when allowlisted",
      host_allowlist.preflight(spec_text, ["facebook.com"]) == (True, ""))
allowed, reason = host_allowlist.preflight(spec_text, ["example.com"])
check("host preflight blocks the pinned page when not allowlisted",
      allowed is False, f"{reason!r}")

real_weekly_ocr = l6.run_weekly_ocr
with tempfile.TemporaryDirectory(prefix="l6-run-") as root:
    l6.run_weekly_ocr = lambda path, **kw: (VALID_OCR, False)
    try:
        driver = FakeDriver(candidates=[CAND0])
        proto = bo.FakeProto()
        routed = bo.run_actions(
            [{"action": "level6_weekly", "url": PAGE}], driver,
            root=root, allowlist=["facebook.com"], proto=proto)
    finally:
        l6.run_weekly_ocr = real_weekly_ocr
check("run_actions routes the level6 action to the fixed operation",
      isinstance(routed.get("level6_weekly"), dict)
      and routed["level6_weekly"]["ocr_text"] == VALID_OCR, f"{routed!r}")
check("run_actions keeps image paths off the result",
      routed["browser_artifacts"] == [] and ".png" not in json.dumps(routed),
      f"{routed!r}")
check("run_actions cleaned the candidate PNG",
      all_cleaned(driver), f"shots={driver.screenshots!r}")


# ══ 9. the safe fixed Photos-element capture path (replacement regressions) ══

print("\nTest 16: fixed Photos-element capture — no download, no second browser")

_SAFE_SOURCE = Path(l6.__file__).read_text(encoding="utf-8")
_FORBIDDEN = ("urllib.request", "urlretrieve", "urlopen", "socket.socket",
              "sync_playwright", "PlaywrightDriver(", "requests.get",
              "requests.post")
check("(no raw URL download) the operation source has NO network primitive",
      not any(tok in _SAFE_SOURCE for tok in _FORBIDDEN),
      f"found={[t for t in _FORBIDDEN if t in _SAFE_SOURCE]!r}")


class BareDriver:
    """An UNauthorised driver: navigate only, NO fixed candidate API.

    The operation must fail closed against this — never reach for a transport
    of its own (a raw-URL fetch, a fresh browser session, an OCR-only shortcut).
    """

    def __init__(self, with_scan=True, with_capture=True):
        self._with_scan = with_scan
        self._with_capture = with_capture
        self.navigated = []

    def navigate(self, url):
        self.navigated.append(url)

    def current_url(self):
        return PAGE

    def scan_level6_photos(self, **kwargs):  # noqa: ARG002
        if not self._with_scan:
            raise AttributeError("scan_level6_photos")
        return [dict(CAND0)]

    def capture_level6_photo(self, descriptor, path):  # noqa: ARG002
        if not self._with_capture:
            raise AttributeError("capture_level6_photo")
        Path(path).parent.mkdir(parents=True, exist_ok=True)
        Path(path).write_bytes(b"\x89PNG\r\n\x1a\nx")


with tempfile.TemporaryDirectory(prefix="l6-safe-") as root:
    # (no independent browser) With a scripted OCR runner the operation must
    # spawn NOTHING: no second Playwright/Chromium, no subprocess at all.
    real_popen = l6.subprocess.Popen
    spawned = []

    def _spy_popen(*args, **kwargs):
        spawned.append(args)
        return real_popen(*args, **kwargs)

    l6.subprocess.Popen = _spy_popen
    try:
        driver = FakeDriver()
        res = run_op(driver=driver, root=root,
                     ocr_runner=ocr_sequence([VALID_OCR]))
    finally:
        l6.subprocess.Popen = real_popen
    check("(no independent browser) nothing is spawned off the OCR path",
          spawned == [] and res["status"] == "no_changes",
          f"spawned={spawned!r} {res!r}")

    # (existing authorized driver required) A driver missing the fixed
    # candidate API fails closed — the operation never substitutes its own.
    res = run_op(driver=BareDriver(with_scan=False), root=root)
    check("(driver required) missing candidate API -> locate_failed",
          res["level6_weekly"]["error_code"] == "locate_failed",
          f"{res['level6_weekly']!r}")
    res = run_op(driver=BareDriver(with_capture=False), root=root)
    check("(driver required) missing element capture -> capture_failed",
          res["level6_weekly"]["error_code"] == "capture_failed",
          f"{res['level6_weekly']!r}")

    # (no raw URL download) A raw image URL in a descriptor is never forwarded
    # to or fetched by the operation: only the fixed index/permalink descriptor
    # crosses into the driver, and the raw URL never reaches the result.
    cand_with_url = {"index": 0, "permalink": CAND0["permalink"],
                     "image_url": "https://scontent.example/raw.jpg"}
    driver = FakeDriver(candidates=[cand_with_url])
    res = run_op(driver=driver, root=root)
    check("(no raw URL download) a descriptor's raw image URL is dropped",
          len(driver.captured) == 1 and "image_url" not in driver.captured[0],
          f"{driver.captured!r}")
    check("(no raw URL download) the raw URL never reaches the result",
          "raw.jpg" not in json.dumps(res), f"{json.dumps(res)[:200]!r}")

    # (no generic text-only result) The marker alone is NOT a valid post: it is
    # refused, and a success always carries the REAL OCR text + no page text.
    driver = FakeDriver()
    res = run_op(driver=driver, root=root,
                 ocr_runner=ocr_sequence(["Level 6 Training\n" + MARKER]))
    check("(no generic result) marker-only OCR is refused (malformed_newest)",
          res["level6_weekly"]["error_code"] == "malformed_newest",
          f"{res['level6_weekly']!r}")
    check("(no generic result) a failure fabricates no OCR/marker payload",
          res["final_response"] == ""
          and "ocr_text" not in res["level6_weekly"],
          f"{res!r}")

    driver = FakeDriver()
    res = run_op(driver=driver, root=root)
    check("(no generic result) a success carries the REAL OCR text",
          res["level6_weekly"]["ocr_text"] == VALID_OCR
          and res["level6_weekly"]["ocr_text"] != MARKER,
          f"{res['level6_weekly']!r}")
    check("(no generic result) a success returns no page text / artifact",
          res["final_response"] == "" and res["browser_artifacts"] == [],
          f"{res!r}")


# ── Summary ───────────────────────────────────────────────────────────
print("\n" + ("ALL TESTS PASSED" if not failures
              else f"{len(failures)} FAILURE(S): {failures}"))
sys.exit(1 if failures else 0)
