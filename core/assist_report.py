"""Sonographer "Finalized Assistance" report — weekly + daily assist counts from OPD.

Pulls finalized Consults from the live OPD OData feed, groups by the assisting
sonographer (Consult.AssistedBy), and renders the HTML tables emailed to the team.
Counts are bucketed by FinalizedDate converted to US Eastern. Backs the
"Open assistance email" button on the Settings page (admin-only).

Nothing here writes to OPD or QBO — it's a read-only pull plus an email body.
"""
from __future__ import annotations

import calendar
import collections
import copy
import datetime as dt
import html as _html
import os
import statistics

import streamlit as st

from . import opd_api

try:
    from zoneinfo import ZoneInfo
    _ET = ZoneInfo("America/New_York")
except Exception:  # pragma: no cover - tzdata missing
    _ET = None

# ── Report configuration ──────────────────────────────────────────────────────
# The 10 tracked sonographers, in report-column order.
SONOGRAPHERS = [
    "Becky Tiner", "Denice Rodriguez", "Elyce Thomas",
    "Francisco Zuniga", "Katie Heuer", "Lanis Davis",
    "Luis Romero", "Lyannette Curiel", "Megan DuCasse",
    "Taylor Anderson",
]
_SSET = {s.lower(): s for s in SONOGRAPHERS}

# Assisters whose work counts toward the GROUP total but who carry NO individual goal
# (overflow — e.g. a lead who also assists). Shown as their own row and folded into the
# group-total actual without changing the group goal.
OVERFLOW_ASSISTERS = ["Sandra Paris"]
_ASSIST = {s.lower(): s for s in SONOGRAPHERS + OVERFLOW_ASSISTERS}

# Recipients (as "Name <email>").
TO_RECIPIENTS = [
    ("Melissa Colpitts", "mcolpitts@oncurapartners.com"),
    ("Sandra Paris", "sparis@oncurapartners.com"),
    ("Becky Tiner", "btiner@oncurapartners.com"),
    ("Denice Rodriguez", "DeniceRodriguez@oncurapartners.com"),
    ("Elyce Thomas", "ethomas@oncurapartners.com"),
    ("Francisco Zuniga", "francisco@oncurapartners.com"),
    ("Katie Heuer", "kheuer@oncurapartners.com"),
    ("Lanis Davis", "ldavis@oncurapartners.com"),
    ("Luis Romero", "lromero@oncurapartners.com"),
    ("Lyannette Curiel", "lyannette@oncurapartners.com"),
    ("Megan DuCasse", "mducasse@oncurapartners.com"),
    ("Taylor Anderson", "tanderson@oncurapartners.com"),
]
CC_RECIPIENTS = [
    ("Marty McCutchen", "marty@oncurapartners.com"),
    ("Tanya White", "tanya@oncurapartners.com"),
    ("Craig Presnall", "craig@oncurapartners.com"),
]
SUBJECT = "Weekly Assistance Update"
MONTHLY_SUBJECT = "Monthly Assistance Comp Summary"
WEEKLY_GOAL = 50       # per week at full-time
FULL_TIME_HOURS = 40   # a full-time week; part-time goals prorate off this (50 * hrs/40)
DAILY_GOAL = 10    # per day (full-time, 5-day default)

# Comp-plan weekly assist thresholds (Oncura Sonographer Commission Plan, 2026-10-09),
# by scheduled weekly hours. $ is the weekly goal; $$/$$$/$$$$ are the elevated comp tiers.
# These are the plan's EXACT published numbers (the plan rounds non-uniformly, so do not
# recompute them for the 40/30/20 buckets).
COMP_TIERS = {
    40: {"$": 50, "$$": 55, "$$$": 60, "$$$$": 65},
    30: {"$": 38, "$$": 42, "$$$": 45, "$$$$": 49},
    20: {"$": 25, "$$": 28, "$$$": 30, "$$$$": 33},
}
TIER_ORDER = ["$", "$$", "$$$", "$$$$"]
# Trailing windows shown in the email (both end at the last COMPLETE period).
WEEKLY_WEEKS = 15  # last N complete Mon-Sun weeks
DAILY_DAYS = 15    # last N complete days

# ── Schedule inference (SUBMITTED date/time; counts above stay FinalizedDate) ──
# Finalized date lags the sonographer's actual work, so who-works-when and PTO are
# derived from SubmittedDate (≈ when they scanned). Submitted timestamps also give a
# daily active span → estimated hours → FT/PT. A weekday counts as a scheduled work
# day when its 12-week average volume is >= WORKDAY_FRAC of the person's busiest day.
SCHEDULE_WEEKS = 12
WORKDAY_FRAC = 0.35
FT_WEEKLY_HOURS = 35      # >= this (span x days) => full-time
# Known/confirmed schedules override the inference (HR truth beats data). Hours below
# are team-confirmed (2026-10-08): Luis 4x10 FT; Becky and Katie 30 hrs/week; Megan 20
# hrs/week. Taylor Anderson 30 hrs/week (confirmed 2026-12-21; days assumed Mon-Fri).
# Everyone else infers to 5x8. Days are Mon-Fri unless noted.
CONFIRMED_SCHEDULES = {
    "Luis Romero": {"type": "FT", "days": [0, 1, 2, 3], "shift": "4x10", "weekly_hours": 40},
    "Becky Tiner": {"type": "PT", "days": [0, 1, 2, 3, 4], "shift": "5x6", "weekly_hours": 30},
    "Katie Heuer": {"type": "PT", "days": [0, 1, 2, 3, 4], "shift": "5x6", "weekly_hours": 30},
    "Megan DuCasse": {"type": "PT", "days": [0, 1, 2, 3, 4], "shift": "5x4", "weekly_hours": 20},
    "Taylor Anderson": {"type": "PT", "days": [0, 1, 2, 3, 4], "shift": "5x6", "weekly_hours": 30},
}

