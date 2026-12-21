"""Unit tests for the non-submitter assist credit path (pure logic; no network).

Covers the parsing of OPD invoice-line comments, Calendly name/patient normalization,
the appointment-date bucketing + matched/unmatched/untracked split in build_counts, and
the additive merge into the consult-based counts.
"""
import datetime as dt

from core import assist_report as ar
from core import calendly_api as cal
from core import nonsubmitter_assists as ns

TRACKED = ar._ASSIST  # {lowercased name: canonical}


# ── comment parsing ──────────────────────────────────────────────────────────────
def test_parse_comment_basic():
    appt, patient, tier = ns._parse_comment("1/7/2026_Maggie Mullins_Exam Assist <15min (Non-EMA)  80.00")
    assert appt == dt.date(2026, 1, 7)
    assert patient == "Maggie Mullins"
    assert tier == "<15"


def test_parse_comment_double_underscore_and_bundled_service():
    appt, patient, _ = ns._parse_comment(
        "11/20/2026__Chiquita Rosinski_Echo - OP Sonographer Measurements (Non-EMA) 85.00 &Exam Assist <15min (Non-EMA)  80.01")
    assert appt == dt.date(2026, 11, 20)
    assert patient == "Chiquita Rosinski"


def test_parse_comment_trailing_space_in_patient():
    _, patient, _ = ns._parse_comment("11/05/2026_Buddy Cavalier Rescue _Echo - OP Sonographer Measurements 85.00 & Exam Assist <15min 80.00")
    assert patient == "Buddy Cavalier Rescue"


def test_parse_comment_extended_tier():
    _, _, tier = ns._parse_comment("11/10/2026_Neko Cichy_Echo 85.00 &  Exam Assist 16-30min (Non-EMA)  160.00")
    assert tier == "16-30"


def test_parse_comment_non_date_returns_none():
    assert ns._parse_comment("no date here")[0] is None
    assert ns._parse_comment("")[0] is None


# ── name / patient normalization ─────────────────────────────────────────────────
def test_normalize_sonographer_alias_and_case():
    assert cal.normalize_sonographer("Lanis K Davis", TRACKED) == "Lanis Davis"
    assert cal.normalize_sonographer("luis romero", TRACKED) == "Luis Romero"
    assert cal.normalize_sonographer("Megan Ducasse", TRACKED) == "Megan DuCasse"
    assert cal.normalize_sonographer("Francisco Zuniga", TRACKED) == "Francisco Zuniga"


def test_normalize_sonographer_untracked_is_none():
    assert cal.normalize_sonographer("Chelsea Parsons", TRACKED) is None
    assert cal.normalize_sonographer("", TRACKED) is None
    assert cal.normalize_sonographer(None, TRACKED) is None


def test_normalize_patient():
    assert cal.normalize_patient("Buddy Cavalier Rescue ") == "buddy cavalier rescue"
    assert cal.normalize_patient("__Chiquita  Rosinski") == "chiquita rosinski"
    assert cal.normalize_patient(None) == ""


def test_is_assist_event():
    assert cal._is_assist_event("1 Cardiac Assistance Appointment")
    assert cal._is_assist_event("Fine Needle Aspirate (1-30 minutes)")
    assert not cal._is_assist_event("M1 Abdomen Training- Small Dog")
    assert not cal._is_assist_event("Kick off call w/ Oncura Partners")
    assert not cal._is_assist_event(None)


# ── bucketing + match/unmatched/untracked split ──────────────────────────────────
def _assist(id_, clinic, patient, appt):
    return {"id": id_, "clinic_internal": 1, "clinic_id": clinic, "patient": patient,
            "appt": appt, "tier": "<15", "price": "80", "billed": appt.isoformat()}


def test_build_counts_buckets_by_appointment_date():
    a = _assist("1", "SVAMC61874", "Neko Cichy", dt.date(2026, 11, 10))   # Tue -> WO Mon 11/9
    b = _assist("2", "SVAMC61874", "Scarlett Sennert", dt.date(2026, 11, 11))
    cache = {"1": {"clinic": "SVAMC61874", "appt": "2026-11-10", "host_raw": "Katie Heuer"},
             "2": {"clinic": "SVAMC61874", "appt": "2026-11-11", "host_raw": "Francisco Zuniga"}}
    res = ns.build_counts([a, b], cache, TRACKED)
    assert res["weekly"]["2026-11-09"] == {"Katie Heuer": 1, "Francisco Zuniga": 1}
    assert res["daily"]["2026-11-10"] == {"Katie Heuer": 1}
    assert res["daily"]["2026-11-11"] == {"Francisco Zuniga": 1}
    assert len(res["attributed"]) == 2
    assert not res["unmatched"] and not res["untracked"]


def test_build_counts_unmatched_and_untracked():
    a = _assist("1", "SVAMC61874", "Ghost Dog", dt.date(2026, 11, 10))   # no calendly host
    b = _assist("2", "SVAMC61874", "Someone", dt.date(2026, 11, 10))     # host not tracked
    cache = {"1": {"clinic": "SVAMC61874", "appt": "2026-11-10", "host_raw": None},
             "2": {"clinic": "SVAMC61874", "appt": "2026-11-10", "host_raw": "Chelsea Parsons"}}
    res = ns.build_counts([a, b], cache, TRACKED)
    assert res["weekly"] == {} and res["daily"] == {}
    assert [r["id"] for r in res["unmatched"]] == ["1"]
    assert [r["id"] for r in res["untracked"]] == ["2"]


def test_merge_into_is_additive():
    base = {"weekly": {"2026-11-09": {"Francisco Zuniga": 5, "Katie Heuer": 3}}, "daily": {}}
    add = {"weekly": {"2026-11-09": {"Francisco Zuniga": 1, "Elyce Thomas": 2},
                      "2026-11-16": {"Katie Heuer": 1}}, "daily": {}}
    ns.merge_into(base, add)
    assert base["weekly"]["2026-11-09"] == {"Francisco Zuniga": 6, "Katie Heuer": 3, "Elyce Thomas": 2}
    assert base["weekly"]["2026-11-16"] == {"Katie Heuer": 1}


def test_merge_into_handles_empty_add():
    base = {"weekly": {"2026-11-09": {"Francisco Zuniga": 5}}, "daily": {}}
    ns.merge_into(base, {"weekly": {}, "daily": {}})
    assert base["weekly"]["2026-11-09"] == {"Francisco Zuniga": 5}


def test_cache_roundtrip(tmp_path):
    p = str(tmp_path / "cache.json")
    cache = {"18295": {"clinic": "SVAMC61874", "appt": "2026-11-10", "host_raw": "Katie Heuer"}}
    ns.save_cache(cache, p)
    assert ns.load_cache(p) == cache
    assert ns.load_cache(None) == {}
    assert ns.load_cache(str(tmp_path / "missing.json")) == {}
