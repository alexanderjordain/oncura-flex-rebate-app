"""Weekly Submissions Goals Update - abdominal + cardiac progress vs goal.

A team-facing Monday email that shows, for abdominal and cardiac reads (finalized
interpretations):
  - where we are (actual to date), and
  - where the goal pace says we should be (target to date), with the gap,
for both the current month and the year to date.

EVERYTHING is derived from the run date - there are no baked-in "as of" dates,
working-day counts, or period numbers. Given the Monday it runs, the report:
  - sets the "as of" date to the preceding Friday (the last completed work week),
  - counts that month's working days (excluding weekends + company holidays) and
    how many are complete through the "as of" Friday,
  - prorates each modality's monthly / annual goal across those working days, and
  - renders the same two tables for whatever month and year it lands in.

Rads and Global FAST are deliberately excluded (Craig Presnall, 2026-11-23): the
team-facing push is abdominal and cardiac only.

Actuals (abd/cardiac reads finalized MTD + YTD through the "as of" Friday) are passed
IN so the report is agnostic to how they are sourced - see the sender for the pull.
A case is counted in the month and year its read was FINALIZED (not submitted), so the
production count and the turnaround metric share one basis - finalized-in-period - which
is how the Specialist Comp Console and the controller scope their figures.
The company holiday calendar is shared with the assist report (one source of truth).
"""
from __future__ import annotations

import collections
import datetime as dt
import html as _html
import statistics
from datetime import timezone
from zoneinfo import ZoneInfo

from . import opd_api
from .assist_report import _bar, _FONT, _HEAD_BG, _HEAD_TX, _LBL_TX, _TX, _BORDER, HOLIDAYS

_EAST = ZoneInfo("America/New_York")

SUBJECT = "Weekly Submissions Goals Update"

# ── Monthly submission goals ─────────────────────────────────────────────────────
# Abdominal + Cardiac (Echo) only. Keyed (year, month) so a new year is a drop-in
# addition, not an edit. Full-year sums: 2026 abdominal 22,782 / cardiac 13,233;
# 2027 abdominal 28,610 / cardiac 13,231. The 2027 monthly numbers are the employee
# TARGET figures from "Oncura Submission Growth Plan Targets 2027 updated.xlsx" (tab
# "2027 Monthly Targets"), shaped by each month's historical busy/slow pace (not a
# straight-line ramp) and summing exactly to the annual totals - they SUPERSEDE the
# earlier Growth-Plan ramp (28,744 / 13,292). UPDATE yearly with the new schedule
# (a missing month raises rather than guessing).
GOAL_SCHEDULE: dict[tuple[int, int], dict[str, int]] = {
    (2026, 1):  {"abdominal": 1575, "cardiac": 840},
    (2026, 2):  {"abdominal": 1600, "cardiac": 900},
    (2026, 3):  {"abdominal": 1870, "cardiac": 1100},
    (2026, 4):  {"abdominal": 1907, "cardiac": 1122},
    (2026, 5):  {"abdominal": 1769, "cardiac": 1040},
    (2026, 6):  {"abdominal": 1984, "cardiac": 1167},
    (2026, 7):  {"abdominal": 2024, "cardiac": 1191},
    (2026, 8):  {"abdominal": 1971, "cardiac": 1159},
    (2026, 9):  {"abdominal": 2010, "cardiac": 1182},
    (2026, 10): {"abdominal": 2148, "cardiac": 1264},
    (2026, 11): {"abdominal": 1892, "cardiac": 1113},
    (2026, 12): {"abdominal": 2032, "cardiac": 1155},
    (2027, 1):  {"abdominal": 2224, "cardiac": 1059},
    (2027, 2):  {"abdominal": 2269, "cardiac": 1048},
    (2027, 3):  {"abdominal": 2702, "cardiac": 1153},
    (2027, 4):  {"abdominal": 2523, "cardiac": 1186},
    (2027, 5):  {"abdominal": 2252, "cardiac": 1045},
    (2027, 6):  {"abdominal": 2470, "cardiac": 1176},
    (2027, 7):  {"abdominal": 2322, "cardiac": 1100},
    (2027, 8):  {"abdominal": 2505, "cardiac": 1139},
    (2027, 9):  {"abdominal": 2422, "cardiac": 1105},
    (2027, 10): {"abdominal": 2335, "cardiac": 1139},
    (2027, 11): {"abdominal": 2323, "cardiac": 1020},
    (2027, 12): {"abdominal": 2263, "cardiac": 1061},
}