# Company-observed holidays: the office is closed, so a zero-activity day here is NOT
# PTO — without this, every holiday flags all 10 sonographers as "out" (Labor Day
# 2026 did exactly that in testing). Update this list each year. No Juneteenth.
# Verified against OPD submission volume 2024-2026: on a true closure, submissions
# collapse to ~7% of a normal weekday. Oncura is OPEN on Juneteenth, Veterans Day, MLK
# Day, Presidents Day, Columbus Day, and Good Friday - do NOT add those. New Year's Eve
# runs ~45% (a light/partial day), so it is not a full closure. Observed rule: a Saturday
# holiday is taken the Friday before, a Sunday holiday the Monday after.
HOLIDAYS = {
    # 2026
    dt.date(2026, 1, 1),    # New Year's Day
    dt.date(2026, 5, 25),   # Memorial Day
    dt.date(2026, 7, 3),    # Independence Day (observed; 7/4 is a Saturday)
    dt.date(2026, 9, 7),    # Labor Day
    dt.date(2026, 11, 26),  # Thanksgiving
    dt.date(2026, 11, 27),  # Day after Thanksgiving
    dt.date(2026, 12, 24),  # Christmas Eve (OPD-confirmed closed; ~21% of normal in 2025)
    dt.date(2026, 12, 25),  # Christmas Day
    # 2027
    dt.date(2027, 1, 1),    # New Year's Day
    dt.date(2027, 5, 31),   # Memorial Day
    dt.date(2027, 7, 5),    # Independence Day (observed; 7/4 is a Sunday)
    dt.date(2027, 9, 6),    # Labor Day
    dt.date(2027, 11, 25),  # Thanksgiving
    dt.date(2027, 11, 26),  # Day after Thanksgiving
    dt.date(2027, 12, 24),  # Christmas Day observed + Christmas Eve (12/25/27 is a Saturday)
    # NOTE: 2027-12-31 (NY 2028 observed) intentionally OMITTED - Alexander's 2027 planning
    # calendar treats it as a working day (Dec 2027 = 22 workdays, 2027 = 254). Company is
    # OPEN 12/31/2027. This is the authoritative working-day basis for all bots.
}


def _is_holiday(d: dt.date) -> bool:
    return d in HOLIDAYS


def recipients(kind: str = "to") -> list[str]:
    """Recipient strings ('Name <email>') for the To (default) or Cc list."""
    src = TO_RECIPIENTS if kind == "to" else CC_RECIPIENTS
    return [f"{n} <{e}>" for n, e in src]


def _mdY(d: dt.date) -> str:
    return f"{d.month}/{d.day}/{d.year}"


def _eastern_date(iso_utc: str) -> dt.date:
    """FinalizedDate (UTC 'Z' string) -> US Eastern calendar date."""
    d = dt.datetime.strptime(iso_utc[:19], "%Y-%m-%dT%H:%M:%S").replace(tzinfo=dt.timezone.utc)
    if _ET is not None:
        return d.astimezone(_ET).date()
    # Manual US-Eastern DST fallback: EDT (-4) 2nd Sun Mar .. 1st Sun Nov, else EST (-5).
    y = d.year
    mar = dt.date(y, 3, 1); dst0 = mar + dt.timedelta(days=(6 - mar.weekday()) % 7 + 7)
    nov = dt.date(y, 11, 1); dst1 = nov + dt.timedelta(days=(6 - nov.weekday()) % 7)
    off = -4 if dst0 <= d.date() < dst1 else -5
    return (d + dt.timedelta(hours=off)).date()


def _eastern_dt(iso_utc: str) -> dt.datetime:
    """SubmittedDate (UTC 'Z' string) -> US Eastern datetime (for day + time-of-day)."""
    d = dt.datetime.strptime(iso_utc[:19], "%Y-%m-%dT%H:%M:%S").replace(tzinfo=dt.timezone.utc)
    if _ET is not None:
        return d.astimezone(_ET)
    y = d.year
    mar = dt.date(y, 3, 1); dst0 = mar + dt.timedelta(days=(6 - mar.weekday()) % 7 + 7)
    nov = dt.date(y, 11, 1); dst1 = nov + dt.timedelta(days=(6 - nov.weekday()) % 7)
    off = -4 if dst0 <= d.date() < dst1 else -5
    return d + dt.timedelta(hours=off)


def eastern_today() -> dt.date:
    now = dt.datetime.now(dt.timezone.utc)
    return now.astimezone(_ET).date() if _ET is not None else _eastern_date(now.isoformat())


def _month_chunks(start: dt.date, end_exclusive: dt.date):
    """Non-overlapping [a, b) month-aligned chunks so no consult is double-counted."""
    out, cur = [], start
    while cur < end_exclusive:
        nxt = dt.date(cur.year + (cur.month == 12), (cur.month % 12) + 1, 1)
        out.append((cur, min(nxt, end_exclusive)))
        cur = nxt
    return out


@st.cache_data(ttl=1800, show_spinner="Pulling assist activity from OPD…")
def build_counts(pull_start_iso: str, pull_end_iso: str) -> dict:
    """Tally finalized-consult assist counts by Eastern FinalizedDate over
    [pull_start, pull_end). Returns
    {'weekly': {monday_iso: {sonographer: n}}, 'daily': {day_iso: {sonographer: n}}}.
    Cached 30 min, keyed by the date range."""
    auth = opd_api.auth_from_secrets()
    start = dt.date.fromisoformat(pull_start_iso)
    end_excl = dt.date.fromisoformat(pull_end_iso)
    weekly = collections.defaultdict(collections.Counter)
    daily = collections.defaultdict(collections.Counter)
    for a, b in _month_chunks(start, end_excl):
        flt = (f"FinalizedDate ge datetime'{a.isoformat()}T00:00:00' "
               f"and FinalizedDate lt datetime'{b.isoformat()}T00:00:00'")
        rows, _ = opd_api._fetch_all(f"{opd_api.BASE_URL}/Consult", auth=auth,
                                     params={"$filter": flt})
        for r in rows:
            son = _ASSIST.get((r.get("AssistedBy") or "").strip().lower())
            fd = r.get("FinalizedDate")
            if not (son and fd):
                continue
            d = _eastern_date(fd)
            mon = d - dt.timedelta(days=d.weekday())
            weekly[mon.isoformat()][son] += 1
            daily[d.isoformat()][son] += 1
    return {"weekly": {k: dict(v) for k, v in weekly.items()},
            "daily": {k: dict(v) for k, v in daily.items()}}


