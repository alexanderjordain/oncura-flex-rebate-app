"""Tests for the Weekly Submissions Goals report - validates the hand-checked draft
and proves every date/period number is derived from the run date (no fixed artifacts)."""
import datetime as dt

import pytest

from core import submissions_goals as sg

# Illustrative counts through Friday 11/20 (the submitted-basis hand-built draft figures).
# compute() is basis-agnostic - it prorates whatever counts it is handed - so these still
# exercise the target/variance/per-day math regardless of the finalized vs submitted basis.
NOV_ACTUALS = {"abd_mtd": 1331, "card_mtd": 626, "abd_ytd": 18421, "card_ytd": 9163}


def test_as_of_is_preceding_friday_for_any_weekday():
    # Monday 11/23 -> Friday 11/20; every other weekday that week -> same Friday.
    assert sg.as_of_friday(dt.date(2026, 11, 23)) == dt.date(2026, 11, 20)
    assert sg.as_of_friday(dt.date(2026, 11, 30)) == dt.date(2026, 11, 27)
    assert sg.as_of_friday(dt.date(2026, 12, 7)) == dt.date(2026, 12, 4)
    assert sg.as_of_friday(dt.date(2027, 1, 4)) == dt.date(2027, 1, 1)


def test_november_matches_hand_verified_draft():
    d = sg.compute(dt.date(2026, 11, 20), NOV_ACTUALS)
    assert (d["total"], d["done"], d["left"]) == (19, 15, 4)   # Thanksgiving 11/26-27 off
    # Rows carry a 6th (median business-hour turnaround) and 7th (SLA fraction) element; both
    # None here since these counts-only actuals carry no turnaround timestamps.
    assert d["month_rows"] == [
        ("Abdominal", 1331, 1494, -163, 1892, None, None),
        ("Cardiac",    626,  879, -253, 1113, None, None),
        ("Total",     1957, 2373, -416, 3005, None, None),
    ]
    assert d["ytd_rows"] == [
        ("Abdominal", 18421, 20352, -1931, 22782, None, None),
        ("Cardiac",    9163, 11844, -2681, 13233, None, None),
        ("Total",     27584, 32196, -4612, 36015, None, None),
    ]


def test_full_year_goal_sums():
    assert sg._full_year_goal(2026, "abdominal") == 22782
    assert sg._full_year_goal(2026, "cardiac") == 13233


def test_period_and_targets_move_with_run_date():
    # A later run date yields a different as-of, working-day progress, and target -
    # the proof there are no baked-in period numbers.
    nov = sg.compute(dt.date(2026, 11, 20), NOV_ACTUALS)
    dec = sg.compute(dt.date(2026, 12, 4), NOV_ACTUALS)
    assert (dec["total"], dec["done"]) == (21, 4)          # Dec: 23 weekdays - 12/24 & 12/25
    assert dec["month_rows"][0][2] == round(2032 * 4 / 21)  # Dec abd target to date = 387
    assert dec["month_rows"][0][2] != nov["month_rows"][0][2]
    # YTD target in December includes all of Jan-Nov in full plus the Dec proration.
    assert dec["ytd_rows"][0][2] == sg._ytd_goal(2026, 12, "abdominal") + round(2032 * 4 / 21)


def test_holidays_reduce_working_days():
    # November has 21 weekdays; Thanksgiving (11/26, 11/27) drops it to 19.
    assert len(sg.month_workdays(2026, 11)) == 19


def test_year_working_days_for_per_day_pace():
    # Per-day rates divide by working days: full year 2026 = 253 (two Dec closures);
    # through Fri 11/20 = Jan-Oct in full plus the 15 November working days done = 228.
    assert sg.year_workdays(2026) == 253
    assert sg.year_workdays_through(dt.date(2026, 11, 20)) == 228
    d = sg.compute(dt.date(2026, 11, 20), NOV_ACTUALS)
    assert (d["ydone"], d["ytotal"]) == (228, 253)


def test_missing_year_schedule_raises_not_guesses():
    # A year with no schedule must raise, never silently guess a goal. Pinned to a far
    # sentinel year so adding each real year's schedule doesn't retire the guard.
    with pytest.raises(KeyError):
        sg.compute(dt.date(2099, 1, 1), NOV_ACTUALS)   # no 2099 schedule will ever be loaded