MODS = [("abdominal", "Abdominal"), ("cardiac", "Cardiac")]

# sign colors (match the house palette); the total row carries a light fill.
_NEG = "#b23a3a"
_POS = "#1b6e3a"
_TOTAL_BG = "#eef3f5"
# Percent to Goal is the headline metric - band its column so it reads at a glance.
_PCT_HEAD_BG = "#33606d"   # deeper teal: the Percent to Goal header pops from the other headers
_PCT_TX = "#ffffff"        # white header text on the deeper teal
_PCT_BG = "#d8e9ee"        # light teal tint filling the Percent to Goal body cells

# ── Turnaround service clock (DEFINITIVE: the Specialist Console) ─────────────────
# Turnaround is measured exactly as the Specialist Comp Console computes it (oncura-comp-app,
# the system of record for the read team's SLA): BUSINESS hours between Submitted and Finalized,
# where business hours are 08:00-18:00 Central (8am-6pm), Monday-Friday. OData timestamps are
# UTC; we project to America/Chicago first (the console does the same for its live pull). The
# console's window is weekday-only with NO company-holiday exclusion - we match that so this
# report and the console agree to the minute. SLA = 12 business hours; a case over 12 business
# hours breaches (so <= 12 is met). STAT is 24/7 but tiny in volume; it is not special-cased.
_CENTRAL = ZoneInfo("America/Chicago")
_BH_START, _BH_END = 8, 18       # 8am - 6pm Central (matches console _BH_START/_BH_END)
SLA_HOURS = 12.0                 # service-level target, in business hours (console _SLA_BUSINESS_HOURS)


def _business_hours(sub_utc, fin_utc):
    """Business hours (Mon-Fri _BH_START.._BH_END Central) between two naive-UTC datetimes,
    matching the Specialist Console's `_business_hours_between`. None if either is missing or
    finalized precedes submitted. Weekday-only, no holiday exclusion (per the console)."""
    if not sub_utc or not fin_utc:
        return None
    a = sub_utc.replace(tzinfo=timezone.utc).astimezone(_CENTRAL)
    b = fin_utc.replace(tzinfo=timezone.utc).astimezone(_CENTRAL)
    if b < a:
        return None
    total, day = 0.0, a.date()
    while day <= b.date():
        if day.weekday() < 5:        # Mon-Fri only (console: no holiday exclusion)
            s = dt.datetime.combine(day, dt.time(_BH_START), tzinfo=a.tzinfo)
            e = dt.datetime.combine(day, dt.time(_BH_END), tzinfo=a.tzinfo)
            lo, hi = max(a, s), min(b, e)
            if hi > lo:
                total += (hi - lo).total_seconds() / 3600.0
        day += dt.timedelta(days=1)
    return total


# ── Date / working-day logic (all relative to the run date) ──────────────────────
def as_of_friday(run_date: dt.date) -> dt.date:
    """The most recent Friday strictly before ``run_date``. For the Monday cron this
    is the preceding Friday (the last completed work week)."""
    d = run_date - dt.timedelta(days=1)
    while d.weekday() != 4:  # 4 = Friday
        d -= dt.timedelta(days=1)
    return d


def _is_workday(d: dt.date) -> bool:
    return d.weekday() < 5 and d not in HOLIDAYS


def month_workdays(year: int, month: int) -> list[dt.date]:
    """Every working day (Mon-Fri, excluding company holidays) in the month."""
    d = dt.date(year, month, 1)
    out = []
    while d.month == month:
        if _is_workday(d):
            out.append(d)
        d += dt.timedelta(days=1)
    return out


def working_day_progress(as_of: dt.date) -> tuple[int, int, int]:
    """(total, done, left) working days for the month containing ``as_of``, where
    ``done`` are the working days on or before ``as_of`` and ``left`` are those after."""
    wds = month_workdays(as_of.year, as_of.month)
    done = sum(1 for d in wds if d <= as_of)
    return len(wds), done, len(wds) - done


