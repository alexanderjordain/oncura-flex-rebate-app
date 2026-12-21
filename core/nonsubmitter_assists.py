"""Non-submitter assist credit — the assists the finalized-consult count misses.

Some clinics stopped submitting consults (e.g. they removed Oncura from their DICOM),
so their sonographer assists never become a finalized Consult with an AssistedBy and are
invisible to core.assist_report.build_counts. OPD still bills them: each shows up as an
InvoiceLineItem with NO linked Consult and a comment of the form
    M/D/YYYY_PatientName_<service(s)>  price
which carries the date, patient and clinic but NOT the sonographer.

This module:
  1. pulls those bill-verified assists from OPD (so we only credit what was billed),
  2. recovers the sonographer from Calendly (the scheduling system of record) by matching
     Clinic ID + patient + appointment date -> event host, and
  3. buckets them by APPOINTMENT date into the same {weekly, daily} shape build_counts
     returns, so they merge straight into the weekly report.

Attribution is cached per OPD line-item ID (PII-free: {id: {clinic, appt, host_raw}}) so
each billed assist is looked up in Calendly once, not every run. A billed assist whose
appointment isn't billed yet simply shows up on a later run (we bucket by the date it was
performed, so late bills land in their correct past week — the trailing window self-heals).

Read-only against OPD and Calendly. Nothing here writes to either system.
"""
from __future__ import annotations

import collections
import datetime as dt
import json
import os
import re

from . import calendly_api, opd_api

_ASSIST_IN_COMMENT = re.compile(r"exam assist", re.I)
# Tier token inside the comment, for the billing cross-check (not needed for the count).
_TIER_RE = re.compile(r"exam assist\s*(<?\s*15|16-?30|31-?45|46-?60|61\+)\s*min", re.I)
_INVOICELINEITEMS_PATH = f"{opd_api.BASE_URL}/InvoiceLineItems"


# ── OPD: clinic internal-id -> business ClinicID (the key Calendly stores) ────────
def clinic_business_keys(auth) -> dict[int, str]:
    """{Clinic internal Mendix id -> business ClinicID (e.g. 'SVAMC61874')}.

    InvoiceLineItem_Clinic is the internal id; Calendly's 'Clinic ID' invitee answer is
    the business key. This bridges them."""
    rows, total = opd_api._fetch_all(opd_api.CLINIC_PATH, auth=auth, params={"$select": "ClinicID"})
    if total is not None and total > len(rows):
        raise RuntimeError(f"Clinic key index truncated: {total} vs {len(rows)} — raise PAGE_SIZE.")
    out: dict[int, str] = {}
    for r in rows:
        m = opd_api._CLINIC_ID_RE.search(r.get("_entry_id") or "")
        cid = (r.get("ClinicID") or "").strip()
        if m and cid:
            out[int(m.group(1))] = cid
    return out


def _parse_comment(comment: str):
    """(appt_date, patient, tier) from an invoice-line comment, or (None, None, None)."""
    m = re.match(r"\s*(\d{1,2})/(\d{1,2})/(\d{4})(.*)", comment or "", re.S)
    if not m:
        return None, None, None
    try:
        appt = dt.date(int(m.group(3)), int(m.group(1)), int(m.group(2)))
    except ValueError:
        return None, None, None
    segs = [s.strip() for s in m.group(4).split("_") if s.strip()]
    patient = segs[0] if segs else None
    tm = _TIER_RE.search(comment or "")
    tier = tm.group(1).replace(" ", "") if tm else None
    return appt, patient, tier


def fetch_billed_assists(start: dt.date, end_excl: dt.date, *, auth=None) -> list[dict]:
    """Bill-verified non-submitter assists with LineItemDate in [start, end_excl):
    InvoiceLineItems with NO linked Consult and an 'Exam Assist' in the comment
    (cancellation/no-show fee lines excluded). Each dict:
    {id, clinic_internal, clinic_id, patient, appt (date), tier, price, billed (date)}.

    Keyed on LineItemDate >= start, which still captures every assist PERFORMED on/after
    `start` (a bill can only land on or after the appointment), so bucketing by appt date
    stays complete for the window."""
    auth = auth or opd_api.auth_from_secrets()
    ckeys = clinic_business_keys(auth)
    flt = (f"InvoiceLineItem_Consult eq null "
           f"and LineItemDate ge datetime'{start.isoformat()}T00:00:00' "
           f"and LineItemDate lt datetime'{end_excl.isoformat()}T00:00:00'")
    rows, total = opd_api._fetch_all(_INVOICELINEITEMS_PATH, auth=auth, params={"$filter": flt})
    if total is not None and total > len(rows):
        raise RuntimeError(f"InvoiceLineItems fetch truncated: {total} vs {len(rows)} — raise PAGE_SIZE.")
    out: list[dict] = []
    for r in rows:
        cm = r.get("Comment") or ""
        if "ancel" in cm:                       # cancellation / no-show fee — not an assist
            continue
        if not _ASSIST_IN_COMMENT.search(cm):   # measurement-only / other non-assist line
            continue
        appt, patient, tier = _parse_comment(cm)
        if not appt:
            continue
        try:
            internal = int(r.get("InvoiceLineItem_Clinic"))
        except (TypeError, ValueError):
            internal = None
        out.append({
            "id": str(r.get("ID") or r.get("LineItemID") or ""),
            "clinic_internal": internal,
            "clinic_id": ckeys.get(internal),
            "patient": patient,
            "appt": appt,
            "tier": tier,
            "price": r.get("Price"),
            "billed": (r.get("LineItemDate") or "")[:10],
        })
    return [a for a in out if a["id"]]