# ── Non-submitter assist credit (bill-verified, attributed via Calendly) ─────────
# Clinics that stopped submitting consults (e.g. removed Oncura from their DICOM) still
# bill each assist as an OPD invoice line with no linked Consult, so build_counts above
# never sees them and the sonographer gets no credit. core.nonsubmitter_assists pulls
# those billed assists and recovers the sonographer from Calendly (clinic ID + patient +
# appointment date -> event host). We fold the result into the FinalizedDate counts here.
#
# Gated on ASSIST_NONSUBMITTER so the LIVE report keeps sending consult-only until the
# Calendly token + attribution cache are provisioned on the runner and this is turned on.
# Any failure (no token, Calendly down, OPD hiccup) is swallowed: the report always sends.

def nonsubmitter_enabled() -> bool:
    return os.environ.get("ASSIST_NONSUBMITTER", "").strip().lower() not in (
        "", "0", "false", "no", "off")


def nonsubmitter_note_enabled() -> bool:
    """Whether to show the one-line 'includes unsubmitted assists' disclosure in the email.
    Deliberately SEPARATE from the credit (nonsubmitter_enabled): the recurring automated
    sends apply the credit but do NOT show the note. Set ASSIST_NONSUBMITTER_NOTE only for a
    one-off announcement send."""
    return os.environ.get("ASSIST_NONSUBMITTER_NOTE", "").strip().lower() not in (
        "", "0", "false", "no", "off")


def _merge_nonsubmitter(counts: dict, pull_start: dt.date, today: dt.date) -> dict | None:
    """Fold bill-verified non-submitter assists into `counts` (mutated in place; pass a copy,
    not the cached build_counts object). Returns the diagnostics dict
    {attributed, unmatched, untracked, cache} or None if disabled / it failed."""
    if not nonsubmitter_enabled():
        return None
    try:
        from . import nonsubmitter_assists as nsa
        cache_path = os.environ.get("ASSIST_ATTRIB_CACHE")
        cache = nsa.load_cache(cache_path)
        res = nsa.nonsubmitter_counts(
            pull_start, today + dt.timedelta(days=1), tracked=_ASSIST, cache=cache)
        nsa.merge_into(counts, res)
        nsa.save_cache(res.get("cache", cache), cache_path)
        n = len(res.get("attributed", []))
        if n or res.get("unmatched") or res.get("untracked"):
            import sys
            print(f"[assist_report] non-submitter credit: {n} attributed, "
                  f"{len(res.get('unmatched', []))} unmatched, "
                  f"{len(res.get('untracked', []))} untracked", file=sys.stderr)
        return res
    except Exception as e:  # pragma: no cover - defensive; the report must still send
        import sys
        print(f"[assist_report] non-submitter credit skipped: {e!r}", file=sys.stderr)
        return None


@st.cache_data(ttl=1800, show_spinner="Pulling submitted activity for schedules…")
def build_submitted(pull_start_iso: str, pull_end_iso: str) -> dict:
    """Per-sonographer SUBMITTED activity by Eastern submitted date over
    [pull_start, pull_end). SubmittedDate ≈ when the sonographer actually scanned,
    so it drives schedule/FT-PT inference and PTO (counts above stay FinalizedDate).
    Returns {sonographer: {date_iso: [count, first_hr, last_hr]}} where first/last
    are decimal Eastern hours (for the daily active span). Cached 30 min."""
    auth = opd_api.auth_from_secrets()
    start = dt.date.fromisoformat(pull_start_iso)
    end_excl = dt.date.fromisoformat(pull_end_iso)
    out: dict[str, dict[str, list]] = {}
    for a, b in _month_chunks(start, end_excl):
        flt = (f"SubmittedDate ge datetime'{a.isoformat()}T00:00:00' "
               f"and SubmittedDate lt datetime'{b.isoformat()}T00:00:00'")
        rows, _ = opd_api._fetch_all(f"{opd_api.BASE_URL}/Consult", auth=auth,
                                     params={"$filter": flt})
        for r in rows:
            son = _SSET.get((r.get("AssistedBy") or "").strip().lower())
            sd = r.get("SubmittedDate")
            if not (son and sd):
                continue
            edt = _eastern_dt(sd)
            key = edt.date().isoformat()
            hr = edt.hour + edt.minute / 60.0
            day = out.setdefault(son, {}).get(key)
            if day is None:
                out[son][key] = [1, hr, hr]
            else:
                day[0] += 1
                day[1] = min(day[1], hr)
                day[2] = max(day[2], hr)
    return out