def year_workdays(year: int) -> int:
    """Total working days (Mon-Fri, excluding company holidays) in the full year."""
    return sum(len(month_workdays(year, m)) for m in range(1, 13))


def year_workdays_through(as_of: dt.date) -> int:
    """Working days in ``as_of``'s year on or before ``as_of`` (completed months in
    full plus the current month through the 'as of' Friday)."""
    done = sum(len(month_workdays(as_of.year, m)) for m in range(1, as_of.month))
    return done + working_day_progress(as_of)[1]


def _goal(year: int, month: int, mod: str) -> int:
    try:
        return GOAL_SCHEDULE[(year, month)][mod]
    except KeyError:
        raise KeyError(
            f"No submission goal for {year}-{month:02d} ({mod}). Add the "
            f"{year} schedule to GOAL_SCHEDULE before the report runs in {year}."
        )


def _ytd_goal(year: int, month: int, mod: str) -> int:
    """Full goal for January..month-1 of the same year (completed months)."""
    return sum(_goal(year, m, mod) for m in range(1, month))


def _full_year_goal(year: int, mod: str) -> int:
    return sum(_goal(year, m, mod) for m in range(1, 13))


# ── Compute the table rows (actuals passed in; source-agnostic) ──────────────────
def compute(as_of: dt.date, actuals: dict) -> dict:
    """Build the month + YTD rows for ``as_of``.

    ``actuals`` keys: abd_mtd, card_mtd, abd_ytd, card_ytd (finalized-read counts through
    ``as_of``) and tat (business-hour turnarounds). Returns {"as_of", "total", "done",
    "left", "month_rows", "ytd_rows"}, each row = (label, actual, target_to_date, variance,
    goal, median_turnaround_bhours, sla_fraction). median + SLA are over the modality's
    cases finalized in the period; the Total row pools both modalities' cases.
    """
    y, m = as_of.year, as_of.month
    total, done, left = working_day_progress(as_of)
    tatagg = actuals.get("tat") or {}

    def _vals(mod, period):
        return (tatagg.get(mod) or {}).get(period) or []

    def _pool(period):
        return [h for k in ("abdominal", "cardiac") for h in _vals(k, period)]

    def _median(vals):
        return statistics.median(vals) if vals else None

    def _sla(vals):
        return (sum(1 for h in vals if h <= SLA_HOURS) / len(vals)) if vals else None

    month_rows, ytd_rows = [], []
    for key, label in MODS:
        # Month: target to date = monthly goal prorated across working days so far.
        g = _goal(y, m, key)
        mtd_target = round(g * done / total)
        mtd_act = int(actuals[f"{'abd' if key == 'abdominal' else 'card'}_mtd"])
        mv = _vals(key, "mtd")
        month_rows.append((label, mtd_act, mtd_target, mtd_act - mtd_target, g,
                           _median(mv), _sla(mv)))

        # YTD: completed months in full + current month prorated to date.
        ytd_target = _ytd_goal(y, m, key) + mtd_target
        fy = _full_year_goal(y, key)
        ytd_act = int(actuals[f"{'abd' if key == 'abdominal' else 'card'}_ytd"])
        yv = _vals(key, "ytd")
        ytd_rows.append((label, ytd_act, ytd_target, ytd_act - ytd_target, fy,
                         _median(yv), _sla(yv)))

    def _total(rows, period):
        pv = _pool(period)
        return ("Total", *(sum(r[i] for r in rows) for i in range(1, 5)),
                _median(pv), _sla(pv))

    month_rows.append(_total(month_rows, "mtd"))
    ytd_rows.append(_total(ytd_rows, "ytd"))
    return {"as_of": as_of, "total": total, "done": done, "left": left,
            "ydone": year_workdays_through(as_of), "ytotal": year_workdays(y),
            "month_rows": month_rows, "ytd_rows": ytd_rows}


# ── Actuals from OPD (reverse-engineered to tie to the published numbers) ────────
# Method (finalized basis, set 2026-12-08): count a case by its FINALIZED date (Eastern),
# only when it is Finalized or Corrected, under its primary modality where echo outranks
# abdominal. Echo = echocardiogram only - standalone ECG and echo-measurement fees do NOT
# count as cardiac (that was the gap that made a naive pull overcount). Counting on the
# finalized date (not submitted) puts the production count and the turnaround metric on one
# basis - finalized-in-period - which is exactly how the Specialist Comp Console and the
# controller (Jennifer) scope their figures. The earlier submitted-basis pull tied to the
# team's submitted counts within ~0.1%; re-validate the finalized counts on the next pull.
_COUNTED_STATUSES = {"Finalized", "Corrected"}


