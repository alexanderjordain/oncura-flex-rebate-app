"""Calendly API client — used only to recover the SONOGRAPHER behind an assist that
OPD billed manually (a clinic that stopped submitting consults, so the assist never
became a finalized Consult with an AssistedBy).

The weekly assist report counts bill-verified assists from OPD. For the handful of
non-submitting clinics, the billed assist exists only as an OPD InvoiceLineItem with
no linked Consult, which carries the patient + date + clinic but NOT the sonographer.
Calendly is the scheduling system of record, so each completed assist APPOINTMENT has
the host (= the sonographer) plus the Clinic ID and Patient Name as invitee answers.
We match (Clinic ID + Patient + date) -> host and credit that sonographer.

Read-only. Auth = a Calendly Personal Access Token in st.secrets CALENDLY_TOKEN
(or the CALENDLY_TOKEN env var, for the GitHub Actions runner). No secret is stored
in this module; nothing here writes to Calendly.

Cost note: Calendly has no clinic/patient filter, so pinning a clinic's events on a
day means reading every assist event's invitees for that day (~100 org-wide). Callers
MUST cache attribution (see core.nonsubmitter_assists) so each billed assist is
looked up once, not every run.
"""
from __future__ import annotations

import datetime as dt
import os
import re
import time
from zoneinfo import ZoneInfo

import requests

_ET = ZoneInfo("America/New_York")
_API = "https://api.calendly.com"
REQUEST_TIMEOUT = 60

# Calendly user_name -> report-canonical sonographer, only where they differ. Everything
# else is matched case-insensitively against core.assist_report's tracked set, so only
# genuine spelling differences need listing here.
_NAME_ALIASES = {
    "lanis k davis": "Lanis Davis",
}

# An event counts as an assist appointment when its name contains one of these. Calendly
# also hosts trainings, follow-ups, installs, knobology, interviews and meetings — those
# are NOT assists and are skipped (also cuts the invitee calls we make per day).
_ASSIST_NAME_RE = re.compile(r"assist|fine needle", re.I)


# ── Auth ─────────────────────────────────────────────────────────────────────────
def auth_token() -> str:
    """Calendly PAT from st.secrets CALENDLY_TOKEN, falling back to the env var (CI).
    Raises a clear error if neither is set. Streamlit is imported lazily so this module
    loads cleanly under pytest and the headless runner."""
    tok = None
    try:
        import streamlit as st  # noqa: PLC0415
        tok = st.secrets.get("CALENDLY_TOKEN")
    except Exception:
        tok = None
    tok = tok or os.environ.get("CALENDLY_TOKEN")
    if not tok:
        raise RuntimeError(
            "Calendly token not configured. Set CALENDLY_TOKEN in .streamlit/secrets.toml "
            "(locally) or as the CALENDLY_TOKEN env var / GitHub secret (CI)."
        )
    return str(tok).strip()


def _headers(token: str) -> dict:
    return {"Authorization": f"Bearer {token}"}


def _get(url: str, token: str, params: dict | None = None) -> dict:
    """GET with 429 back-off (honors Retry-After). Raises on other 4xx/5xx."""
    for _ in range(6):
        r = requests.get(url, headers=_headers(token), params=params, timeout=REQUEST_TIMEOUT)
        if r.status_code == 429:
            time.sleep(float(r.headers.get("Retry-After", "2")) + 0.5)
            continue
        r.raise_for_status()
        return r.json()
    r.raise_for_status()
    return {}


def organization_uri(token: str) -> str:
    """The current user's organization URI (needed to scope event queries)."""
    return _get(f"{_API}/users/me", token)["resource"]["current_organization"]


# ── Name / text normalization ──────────────────────────────────────────────────
def normalize_sonographer(user_name: str | None, tracked: dict) -> str | None:
    """Map a Calendly host name to the report's canonical sonographer, or None if the
    host is not a tracked sonographer. `tracked` is {lowercased_name: canonical} (pass
    assist_report._ASSIST). Aliases handle genuine spelling differences."""
    if not user_name:
        return None
    key = " ".join(str(user_name).split()).lower()
    key = _NAME_ALIASES.get(key, user_name).strip() if key in _NAME_ALIASES else user_name
    return tracked.get(" ".join(str(key).split()).lower())