@st.cache_data(ttl=1800, show_spinner="Pulling review activity from OPD…")
def build_reviews(pull_start_iso: str, pull_end_iso: str) -> dict:
    """Tally the '$0' "Sonographer Review & Outreach" service (ServiceID 155) by the
    reviewing sonographer and the week the review was logged.

    Attribution is Consult.ReviewedBy (an Account id) -> Account.FullName, NOT AssistedBy
    (which is blank on review cases). The review is a $0 add-on, EligibleForScanPackage=false,
    so it never affects the assist counts or the scan-package math. Bucketed by the
    ConsultService line's createdDate (when the review was performed), Eastern.
    Returns {'weekly': {monday_iso: {sonographer: n}}}. Cached 30 min.

    OData quirks handled: filter the service by substringof('Outreach', ...) (the word
    'Review' also appears in the comprehensive-consult names; 'Outreach' is unique to this
    service), and `ID eq` on this feed must be UNQUOTED (quoted ids 400)."""
    auth = opd_api.auth_from_secrets()
    start = dt.date.fromisoformat(pull_start_iso)
    end_excl = dt.date.fromisoformat(pull_end_iso)
    accts, _ = opd_api._fetch_all(f"{opd_api.BASE_URL}/Account", auth=auth,
                                  params={"$select": "ID,FullName"})
    amap = {a.get("ID"): (a.get("FullName") or "").strip() for a in accts}
    weekly = collections.defaultdict(collections.Counter)
    for a, b in _month_chunks(start, end_excl):
        flt = (f"substringof('Outreach',ServiceName) "
               f"and createdDate ge datetime'{a.isoformat()}T00:00:00' "
               f"and createdDate lt datetime'{b.isoformat()}T00:00:00'")
        lines, _ = opd_api._fetch_all(
            f"{opd_api.BASE_URL}/ConsultService", auth=auth,
            params={"$filter": flt, "$select": "ServiceName,ConsultServiceCost_Consult,createdDate"})
        lines = [l for l in lines
                 if (l.get("ServiceName") or "").strip() == "Sonographer Review & Outreach"]
        if not lines:
            continue
        ids = sorted({l.get("ConsultServiceCost_Consult") for l in lines
                      if l.get("ConsultServiceCost_Consult")})
        rb: dict[str, str] = {}
        for i in range(0, len(ids), 20):
            f2 = " or ".join(f"ID eq {cid}" for cid in ids[i:i + 20])   # UNQUOTED ids
            crows, _ = opd_api._fetch_all(f"{opd_api.BASE_URL}/Consult", auth=auth,
                                          params={"$filter": f2, "$select": "ID,ReviewedBy"})
            for c in crows:
                rb[c.get("ID")] = c.get("ReviewedBy")
        for l in lines:
            son = _ASSIST.get(amap.get(rb.get(l.get("ConsultServiceCost_Consult")), "").lower())
            cd = l.get("createdDate")
            if not (son and cd):
                continue
            d = _eastern_date(cd)
            mon = d - dt.timedelta(days=d.weekday())
            weekly[mon.isoformat()][son] += 1
    return {"weekly": {k: dict(v) for k, v in weekly.items()}}


def _goal_fields(weekly_hours: float, ndays: int) -> tuple[int, int, bool]:
    """(weekly_goal, daily_goal, full_time) for a given schedule. The weekly goal
    prorates off full-time (50 * hours / 40) and rounds to a whole assist:
    40 h -> 50, 30 h -> 38, 20 h -> 25."""
    wg = int(WEEKLY_GOAL * weekly_hours / FULL_TIME_HOURS + 0.5)   # round half up
    nd = ndays or 1
    return wg, max(1, round(wg / nd)), weekly_hours >= FULL_TIME_HOURS


def fmt_goal(g: float) -> str:
    """50, 37.5, 25 — drop a trailing .0."""
    return f"{g:g}"


def infer_schedules(sub: dict, n_weeks: int = SCHEDULE_WEEKS) -> dict:
    """Derive each sonographer's working pattern from SUBMITTED activity.

    work days  = weekdays whose avg volume ≥ WORKDAY_FRAC × the person's busiest day
    daily span = median (last − first submit) across days with ≥2 submissions
    FT/PT      = (span × #work days) ≥ FT_WEEKLY_HOURS
    Confirmed HR schedules (CONFIRMED_SCHEDULES) override the inference.
    Returns {son: {type, days:[0..6], shift, weekly_hours, daily_goal, confirmed}}."""
    _DOW = ["Mon", "Tue", "Wed", "Thu", "Fri", "Sat", "Sun"]
    scheds: dict[str, dict] = {}
    for s in SONOGRAPHERS:
        days = sub.get(s, {})
        wd_total = [0] * 7
        spans = []
        for diso, rec in days.items():
            n, first, last = rec[0], rec[1], rec[2]
            wd_total[dt.date.fromisoformat(diso).weekday()] += n
            if n >= 2 and last > first:
                spans.append(last - first)
        avg = [t / n_weeks for t in wd_total]
        peak = max(avg) if avg else 0.0
        work = [i for i in range(7) if peak > 0 and avg[i] >= WORKDAY_FRAC * peak]
        if not work:
            work = [0, 1, 2, 3, 4]      # no data -> assume standard Mon–Fri
        ndays = len(work)
        # Everyone not in CONFIRMED_SCHEDULES is full-time (Marty's roster: only Becky,
        # Katie and Megan are part-time). The inference still picks their WORK DAYS (for
        # PTO detection); hours are the full-time 40 so the goal is the full 50.
        wk_hours = FULL_TIME_HOURS
        wg, dgoal, ft = _goal_fields(wk_hours, ndays)
        scheds[s] = {
            "type": "FT",
            "days": work,
            "shift": f"{ndays}x{round(wk_hours / ndays)}",
            "weekly_hours": wk_hours,
            "weekly_goal": wg,
            "full_time": ft,
            "daily_goal": dgoal,
            "days_label": ("–".join(_DOW[i] for i in (work[0], work[-1]))
                           if _consecutive(work) else ", ".join(_DOW[i] for i in work)) or "-",
            "confirmed": False,
        }
    for s, ov in CONFIRMED_SCHEDULES.items():
        if s not in scheds:
            continue
        work = ov["days"]
        ndays = len(work) or 1
        wg, dgoal, ft = _goal_fields(ov["weekly_hours"], ndays)
        scheds[s] = {
            "type": ("FT" if ft else "PT"), "days": work, "shift": ov["shift"],
            "weekly_hours": ov["weekly_hours"],
            "weekly_goal": wg, "full_time": ft, "daily_goal": dgoal,
            "days_label": ("–".join(_DOW[i] for i in (work[0], work[-1]))
                           if _consecutive(work) else ", ".join(_DOW[i] for i in work)) or "-",
            "confirmed": True,
        }
    return scheds


def _consecutive(days: list[int]) -> bool:
    return bool(days) and days == list(range(days[0], days[-1] + 1))