def _svc_cat(name: str) -> str:
    """Minimal service classifier: only echo vs abdominal matter for this report."""
    s = str(name).lower().strip()
    if "echocardiogram" in s:
        return "echo"
    if ("abdominal ultrasound" in s or "abdominal consult" in s
            or "abdominal contrast" in s or "internal medicine" in s):
        return "abdominal"
    if s == "ultrasound":
        return "abdominal"
    return "other"   # ECG, radiographs, measurement fees, certs, globalfast, etc.


def _case_modality(cats: dict) -> str | None:
    """Per-case primary: echo outranks abdominal; a non-scan case counts for neither."""
    if cats.get("echo", 0) > 0:
        return "cardiac"
    if cats.get("abdominal", 0) > 0:
        return "abdominal"
    return None


def count_actuals(records, as_of: dt.date) -> dict:
    """Pure: count abd/cardiac finalized reads from pre-pulled records (no network).

    Each record: {"fin": date|None, "status": str, "cats": {cat: n},
    "sub_ts": datetime|None, "fin_ts": datetime|None}. Counts cases FINALIZED in
    ``as_of``'s year through ``as_of`` that are Finalized/Corrected, by primary modality
    (a case counts in the month/year its read was finalized - not when it was submitted).
    Also accumulates turnaround (submitted -> finalized, in BUSINESS hours on the read
    team's clock - see ``_business_hours``) per modality per period. Returns {abd_mtd,
    card_mtd, abd_ytd, card_ytd, tat} where tat[mod][period] is the list of business-hour
    turnarounds for that period's finalized cases (period in {"mtd","ytd"}). Counting and
    turnaround share the finalized-in-period basis (the Specialist Console basis).
    """
    out = {"abd_mtd": 0, "card_mtd": 0, "abd_ytd": 0, "card_ytd": 0}
    tat = {"abdominal": {"mtd": [], "ytd": []},
           "cardiac":   {"mtd": [], "ytd": []}}
    for r in records:
        d = r.get("fin")
        if not d or d.year != as_of.year or d > as_of:
            continue
        if r.get("status") not in _COUNTED_STATUSES:
            continue
        mod = _case_modality(r.get("cats", {}))
        if mod not in ("abdominal", "cardiac"):
            continue
        key = "abd" if mod == "abdominal" else "card"
        in_month = d.month == as_of.month
        out[f"{key}_ytd"] += 1
        if in_month:
            out[f"{key}_mtd"] += 1
        # Turnaround: finalized cases with a valid, non-negative submitted->finalized span.
        bh = _business_hours(r.get("sub_ts"), r.get("fin_ts"))
        if bh is not None:
            tat[mod]["ytd"].append(bh)
            if in_month:
                tat[mod]["mtd"].append(bh)
    out["tat"] = tat
    return out


def _eastern_date(iso: str):
    d = opd_api._parse_dt(iso)
    return d.replace(tzinfo=timezone.utc).astimezone(_EAST).date() if d else None


def _month_chunks(a: dt.date, b: dt.date):
    out, cur = [], a
    while cur < b:
        nxt = dt.date(cur.year + (cur.month == 12), (cur.month % 12) + 1, 1)
        out.append((cur, min(nxt, b)))
        cur = nxt
    return out