# ── Calendly attribution (cached per line-item id) ───────────────────────────────
def attribute(assists: list[dict], *, token=None, org=None, cache: dict | None = None) -> dict:
    """Fill the attribution cache for any assist not already in it. Cache is
    {line_item_id: {'clinic': ClinicID|None, 'appt': iso, 'host_raw': name|None}} — no
    patient names (PII) are stored. Calendly is queried only for uncached assists, one
    index per distinct appointment date. Returns the updated cache (a new dict)."""
    cache = dict(cache or {})
    need = [a for a in assists if a["id"] not in cache]
    if not need:
        return cache
    token = token or calendly_api.auth_token()
    org = org or calendly_api.organization_uri(token)
    by_date: dict[dt.date, list] = collections.defaultdict(list)
    for a in need:
        by_date[a["appt"]].append(a)
    for day, items in sorted(by_date.items()):
        idx = calendly_api.day_clinic_patient_index(day, token, org)
        for a in items:
            cid = (a["clinic_id"] or "").upper()
            host = None
            if cid:
                host = idx["by_patient"].get((cid, calendly_api.normalize_patient(a["patient"])))
                if host is None:
                    # patient name mismatch: attribute only if the clinic had exactly one
                    # assist (one host) that day — otherwise leave unmatched (ambiguous).
                    uniq = set(idx["by_clinic"].get(cid) or [])
                    if len(uniq) == 1:
                        host = next(iter(uniq))
            cache[a["id"]] = {"clinic": cid or None, "appt": a["appt"].isoformat(), "host_raw": host}
    return cache


def build_counts(assists: list[dict], cache: dict, tracked: dict) -> dict:
    """Bucket attributed assists by appointment date. `tracked` = {lower_name: canonical}
    (pass assist_report._ASSIST). Returns {weekly, daily, attributed, unmatched, untracked}:
      weekly/daily : {period_iso: {sonographer: n}} — only tracked sonographers
      attributed   : per-assist records that got credited (for the cross-check / preview)
      unmatched    : billed assists with no Calendly appointment found (can't credit yet)
      untracked    : billed assists whose Calendly host isn't a tracked sonographer
    """
    weekly = collections.defaultdict(collections.Counter)
    daily = collections.defaultdict(collections.Counter)
    attributed: list[dict] = []
    unmatched: list[dict] = []
    untracked: list[dict] = []
    for a in assists:
        c = cache.get(a["id"]) or {}
        host_raw = c.get("host_raw")
        son = calendly_api.normalize_sonographer(host_raw, tracked) if host_raw else None
        rec = {"id": a["id"], "clinic": a["clinic_id"], "patient": a["patient"],
               "appt": a["appt"].isoformat(), "tier": a["tier"], "host_raw": host_raw}
        if son:
            d = a["appt"]
            mon = d - dt.timedelta(days=d.weekday())
            weekly[mon.isoformat()][son] += 1
            daily[d.isoformat()][son] += 1
            attributed.append({**rec, "son": son})
        elif host_raw:
            untracked.append(rec)
        else:
            unmatched.append(rec)
    return {"weekly": {k: dict(v) for k, v in weekly.items()},
            "daily": {k: dict(v) for k, v in daily.items()},
            "attributed": attributed, "unmatched": unmatched, "untracked": untracked}


def nonsubmitter_counts(start: dt.date, end_excl: dt.date, *, tracked: dict,
                        cache: dict | None = None, auth=None, token=None) -> dict:
    """End-to-end: fetch bill-verified non-submitter assists over [start, end_excl),
    attribute via Calendly (cached), and bucket. Returns the build_counts() dict plus
    'cache' (the updated attribution cache, for the caller to persist)."""
    assists = fetch_billed_assists(start, end_excl, auth=auth)
    cache = attribute(assists, token=token, cache=cache)
    res = build_counts(assists, cache, tracked)
    res["cache"] = cache
    return res


# ── Merge into the consult-based counts ──────────────────────────────────────────
def merge_into(counts: dict, add: dict) -> dict:
    """Add non-submitter weekly/daily counts into a build_counts()-shaped dict, in place."""
    for scope in ("weekly", "daily"):
        tgt = counts.setdefault(scope, {})
        for period, subs in add.get(scope, {}).items():
            dst = tgt.setdefault(period, {})
            for son, n in subs.items():
                dst[son] = dst.get(son, 0) + n
    return counts


# ── Cache persistence (PII-free JSON) ────────────────────────────────────────────
def load_cache(path: str | None) -> dict:
    if path and os.path.exists(path):
        try:
            with open(path, encoding="utf-8") as f:
                return json.load(f)
        except Exception:
            return {}
    return {}


def save_cache(cache: dict, path: str | None) -> None:
    if not path:
        return
    os.makedirs(os.path.dirname(path) or ".", exist_ok=True)
    with open(path, "w", encoding="utf-8") as f:
        json.dump(cache, f, indent=0, sort_keys=True)