def test_count_actuals_definition():
    # Validated method (finalized basis): count by FINALIZED date, Finalized/Corrected only,
    # per-case primary, echo (echocardiogram) outranks abdominal, ECG/other count for neither.
    # A case is placed in the month/year its read was finalized, NOT when it was submitted.
    as_of = dt.date(2026, 11, 20)
    recs = [
        {"fin": dt.date(2026, 11, 10), "status": "Finalized", "cats": {"echo": 1, "abdominal": 1}},  # cardiac
        {"fin": dt.date(2026, 11, 12), "status": "Finalized", "cats": {"abdominal": 1}},             # abd
        {"fin": dt.date(2026, 11, 13), "status": "Corrected", "cats": {"abdominal": 2}},             # abd (once)
        # Submitted in October but FINALIZED in November -> counts in November (the whole point).
        {"sub": dt.date(2026, 10, 29), "fin": dt.date(2026, 11, 12), "status": "Finalized",
         "cats": {"abdominal": 1}},                                                                  # abd (cross-in)
        # Submitted in-period but NOT yet finalized -> excluded (no finalized date).
        {"sub": dt.date(2026, 11, 18), "fin": None, "status": "Created", "cats": {"abdominal": 1}},  # excluded: unfinalized
        {"fin": dt.date(2026, 11, 15), "status": "Cancelled", "cats": {"echo": 1}},                  # excluded: cancelled
        {"fin": dt.date(2026, 11, 16), "status": "Finalized", "cats": {"other": 1}},                 # neither
        {"fin": dt.date(2026, 3, 5),   "status": "Finalized", "cats": {"abdominal": 1}},             # abd YTD only
        {"fin": dt.date(2026, 11, 25), "status": "Finalized", "cats": {"abdominal": 1}},             # excluded: after as_of
        {"fin": dt.date(2025, 12, 30), "status": "Finalized", "cats": {"abdominal": 1}},             # excluded: prior year
    ]
    got = sg.count_actuals(recs, as_of)
    assert {k: got[k] for k in ("abd_mtd", "card_mtd", "abd_ytd", "card_ytd")} == {
        "abd_mtd": 3, "card_mtd": 1, "abd_ytd": 4, "card_ytd": 1}
    assert "tat" in got  # turnaround present (empty lists here: records carry no timestamps)


def test_business_hours_clock():
    # The Specialist Console turnaround clock: Mon-Fri 8am-6pm Central, NO holiday exclusion,
    # measured on naive-UTC timestamps (Nov = CST = UTC-6). Overnight and weekend waits do not
    # count. UTC 14:00 -> 08:00 CT.
    def u(mon, day, hour):           # naive UTC, as opd_api._parse_dt yields
        return dt.datetime(2026, mon, day, hour)
    # Tue 08:00 CT -> 10:00 CT = 2.0 business hours.
    assert sg._business_hours(u(11, 10, 14), u(11, 10, 16)) == pytest.approx(2.0)
    # Fri 17:00 CT -> Mon 09:00 CT: Fri 17-18 (1h) + weekend skipped + Mon 08-09 (1h) = 2.0.
    assert sg._business_hours(u(11, 13, 23), u(11, 16, 15)) == pytest.approx(2.0)
    # Holidays are NOT excluded (matches the console): Thanksgiving Thu 11/26 08:00->10:00 = 2.0.
    assert sg._business_hours(u(11, 26, 14), u(11, 26, 16)) == pytest.approx(2.0)
    # The window ends at 6pm: a case running to 19:00 CT only accrues to 18:00.
    # Thu 08:00 CT -> 19:00 CT = 10.0 business hours (08-18), not 11.
    assert sg._business_hours(u(11, 12, 14), u(11, 13, 1)) == pytest.approx(10.0)
    # Finalized before submitted -> None; missing timestamp -> None.
    assert sg._business_hours(u(11, 10, 16), u(11, 10, 14)) is None
    assert sg._business_hours(None, u(11, 10, 14)) is None