def pull_actuals(as_of: dt.date) -> dict:
    """Live OPD pull of this year's abd/cardiac finalized reads through ``as_of``.

    Pulls consults by FinalizedDate (Jan 1..as_of) and their service lines, classifies per
    the validated method, and returns the counts count_actuals produces. Counting on the
    finalized date (not submitted) makes the production count and the turnaround metric share
    one basis - finalized-in-period - matching the Specialist Console and the controller;
    turnaround itself is business hours submitted -> finalized.
    """
    auth = opd_api.auth_from_secrets()
    base = opd_api.BASE_URL
    y = as_of.year
    start, end = dt.date(y, 1, 1), as_of + dt.timedelta(days=1)

    consults = {}  # id -> (sub_iso, status, fin_iso)
    for a, b in _month_chunks(start, end):
        flt = (f"FinalizedDate ge datetime'{a.isoformat()}T00:00:00' "
               f"and FinalizedDate lt datetime'{b.isoformat()}T00:00:00'")
        rows, total = opd_api._fetch_all(f"{base}/Consult", auth=auth, params={
            "$filter": flt, "$select": "ID,SubmittedDate,FinalizedDate,CaseStatus",
            "$inlinecount": "allpages", "$top": 10000})
        if total is not None and total > len(rows):
            raise RuntimeError(f"OPD consult page truncated for {a} ({total}>{len(rows)})")
        for r in rows:
            cid = str(r.get("ID") or "")
            fin = r.get("FinalizedDate")
            if cid and fin:
                consults[cid] = (r.get("SubmittedDate"), str(r.get("CaseStatus")), fin)

    # Service lines are created at case submission, which for a case finalized early in the
    # year can fall in the prior year - look back 45 days so no finalized case loses its lines.
    svc = collections.defaultdict(list)
    for a, b in _month_chunks(start - dt.timedelta(days=45), end):
        flt = (f"createdDate ge datetime'{a.isoformat()}T00:00:00' "
               f"and createdDate lt datetime'{b.isoformat()}T00:00:00'")
        rows, total = opd_api._fetch_all(f"{base}/ConsultService", auth=auth, params={
            "$filter": flt, "$select": "ConsultServiceCost_Consult,ServiceName,createdDate",
            "$inlinecount": "allpages", "$top": 10000})
        if total is not None and total > len(rows):
            raise RuntimeError(f"OPD service page truncated for {a} ({total}>{len(rows)})")
        for r in rows:
            cid = str(r.get("ConsultServiceCost_Consult") or "")
            if cid:
                svc[cid].append(r.get("ServiceName"))

    records = []
    for cid, (sub, status, fin) in consults.items():
        lines = svc.get(cid)
        if not lines:
            continue
        records.append({"sub": _eastern_date(sub), "fin": _eastern_date(fin), "status": status,
                        "cats": collections.Counter(_svc_cat(x) for x in lines),
                        "sub_ts": opd_api._parse_dt(sub), "fin_ts": opd_api._parse_dt(fin)})
    return count_actuals(records, as_of)


# ── Render ──────────────────────────────────────────────────────────────────────
def _num(n) -> str:
    return f"{n:,}"


def _signed(n) -> str:
    return f"{n:,}" if n < 0 else f"+{n:,}"


def _rate(n, days) -> str:
    """Average per working day, to one decimal (dash if there are no days yet)."""
    return f"{n / days:.1f}" if days else "-"


def _tat(h) -> str:
    """Median turnaround in business hours, to one decimal (dash if no finalized cases)."""
    return f"{h:.1f} h" if h is not None else "-"


def _slapct(p) -> str:
    """Share of finalized cases within the SLA, to one decimal (dash if none)."""
    return f"{p * 100:.1f}%" if p is not None else "-"


def _pct(act, goal) -> str:
    """Actual to date as a share of the full-period goal, to one decimal (dash if no goal)."""
    return f"{act / goal * 100:.1f}%" if goal else "-"


# Rebuilt 2026-12-08 from scratch. Every cell carries BOTH the HTML `align` attribute and the
# CSS `text-align` so Outlook's Word engine (which ignores CSS alignment on <td>) and web/mobile
# clients agree. Headers and all data columns are centered; the first body column (row labels)
# is left. NCOL below drives the title-band colspan - it MUST equal the number of columns (the
# old code hardcoded 7 after two columns were added, leaving every table ragged).
_NCOL = 8
_CELL_CSS = (f"padding:6px 11px;white-space:nowrap;border:1px solid {_BORDER};"
             f"{_FONT};font-size:11px")


def _hcell(text: str, bg: str = _HEAD_BG, tx: str = _HEAD_TX) -> str:
    """Header cell - centered, bold, teal fill (bg/tx overridable to accent one column)."""
    return (f'<td align="center" valign="middle" bgcolor="{bg}" '
            f'style="background-color:{bg};color:{tx};font-weight:700;'
            f'text-align:center;{_CELL_CSS}">{text}</td>')