def week_pto(scheds: dict, sub: dict, week_monday: dt.date) -> dict:
    """For the given Mon-Sun week, each sonographer's scheduled work days that had
    ZERO submitted activity (likely PTO / out). Submitted-based, so it reflects when
    people were actually away rather than the finalized-date lag. Company holidays are
    skipped — the office is closed, so a zero there is not PTO.
    Returns {son: [dates]} only for those with at least one such day."""
    out: dict[str, list] = {}
    for s in SONOGRAPHERS:
        act = sub.get(s, {})
        off = []
        for i in scheds.get(s, {}).get("days", []):
            d = week_monday + dt.timedelta(days=i)
            if _is_holiday(d):
                continue
            rec = act.get(d.isoformat())
            if rec is None or rec[0] == 0:
                off.append(d)
        if off:
            out[s] = off
    return out


def _rows(counts: dict, today: dt.date):
    """(weekly_rows, daily_rows) as [(label, {son: n}), ...] — the trailing
    WEEKLY_WEEKS complete weeks and DAILY_DAYS complete days ending `today`."""
    weekly, daily = counts["weekly"], counts["daily"]
    this_monday = today - dt.timedelta(days=today.weekday())
    last_week_monday = this_monday - dt.timedelta(days=7)   # last complete week
    wk = []
    for i in range(WEEKLY_WEEKS - 1, -1, -1):
        m = last_week_monday - dt.timedelta(days=7 * i)
        wk.append((f"WO: {_mdY(m)}", weekly.get(m.isoformat(), {})))
    last_day = today - dt.timedelta(days=1)                 # last complete day
    dy = []
    for i in range(DAILY_DAYS - 1, -1, -1):
        d = last_day - dt.timedelta(days=i)
        dy.append((_mdY(d), daily.get(d.isoformat(), {})))
    return wk, dy


# Transparent cells with dark text (renders on any email background); only the
# header names and goal-met (>= goal) cells carry a fill.
_HEAD_BG = "#5f93a3"   # teal header band (the names)
_HEAD_TX = "#0e2a33"
_GOAL_BG = "#f5e04d"   # yellow highlight for >= goal
_GOAL_TX = "#3a3300"
_TX = "#333333"        # regular numbers
_LBL_TX = "#1f2733"    # row labels (dates)
_BORDER = "#d9dde3"
_FONT = "font-family:Calibri,Arial,sans-serif"
_REV_BG = "#e8ebee"    # gray-ish supplementary Reviews column (shown but NOT in goal %)
_REV_TX = "#55606b"


def _cell(content, bg: str | None = None, tx: str = _TX, align: str = "center", bold: bool = False) -> str:
    fill = f'bgcolor="{bg}" ' if bg else ""
    bgs = f"background:{bg};" if bg else ""            # omit entirely -> transparent
    return (f'<td {fill}style="{bgs}color:{tx};font-weight:{"700" if bold else "400"};'
            f'padding:6px 11px;text-align:{align};white-space:nowrap;border:1px solid {_BORDER};'
            f'{_FONT};font-size:11px">{content}</td>')


def _bar(text: str, size: int, ncol: int) -> str:
    # Transparent title/subtitle band — centered dark text, no fill or border.
    return (f'<tr><td colspan="{ncol}" style="color:{_LBL_TX};font-weight:700;text-align:center;'
            f'padding:7px 11px;{_FONT};font-size:{size}px">{text}</td></tr>')


def _table_html(subtitle: str, rows, scheds: dict | None = None) -> str:
    ncol = len(SONOGRAPHERS) + 1
    header = ("<tr>" + _cell("Assist Count", _HEAD_BG, _HEAD_TX, "left", True)
              + "".join(_cell(_html.escape(s), _HEAD_BG, _HEAD_TX, "center", True) for s in SONOGRAPHERS)
              + "</tr>")
    body = ""
    for label, counts in rows:
        cells = ""
        for s in SONOGRAPHERS:
            v = counts.get(s)
            goal = scheds[s]["weekly_goal"] if scheds else None   # each person's prorated goal
            if goal is not None and isinstance(v, int) and v >= goal:
                cells += _cell(v, _GOAL_BG, _GOAL_TX, "center", True)   # highlighted
            else:
                cells += _cell(v or "")                                # transparent
        body += "<tr>" + _cell(_html.escape(label), None, _LBL_TX, "left", True) + cells + "</tr>"
    return (
        '<table cellspacing="0" cellpadding="0" style="border-collapse:collapse;'
        f'{_FONT};font-size:11px;margin:16px 0 0">'
        f'{_bar("Finalized Assistance", 15, ncol)}'
        f'{_bar(_html.escape(subtitle), 12, ncol)}'
        f'{header}{body}</table>'
    )


def _reviews_html(rows) -> str:
    """Reviews table: 'Sonographer Review & Outreach' count by sonographer by week, with a
    per-week Total. No goal highlighting (reviews carry no goal). Same WOs as the assist
    weekly table so Sandra can read them side by side."""
    ncol = len(SONOGRAPHERS) + 2
    header = ("<tr>" + _cell("Reviews", _HEAD_BG, _HEAD_TX, "left", True)
              + "".join(_cell(_html.escape(s), _HEAD_BG, _HEAD_TX, "center", True) for s in SONOGRAPHERS)
              + _cell("Total", _HEAD_BG, _HEAD_TX, "center", True) + "</tr>")
    body = ""
    for label, counts in rows:
        tot = sum(int(counts.get(s, 0) or 0) for s in SONOGRAPHERS)
        cells = "".join(_cell(counts.get(s) or "") for s in SONOGRAPHERS)
        body += ("<tr>" + _cell(_html.escape(label), None, _LBL_TX, "left", True)
                 + cells + _cell(tot or "", None, _TX, "center", True) + "</tr>")
    return (
        '<table cellspacing="0" cellpadding="0" style="border-collapse:collapse;'
        f'{_FONT};font-size:11px;margin:16px 0 0">'
        f'{_bar("Reviews: Sonographer Review &amp; Outreach", 15, ncol)}'
        f'{_bar("Count by week performed (reviewing sonographer; $0 service, separate from assists)", 12, ncol)}'
        f'{header}{body}</table>'
    )