def normalize_patient(name: str | None) -> str:
    """Normalize a patient name for matching across OPD invoice comments and Calendly
    answers: lowercase, drop underscores (invoice comments embed them), collapse spaces."""
    if not name:
        return ""
    return " ".join(str(name).replace("_", " ").split()).lower()


def _is_assist_event(name: str | None) -> bool:
    return bool(name and _ASSIST_NAME_RE.search(name))


def _invitee_field(inv: dict, prefix: str) -> str | None:
    for qa in (inv.get("questions_and_answers") or []):
        if (qa.get("question") or "").strip().lower().startswith(prefix):
            return (qa.get("answer") or "").strip()
    return None


# ── Fetch ─────────────────────────────────────────────────────────────────────
def _day_window_utc(day: dt.date) -> tuple[str, str]:
    """RFC3339 UTC [min, max) covering the given US-Eastern calendar day, padded so a
    start_time near midnight (either DST offset) is not clipped."""
    start_local = dt.datetime.combine(day, dt.time(0, 0), tzinfo=_ET) - dt.timedelta(hours=2)
    end_local = dt.datetime.combine(day, dt.time(23, 59, 59), tzinfo=_ET) + dt.timedelta(hours=2)
    f = "%Y-%m-%dT%H:%M:%SZ"
    return start_local.astimezone(dt.timezone.utc).strftime(f), end_local.astimezone(dt.timezone.utc).strftime(f)


def assist_events_for_day(day: dt.date, token: str, org: str) -> list[dict]:
    """Active (non-canceled) assist-type events whose start_time falls on `day` (Eastern).
    Returns [{uuid, name, start_utc, host_raw}]. Non-assist event types are skipped."""
    lo, hi = _day_window_utc(day)
    out: list[dict] = []
    url = f"{_API}/scheduled_events"
    params = {"organization": org, "status": "active",
              "min_start_time": lo, "max_start_time": hi,
              "count": 100, "sort": "start_time:asc"}
    while True:
        d = _get(url, token, params)
        for e in d["collection"]:
            if not _is_assist_event(e.get("name")):
                continue
            # keep only events whose Eastern start date is exactly `day` (the pad can admit neighbors)
            try:
                st_utc = dt.datetime.strptime(e["start_time"][:19], "%Y-%m-%dT%H:%M:%S").replace(tzinfo=dt.timezone.utc)
            except Exception:
                continue
            if st_utc.astimezone(_ET).date() != day:
                continue
            mem = e.get("event_memberships") or []
            host = mem[0].get("user_name") if mem else None
            out.append({"uuid": e["uri"].rsplit("/", 1)[-1], "name": e.get("name"),
                        "start_utc": e["start_time"], "host_raw": host})
        nxt = d["pagination"].get("next_page")
        if not nxt:
            break
        url, params = nxt, None
    return out


def event_invitees(uuid: str, token: str) -> list[dict]:
    """Invitees of a scheduled event, each as {clinic_id, patient, email, status}."""
    out: list[dict] = []
    d = _get(f"{_API}/scheduled_events/{uuid}/invitees", token, {"count": 100})
    for i in d["collection"]:
        out.append({
            "clinic_id": (_invitee_field(i, "clinic id") or "").upper(),
            "patient": _invitee_field(i, "patient name"),
            "email": i.get("email"),
            "status": i.get("status"),
        })
    return out


def day_clinic_patient_index(day: dt.date, token: str, org: str) -> dict:
    """Build {(CLINIC_ID, patient_norm): host_raw} for every assist event on `day`.
    Also returns a per-(clinic, host) fallback count so a caller can attribute an
    unambiguous single-assist clinic-day even when the patient name doesn't match.
    Returns {'by_patient': {...}, 'by_clinic': {CLINIC_ID: [host_raw, ...]}}."""
    by_patient: dict[tuple, str] = {}
    by_clinic: dict[str, list] = {}
    for e in assist_events_for_day(day, token, org):
        for inv in event_invitees(e["uuid"], token):
            cid = inv["clinic_id"]
            if not cid:
                continue
            host = e["host_raw"]
            by_patient[(cid, normalize_patient(inv["patient"]))] = host
            by_clinic.setdefault(cid, []).append(host)
    return {"by_patient": by_patient, "by_clinic": by_clinic}