def _dcell(text, align: str, color: str, bold: bool, bg: str | None) -> str:
    """Body cell - alignment via attribute + CSS, optional row fill."""
    fill = f'bgcolor="{bg}" ' if bg else ""
    bgs = f"background-color:{bg};" if bg else ""
    weight = "700" if bold else "400"
    return (f'<td align="{align}" valign="middle" {fill}'
            f'style="{bgs}color:{color};font-weight:{weight};text-align:{align};'
            f'{_CELL_CSS}">{text}</td>')


def _table(title: str, subtitle: str, goal_header: str, rows, done: int, total: int) -> str:
    cols = ["Modality", "Actual to Date", goal_header, "Percent to Goal", "Actual / Day",
            "Goal / Day", "Median Turnaround", f"% under {int(SLA_HOURS)}h"]
    assert len(cols) == _NCOL, f"{len(cols)} columns but _NCOL={_NCOL}"
    head = "<tr>" + "".join(
        _hcell(_html.escape(c), _PCT_HEAD_BG, _PCT_TX) if c == "Percent to Goal"
        else _hcell(_html.escape(c)) for c in cols) + "</tr>"
    body = ""
    for i, (label, act, tgt, var, goal, tat, sla) in enumerate(rows):
        is_total = (i == len(rows) - 1)
        rb = _TOTAL_BG if is_total else None
        base = _LBL_TX if is_total else _TX
        cells = [
            _dcell(_html.escape(label), "left", _LBL_TX, True, rb),
            _dcell(_num(act), "center", base, is_total, rb),
            _dcell(_num(goal), "center", base, is_total, rb),
            # Percent to Goal - banded teal + bold in every row so the column stands out.
            _dcell(_pct(act, goal), "center", _LBL_TX, True, _PCT_BG),
            _dcell(_rate(act, done), "center", base, is_total, rb),
            _dcell(_rate(goal, total), "center", base, is_total, rb),
            _dcell(_tat(tat), "center", base, is_total, rb),
            _dcell(_slapct(sla), "center", base, is_total, rb),
        ]
        body += "<tr>" + "".join(cells) + "</tr>"
    return ('<table cellspacing="0" cellpadding="0" style="border-collapse:collapse;'
            f'{_FONT};font-size:11px;margin:18px 0 0">'
            f'{_bar(title, 15, _NCOL)}{_bar(_html.escape(subtitle), 12, _NCOL)}{head}{body}</table>')


def render_email(as_of: dt.date, actuals: dict) -> tuple[str, str, str]:
    """Return (subject, plain_body, html_body) for the week ending ``as_of``."""
    data = compute(as_of, actuals)
    total, done, left = data["total"], data["done"], data["left"]
    asof_md = f"{as_of.month}/{as_of.day}"
    month_name = as_of.strftime("%B")

    msub = f"Through Friday {asof_md} - {done} of {total} working days done, {left} left"
    ysub = f"Abdominal and cardiac, January through {asof_md}"

    html = (
        f"<div style='{_FONT};font-size:14px;color:#1f2733'>"
        "<p>Hello all,</p>"
        f"<p>Here's where we stand on abdominal and cardiac finalized reads, with data through Friday {asof_md}.</p>"
        f"{_table(month_name, msub, 'Full-Month Goal', data['month_rows'], data['done'], data['total'])}"
        f"{_table(f'{as_of.year} Year to Date', ysub, 'Full-Year Goal', data['ytd_rows'], data['ydone'], data['ytotal'])}"
        '<p style="font-family:Calibri,Arial,sans-serif;font-size:11px;color:#6b7580;'
        'margin:18px 0 0;line-height:1.5">'
        "Counts are abdominal and cardiac cases finalized in the period - a case counts in the month "
        "and year its read was finalized (radiology tracked separately). Percent to Goal is actual to "
        "date as a share of the full-month (or full-year) goal. Actual / Day is the average finalized "
        "reads per working day so far; Goal / Day is the steady daily pace the full goal requires. "
        "Median Turnaround is the median time "
        f"from submission to finalized read, and % under {int(SLA_HOURS)}h is the share within the "
        f"{int(SLA_HOURS)}-hour service level - both measured in business hours (Monday to Friday, 8am to "
        "6pm Central) over those finalized cases. Working days exclude weekends and company holidays. "
        "Weeks run Monday to Sunday.</p>"
        "</div>"
    )

    mr = {r[0]: r for r in data["month_rows"]}
    plain = (
        "Hello all,\n\n"
        f"Abdominal and cardiac finalized reads through Friday {asof_md} "
        "(formatted tables in the HTML version of this email).\n\n"
        f"{month_name}: abdominal {mr['Abdominal'][1]:,} of {mr['Abdominal'][4]:,} goal "
        f"({_rate(mr['Abdominal'][1], done)}/day vs {_rate(mr['Abdominal'][4], total)}/day goal); "
        f"cardiac {mr['Cardiac'][1]:,} of {mr['Cardiac'][4]:,} goal "
        f"({_rate(mr['Cardiac'][1], done)}/day vs {_rate(mr['Cardiac'][4], total)}/day goal).\n"
        f"Turnaround ({month_name}, business hours): abdominal median {_tat(mr['Abdominal'][5])} "
        f"({_slapct(mr['Abdominal'][6])} under {int(SLA_HOURS)}h), cardiac median "
        f"{_tat(mr['Cardiac'][5])} ({_slapct(mr['Cardiac'][6])} under {int(SLA_HOURS)}h)."
    )
    return SUBJECT, plain, html