_PTO_TX = "#9a6b00"    # PTO note text


def _goal_perf_html(scheds: dict, week_counts: dict, week_label: str, week_reviews: dict | None = None) -> str:
    """Per-sonographer goal vs. actual for the last complete week, with % of goal, plus
    40-hour / modified subtotals and a group total — the view Marty asked for. Rows are
    sorted by % of goal (highest first). Overflow assisters (e.g. Sandra) have no goal;
    their assists fold into the group-total actual without changing the group goal.

    A gray-ish Reviews column (Sonographer Review & Outreach for the same week) is shown
    AFTER % of Goal for context. Reviews are a separate $0 service and deliberately do NOT
    factor into the goal or the percentage."""
    wr = week_reviews or {}
    recs = []
    for s in SONOGRAPHERS:
        g = scheds[s]["weekly_goal"]; a = week_counts.get(s, 0)
        pct = (a / g * 100) if g else 0.0
        recs.append((s, scheds[s]["full_time"], g, a, pct))
    recs.sort(key=lambda r: -r[4])   # highest % of goal first

    head = ("<tr>"
            + _cell("Sonographer", _HEAD_BG, _HEAD_TX, "left", True)
            + _cell("Hours/week", _HEAD_BG, _HEAD_TX, "center", True)
            + _cell("Weekly Goal", _HEAD_BG, _HEAD_TX, "center", True)
            + _cell("Actual", _HEAD_BG, _HEAD_TX, "center", True)
            + _cell("% of Goal", _HEAD_BG, _HEAD_TX, "center", True)
            + _cell("Reviews", _HEAD_BG, _HEAD_TX, "center", True)
            + "</tr>")
    body = ""
    for s, ft, g, a, pct in recs:
        met = a >= g
        # Met goal -> yellow highlight; otherwise plain (no red, per request).
        pct_cell = (_cell(f"{round(pct)}%", _GOAL_BG, _GOAL_TX, "center", True) if met
                    else _cell(f"{round(pct)}%"))
        body += ("<tr>"
                 + _cell(_html.escape(s), None, _LBL_TX, "left", True)
                 + _cell(scheds[s]["weekly_hours"])
                 + _cell(fmt_goal(g))
                 + _cell(a)
                 + pct_cell
                 + _cell(wr.get(s, 0) or "", _REV_BG, _REV_TX)   # gray reviews, not in %
                 + "</tr>")

    # Overflow assisters: no individual goal; their work is folded into the group total.
    overflow_actual = 0
    overflow_rev = 0
    for s in OVERFLOW_ASSISTERS:
        a = week_counts.get(s, 0)
        overflow_actual += a
        overflow_rev += int(wr.get(s, 0) or 0)
        body += ("<tr>"
                 + _cell(_html.escape(s) + " (overflow)", None, _LBL_TX, "left", True)
                 + _cell("n/a") + _cell("n/a") + _cell(a) + _cell("n/a")
                 + _cell(wr.get(s, 0) or "", _REV_BG, _REV_TX)
                 + "</tr>")

    def _subtotal(label, goal_sum, actual_sum, bg, rev_sum):
        pct = round(actual_sum / goal_sum * 100) if goal_sum else 0
        return ("<tr>"
                + _cell(label, bg, _HEAD_TX, "left", True)
                + _cell("", bg, _HEAD_TX)
                + _cell(fmt_goal(goal_sum), bg, _HEAD_TX, "center", True)
                + _cell(actual_sum, bg, _HEAD_TX, "center", True)
                + _cell(f"{pct}%", bg, _HEAD_TX, "center", True)
                + _cell(rev_sum or "", _REV_BG, _REV_TX, "center", True)
                + "</tr>")

    ft_rows = [r for r in recs if r[1]]; pt_rows = [r for r in recs if not r[1]]
    subtotals = ""
    if ft_rows:
        subtotals += _subtotal(f"40-hour schedule ({len(ft_rows)})",
                               sum(r[2] for r in ft_rows), sum(r[3] for r in ft_rows), "#eef3f5",
                               sum(int(wr.get(r[0], 0) or 0) for r in ft_rows))
    if pt_rows:
        subtotals += _subtotal(f"Modified schedule ({len(pt_rows)})",
                               sum(r[2] for r in pt_rows), sum(r[3] for r in pt_rows), "#eef3f5",
                               sum(int(wr.get(r[0], 0) or 0) for r in pt_rows))
    # Group total: goal from the goaled sonographers only; actual + reviews include overflow.
    tot_goal = sum(r[2] for r in recs)
    tot_act = sum(r[3] for r in recs) + overflow_actual
    tot_rev = sum(int(wr.get(r[0], 0) or 0) for r in recs) + overflow_rev
    subtotals += _subtotal("Group Total", tot_goal, tot_act, _HEAD_BG, tot_rev)
    return (
        '<table cellspacing="0" cellpadding="0" style="border-collapse:collapse;'
        f'{_FONT};font-size:11px;margin:16px 0 0">'
        f'{_bar("Weekly Goal Performance", 15, 6)}'
        f'{_bar("Week of " + _html.escape(week_label), 12, 6)}'
        f'{head}{body}{subtotals}</table>'
    )


def _notes_html(pto: dict, week_label: str, holidays: list | None = None) -> str:
    """Submitted-activity callout for the reported week: who took PTO (a scheduled work
    day with no activity). `pto` is {son: [dates]}. Empty -> 'full attendance'. The weekly
    goal is NOT adjusted for PTO. Any company holiday in the week is called out so a
    lighter week reads correctly."""
    if not pto:
        inner = ('Full attendance. Every sonographer had activity on each of their '
                 'scheduled work days.')
    else:
        items = ""
        for s in SONOGRAPHERS:
            if s not in pto:
                continue
            dys = ", ".join(f"{d.strftime('%a')} {d.month}/{d.day}" for d in pto[s])
            items += (f'<li style="margin:2px 0"><b>{_html.escape(s)}</b>: out {dys}</li>')
        inner = ('PTO / time off this week:'
                 f'<ul style="margin:6px 0 0;padding-left:20px">{items}</ul>')
    if holidays:
        hol = ", ".join(f"{d.strftime('%a')} {d.month}/{d.day}" for d in holidays)
        inner += (f'<div style="margin-top:6px">Company holiday this week ({hol}); '
                  'the office was closed, so that day is not counted as PTO.</div>')
    return (
        f'<div style="{_FONT};font-size:12px;color:{_PTO_TX};'
        f'background:#fff8e8;border:1px solid #f0e2bd;border-radius:4px;'
        f'padding:9px 13px;margin:16px 0 0">'
        f'<b>Week of {_html.escape(week_label)}: attendance notes</b><br>{inner}</div>'
    )