def test_turnaround_median_sla_and_rows():
    # Turnaround = business hours submitted -> finalized over cases FINALIZED in the period
    # (so the count basis and the turnaround basis agree). Reported as a MEDIAN plus the share
    # within the 12-business-hour SLA. Period buckets are driven by the finalized date.
    as_of = dt.date(2026, 11, 20)

    def u(mon, day, hour):           # naive UTC (UTC 14:00 -> 08:00 CT in Nov)
        return dt.datetime(2026, mon, day, hour)

    recs = [
        # Nov abdominal: 2bh, 4bh, and a 26bh case (Tue 08:00 -> Thu 14:00) over the SLA.
        {"fin": dt.date(2026, 11, 10), "status": "Finalized", "cats": {"abdominal": 1},
         "sub_ts": u(11, 10, 14), "fin_ts": u(11, 10, 16)},          # 08->10 CT = 2bh
        {"fin": dt.date(2026, 11, 11), "status": "Finalized", "cats": {"abdominal": 1},
         "sub_ts": u(11, 11, 14), "fin_ts": u(11, 11, 18)},          # 08->12 CT = 4bh
        {"fin": dt.date(2026, 11, 12), "status": "Finalized", "cats": {"abdominal": 1},
         "sub_ts": u(11, 10, 14), "fin_ts": u(11, 12, 20)},          # Tue08->Thu14 = 26bh (8-18)
        # Nov cardiac: Wed 09:00 -> 15:00 CT = 6bh.
        {"fin": dt.date(2026, 11, 11), "status": "Finalized", "cats": {"echo": 1},
         "sub_ts": u(11, 11, 15), "fin_ts": u(11, 11, 21)},
        # March abdominal (YTD only): Thu 08:00 -> 17:00 CT = 9bh.
        {"fin": dt.date(2026, 3, 5), "status": "Finalized", "cats": {"abdominal": 1},
         "sub_ts": u(3, 5, 14), "fin_ts": u(3, 5, 23)},
        # negative span ignored for turnaround (still a finalized Nov abdominal case for counts)
        {"fin": dt.date(2026, 11, 11), "status": "Finalized", "cats": {"abdominal": 1},
         "sub_ts": u(11, 11, 16), "fin_ts": u(11, 11, 14)},
    ]
    out = sg.count_actuals(recs, as_of)
    assert sorted(out["tat"]["abdominal"]["mtd"]) == [2.0, 4.0, 26.0]
    assert sorted(out["tat"]["abdominal"]["ytd"]) == [2.0, 4.0, 9.0, 26.0]
    assert out["tat"]["cardiac"]["mtd"] == [6.0]

    d = sg.compute(as_of, out)
    mr = {r[0]: r for r in d["month_rows"]}
    yr = {r[0]: r for r in d["ytd_rows"]}
    # Median turnaround (index 5).
    assert mr["Abdominal"][5] == pytest.approx(4.0)        # median(2,4,26)
    assert mr["Cardiac"][5] == pytest.approx(6.0)
    assert mr["Total"][5] == pytest.approx(5.0)            # median(2,4,6,26) = (4+6)/2
    assert yr["Abdominal"][5] == pytest.approx(6.5)        # median(2,4,9,26) = (4+9)/2
    # Share within the 12-business-hour SLA (index 6).
    assert mr["Abdominal"][6] == pytest.approx(2 / 3)      # 2 of 3 under 12bh
    assert mr["Cardiac"][6] == pytest.approx(1.0)
    assert mr["Total"][6] == pytest.approx(3 / 4)          # 3 of 4 pooled under 12bh

    _, _, html = sg.render_email(as_of, out)
    assert "Median Turnaround" in html and "% under 12h" in html


def test_render_is_dynamic_and_well_formed():
    subj, plain, html = sg.render_email(dt.date(2026, 11, 20), NOV_ACTUALS)
    assert subj == "Weekly Submissions Goals Update"
    assert "through Friday 11/20" in html
    assert "15 of 19 working days done, 4 left" in html
    assert "November" in html and "2026 Year to Date" in html
    assert "Percent to Goal" in html and "Full-Month Goal" in html and sg._HEAD_BG in html
    assert "Goal to Date" not in html and "+/-" not in html  # old pacing columns removed
    assert ">70.3%<" in html and ">1,892<" in html          # month percent-to-goal (1331/1892) + full-month goal
    # Per-day pace: month abdominal 1331/15 = 88.7 actual vs 1892/19 = 99.6 goal.
    assert "Actual / Day" in html and "Goal / Day" in html
    assert ">88.7<" in html and ">99.6<" in html
    assert ">80.8<" in html and ">90.0<" in html            # YTD abdominal per-day (÷ 228 / 253)
    assert "11/26" not in html                              # no hardcoded holiday text
    # A December render carries December's label and numbers, not November's.
    _, _, dhtml = sg.render_email(dt.date(2026, 12, 4), NOV_ACTUALS)
    assert "December" in dhtml and "through Friday 12/4" in dhtml