def render_monthly(as_of: dt.date, actuals: dict) -> tuple[str, str, str]:
    """(subject, plain, html) for the month-end recap of the month containing ``as_of``
    (pass the last day of that month, so the whole month is complete). Sent on the first
    business day of the FOLLOWING month when that day is not a Monday - the weekly report
    already covers Monday month-starts. Subject: "<Month> Submission Goals"."""
    data = compute(as_of, actuals)
    month_name = as_of.strftime("%B")
    msub = f"Full month - all {data['total']} working days"
    ysub = f"January through {month_name}"
    subject = f"{month_name} Submission Goals"
    html = (
        f"<div style='{_FONT};font-size:14px;color:#1f2733'>"
        "<p>Hello all,</p>"
        f"<p>Here's how we finished the month on abdominal and cardiac finalized reads, with data "
        f"through the month of {month_name}.</p>"
        f"{_table(month_name, msub, 'Full-Month Goal', data['month_rows'], data['done'], data['total'])}"
        f"{_table(f'{as_of.year} Year to Date', ysub, 'Full-Year Goal', data['ytd_rows'], data['ydone'], data['ytotal'])}"
        '<p style="font-family:Calibri,Arial,sans-serif;font-size:11px;color:#6b7580;'
        'margin:18px 0 0;line-height:1.5">'
        "Counts are abdominal and cardiac cases finalized in the period - a case counts in the month "
        "and year its read was finalized (radiology tracked separately). Percent to Goal is actual as a "
        "share of the full-month (or full-year) goal. "
        "Actual / Day is the average finalized reads per working day; Goal / Day is the steady daily pace "
        "the full goal requires. Median Turnaround is the median time from submission to finalized read, "
        f"and % under {int(SLA_HOURS)}h is the share within the {int(SLA_HOURS)}-hour service level - both "
        "measured in business hours (Monday to Friday, 8am to 6pm Central) over those finalized cases. "
        "Working days exclude weekends and company holidays.</p>"
        "</div>"
    )
    mr = {r[0]: r for r in data["month_rows"]}
    plain = (
        "Hello all,\n\n"
        f"Abdominal and cardiac finalized reads for the month of {month_name} "
        "(formatted tables in the HTML version of this email).\n\n"
        f"{month_name}: abdominal {mr['Abdominal'][1]:,} of {mr['Abdominal'][4]:,} goal; "
        f"cardiac {mr['Cardiac'][1]:,} of {mr['Cardiac'][4]:,} goal.\n"
        f"Turnaround ({month_name}, business hours): abdominal median {_tat(mr['Abdominal'][5])} "
        f"({_slapct(mr['Abdominal'][6])} under {int(SLA_HOURS)}h), cardiac median "
        f"{_tat(mr['Cardiac'][5])} ({_slapct(mr['Cardiac'][6])} under {int(SLA_HOURS)}h)."
    )
    return subject, plain, html