def build_email(today: dt.date | None = None) -> tuple[str, str, str]:
    """Pull the data and render the email. Returns (subject, plain_body, html_body).

    COUNT tables stay on FinalizedDate. Schedules (FT/PT, work days, shift) and the
    PTO/attendance notes are derived from SubmittedDate, which tracks when the
    sonographer actually scanned rather than the finalized-date lag."""
    if today is None:
        today = eastern_today()
    this_monday = today - dt.timedelta(days=today.weekday())
    last_week_monday = this_monday - dt.timedelta(days=7)
    weekly_start = last_week_monday - dt.timedelta(days=7 * (WEEKLY_WEEKS - 1))
    daily_start = (today - dt.timedelta(days=1)) - dt.timedelta(days=DAILY_DAYS - 1)
    pull_start = min(weekly_start, daily_start)
    counts = copy.deepcopy(build_counts(pull_start.isoformat(), (today + dt.timedelta(days=1)).isoformat()))
    _merge_nonsubmitter(counts, pull_start, today)
    wk_rows, _ = _rows(counts, today)

    # Reviews ("Sonographer Review & Outreach", $0) by sonographer by week — same WOs as
    # the assist weekly table so they line up. Separate from assists (ReviewedBy, not AssistedBy).
    reviews = build_reviews(pull_start.isoformat(), (today + dt.timedelta(days=1)).isoformat())
    rev_weekly = reviews["weekly"]
    rev_mondays = [last_week_monday - dt.timedelta(days=7 * i) for i in range(WEEKLY_WEEKS - 1, -1, -1)]
    _rev_full = [(f"WO: {_mdY(m)}", rev_weekly.get(m.isoformat(), {})) for m in rev_mondays]
    # Reviews just started; drop leading empty weeks so the table stays tight and fills in over time.
    _first = next((i for i, (_, c) in enumerate(_rev_full) if c), len(_rev_full) - 1)
    rev_rows = _rev_full[_first:]
    rev_last_week = sum(rev_weekly.get(last_week_monday.isoformat(), {}).values())

    # Schedules + PTO from submitted activity (last SCHEDULE_WEEKS complete weeks).
    sched_start = this_monday - dt.timedelta(weeks=SCHEDULE_WEEKS)
    sub = build_submitted(sched_start.isoformat(), this_monday.isoformat())
    scheds = infer_schedules(sub)
    pto = week_pto(scheds, sub, last_week_monday)
    wk_holidays = [last_week_monday + dt.timedelta(days=i) for i in range(7)
                   if _is_holiday(last_week_monday + dt.timedelta(days=i))]

    # Last complete week's counts -> goal-performance table (goal vs actual, % of goal).
    week_counts = counts["weekly"].get(last_week_monday.isoformat(), {})
    tot_goal = sum(scheds[s]["weekly_goal"] for s in SONOGRAPHERS)
    tot_act = sum(week_counts.get(s, 0) for s in SONOGRAPHERS)
    tot_pct = round(tot_act / tot_goal * 100) if tot_goal else 0

    # Disclosure line, shown only when the non-submitter credit is actually applied so the
    # note never appears without the numbers behind it (e.g. the Streamlit button, no flag).
    nonsub_note = (
        "Note: these counts now include unsubmitted assists (assists performed at clinics "
        "that no longer submit consults), verified against OPD billing and credited to the "
        "sonographer who performed them."
    ) if nonsubmitter_note_enabled() else ""
    nonsub_note_html = f"<p style='color:#c00000'>{nonsub_note}</p>" if nonsub_note else ""
    nonsub_note_plain = f"\n\n{nonsub_note}" if nonsub_note else ""

    html = (
        "<div style='font-family:Calibri,Arial,sans-serif;font-size:14px;color:#1f2733'>"
        "<p>Hello all,</p>"
        "<p>Please see the following assisting sonographer activity reports.</p>"
        f"{nonsub_note_html}"
        f"{_notes_html(pto, _mdY(last_week_monday), wk_holidays)}"
        f"{_goal_perf_html(scheds, week_counts, _mdY(last_week_monday), rev_weekly.get(last_week_monday.isoformat(), {}))}<br>"
        f"{_table_html('Weekly (Goal: 50/week at full-time, prorated by hours)', wk_rows, scheds)}"
        f"<br>{_reviews_html(rev_rows)}"
        "</div>"
    )
    plain = (
        "Hello all,\n\n"
        "Please see the following assisting sonographer activity reports "
        "(formatted tables in the HTML version of this email)."
        f"{nonsub_note_plain}\n\n"
        f"Week of {_mdY(last_week_monday)}: group goal {fmt_goal(tot_goal)}, "
        f"actual {tot_act}, {tot_pct}% of goal.\n"
        f"Reviews logged (Sonographer Review & Outreach): {rev_last_week}."
    )
    return SUBJECT, plain, html


# ── Monthly comp summary (sends on the first weekday of each month) ─────────────
# Shows the PREVIOUS month's weeks (bucketed by WO / Monday date) and, using the
# commission plan, how many weeks each sonographer hit goal ($) and each elevated
# tier ($$/$$$/$$$$). Counts stay FinalizedDate; hours/goals come from the schedule.


def _comp_thresholds(hours: int) -> dict:
    """Comp-plan tier thresholds for a weekly-hours bucket; prorates off 40 h (rounded)
    for any bucket the plan doesn't publish explicitly."""
    if hours in COMP_TIERS:
        return COMP_TIERS[hours]
    return {t: int(COMP_TIERS[40][t] * hours / FULL_TIME_HOURS + 0.5) for t in TIER_ORDER}


def _comp_tier(count: int, hours: int) -> str:
    """Highest comp tier whose threshold `count` meets, or '' if below goal ($)."""
    th = _comp_thresholds(hours)
    hit = ""
    for t in TIER_ORDER:
        if count >= th[t]:
            hit = t
    return hit


def _month_wo_mondays(year: int, month: int) -> list:
    """Every WO date (Monday) that falls within the given calendar month."""
    d = dt.date(year, month, 1)
    d += dt.timedelta(days=(0 - d.weekday()) % 7)   # first Monday on/after the 1st
    out = []
    while d.year == year and d.month == month:
        out.append(d)
        d += dt.timedelta(days=7)
    return out


def _comp_summary_html(scheds: dict, weeks: list, month_label: str) -> str:
    """Per-sonographer comp-tier counts for the month: how many of the month's weeks each
    one hit goal ($) and each elevated tier. `weeks` = [(monday, {son: count}), ...].
    Sorted by comp earned (weighted tier score), highest first."""
    nwk = len(weeks)
    recs = []
    for s in SONOGRAPHERS:
        hours = scheds[s]["weekly_hours"]
        goal = _comp_thresholds(hours)["$"]
        tally = {t: 0 for t in TIER_ORDER}
        for _mo, wc in weeks:
            t = _comp_tier(wc.get(s, 0), hours)
            if t:
                tally[t] += 1
        hit = sum(tally.values())
        score = sum(tally[t] * (i + 1) for i, t in enumerate(TIER_ORDER))
        recs.append((s, hours, goal, hit, tally, score))
    recs.sort(key=lambda r: -r[5])

    heads = ["Sonographer", "Hours/week", "Goal", "Weeks", "Hit Goal", "$", "$$", "$$$", "$$$$"]
    ncol = len(heads)
    header = "<tr>" + "".join(
        _cell(h, _HEAD_BG, _HEAD_TX, ("left" if h == "Sonographer" else "center"), True)
        for h in heads) + "</tr>"
    body = ""
    for s, hours, goal, hit, tally, _score in recs:
        hit_cell = (_cell(hit, _GOAL_BG, _GOAL_TX, "center", True)
                    if nwk and hit == nwk else _cell(hit))
        body += ("<tr>"
                 + _cell(_html.escape(s), None, _LBL_TX, "left", True)
                 + _cell(hours)
                 + _cell(goal)
                 + _cell(nwk)
                 + hit_cell
                 + "".join(_cell(tally[t] or "") for t in TIER_ORDER)
                 + "</tr>")
    # Company goal (sum of individual goals) met in how many weeks.
    group_goal = sum(_comp_thresholds(scheds[s]["weekly_hours"])["$"] for s in SONOGRAPHERS)
    group_hit = sum(1 for _mo, wc in weeks
                    if sum(wc.get(s, 0) for s in SONOGRAPHERS) >= group_goal)
    note = ('<tr><td colspan="%d" style="color:#6b7480;padding:6px 11px;%s;font-size:10px">'
            "Comp-plan weekly thresholds by hours ($ = goal). Each week counts at the highest "
            "tier reached. Company goal (%d/wk) met in %d of %d weeks."
            '</td></tr>' % (ncol, _FONT, group_goal, group_hit, nwk))
    return (
        '<table cellspacing="0" cellpadding="0" style="border-collapse:collapse;'
        f'{_FONT};font-size:11px;margin:16px 0 0">'
        f'{_bar("Monthly Comp Summary", 15, ncol)}'
        f'{_bar(_html.escape(month_label), 12, ncol)}'
        f'{header}{body}{note}</table>'
    )


def build_monthly_email(today: dt.date | None = None) -> tuple[str, str, str]:
    """Monthly comp summary for the PREVIOUS calendar month (weeks bucketed by WO/Monday
    date). Returns (subject, plain, html). Intended to send on the first weekday of a
    month."""
    if today is None:
        today = eastern_today()
    first_this = today.replace(day=1)
    last_prev = first_this - dt.timedelta(days=1)
    y, m = last_prev.year, last_prev.month
    mondays = _month_wo_mondays(y, m)
    month_label = f"{calendar.month_name[m]} {y}"

    pull_start = mondays[0]
    pull_end = mondays[-1] + dt.timedelta(days=7)
    counts = copy.deepcopy(build_counts(pull_start.isoformat(), pull_end.isoformat()))
    _merge_nonsubmitter(counts, pull_start, today)
    weeks = [(mo, counts["weekly"].get(mo.isoformat(), {})) for mo in mondays]

    this_monday = today - dt.timedelta(days=today.weekday())
    sub = build_submitted((this_monday - dt.timedelta(weeks=SCHEDULE_WEEKS)).isoformat(),
                          this_monday.isoformat())
    scheds = infer_schedules(sub)

    wk_rows = [(f"WO: {_mdY(mo)}", wc) for mo, wc in weeks]
    subject = f"{MONTHLY_SUBJECT} - {month_label}"
    html = (
        "<div style='font-family:Calibri,Arial,sans-serif;font-size:14px;color:#1f2733'>"
        "<p>Hello all,</p>"
        f"<p>Monthly assisting-sonographer comp summary for <b>{_html.escape(month_label)}</b> "
        "(weeks by week of / Monday date), scored against the commission plan.</p>"
        f"{_comp_summary_html(scheds, weeks, month_label)}<br>"
        f"{_table_html(month_label + ': weekly assists by WO (highlight = hit goal)', wk_rows, scheds)}"
        "</div>"
    )
    plain = (
        "Hello all,\n\n"
        f"Monthly assisting-sonographer comp summary for {month_label} "
        "(formatted tables in the HTML version of this email)."
    )
    return subject, plain, html
