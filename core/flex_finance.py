"""FLEX finance-company remittance -> SaasAnt imports.

Produces up to three imports from one remittance (SOP-6 upload order: scan invoices, then flex
payments, then scan payments). The original remittance columns are preserved and the SaasAnt
columns appended, so each import is human-auditable next to its source.

CRITICAL: 'Ref No (Receive Payment No)' must be UNIQUE per row, or SaasAnt collapses all rows
into one payment booked against the first customer. 'Reference No' is a constant label.

Per-company rules:
  GreatAmerica : all flex (Maintenance charges). Ref 'GA-{Payment Invoice Number}', label 'FlexGreat America'.
  OnePlace     : flex + scan mixed, split by cents. Ref 'OPC{Contract #}'.
                 flex label 'FlexOnePlace'; scan label 'OnePlaceScan' (scan packages must
                 NOT carry the flex label).
  NewLane      : ONE remittance mixes flex + scan. Split by cents -> whole-dollar (.00) = scan
                 package, non-round = flex. Flex Ref 'FlexNewLane - n' / label 'FlexNewLane';
                 scan Ref 'NewLaneScan - n' / label 'NewLaneScan'. Scan needs invoices uploaded
                 BEFORE payments, with matching Invoice numbers.
"""
from __future__ import annotations

import re

import pandas as pd

from .opd_adapter import coerce_amount

PAYMENT_METHOD = "Wire"
DEPOSIT_TO = "Undeposited Funds"
SCAN_ITEM = "Telemedicine-ScanPackage"
SCAN_CLASS = "03-Telemedicine"
SCAN_TERMS = "SCAN"

COMPANY_META = {
    "GreatAmerica": {"flex_label": "FlexGreat America", "scan_label": None, "bank_feed": "Account Services"},
    # OnePlace mixes flex + scan in one remittance (split by cents). Scan packages
    # get their OWN label so they're never tagged as flex — the scan_label used to
    # be "FlexOnePlace" (same as flex), which mislabeled scan rows as flex.
    "OnePlace": {"flex_label": "FlexOnePlace", "scan_label": "OnePlaceScan", "bank_feed": "Origin Bank Midwest"},
    "NewLane": {"flex_label": "FlexNewLane", "scan_label": "NewLaneScan", "bank_feed": "New Lane"},
    # FPLeasing ("Loan & Leasing Services" on remittances) is SCAN-ONLY. One row =
    # one wire = one scan invoice + one received payment. No flex/credit-memo
    # mechanism. Bank-feed label set to exactly how it reads in the QBO bank
    # feed ("Fp Leasing Group", confirmed 2026-06-17) so the operator can match it.
    "FPLeasing": {"flex_label": None, "scan_label": "FPLeasingScan", "bank_feed": "Fp Leasing Group"},
}

RECEIVE_PAYMENT_COLS = [
    "PaymentDate", "Customer", "Payment Method", "Deposit To Account Name",
    "Ref No (Receive Payment No)", "Amount", "Reference No",
]
SCAN_INVOICE_COLS = [
    "Invoice No", "Customer", "Invoice Date", "Product/Service Description",
    "Product/Service Quantity", "Product/Service Rate", "Product/Service Amount",
    "Product/Service Class", "Terms",
]


def guess_columns(company: str, cols) -> dict:
    """Best-effort {customer, amount, id, contract} column names for a remittance.

    GreatAmerica statements carry TWO identifiers per row:
      - Payment Invoice Number (8-digit numeric, e.g. 41983392) — used to build
        the SaasAnt Ref No 'GA-41983392'
      - ContractID (dashed format, e.g. 021-1995483-000) — used to look up the
        clinic in flex_master.contract_greatamerica

    `id` is the Ref-No source; `contract` is the lookup key. For non-GA
    companies the two collapse: contract IS the ref source.

    Candidate-priority matching so specific names win over loose substrings
    (e.g. 'Customer Name' over 'Contract Vendor Customer Number'; 'PTB Received'
    over 'Payments Received' which is a count, not dollars).
    """
    low = [str(c).lower() for c in cols]

    def pick(cands, default=0):
        for k in cands:
            for i, c in enumerate(low):
                if k in c:
                    return i
        return default

    def maybe_pick(cands):
        for k in cands:
            for i, c in enumerate(low):
                if k in c:
                    return cols[i]
        return None

    customer = pick(["customer_name", "customer name", "customer"])
    if company == "FPLeasing":
        # FP Leasing / Highland Capital remittances carry a GROSS "Amount" column
        # plus a NET-to-Oncura column (after the finance co's service fee). The net
        # column is what matches the QBO bank feed, so invoice + receive payment
        # against it, never the gross (which runs ~$15 high on the fee and leaves an
        # unmatched $15 in QBO). The net column is named by partner: "Due to Oncura"
        # (FP Leasing / Loan & Leasing Services) and "Due Dealer" (Highland Capital).
        # Match both ahead of the generic "amount" so the gross never wins.
        amount = pick(["due to oncura", "due_to_oncura", "due dealer", "due_dealer",
                       "amount paid", "amount"])
        # INVOICE # is FP Leasing's own reference (e.g., EQ42901) — unique per
        # row, used to build the SaasAnt Ref No 'FPL-{invoice_number}'.
        ident = pick(["invoice #", "invoice"])
        contract = None
    elif company == "GreatAmerica":
        amount = pick(["payment_amount", "ptb received", "ptb", "paid", "amount"])
        ident = pick(["payment invoice", "invoice"])
        # GA: contract lookup uses the dashed ContractID column (separate from
        # Payment Invoice Number). Match 'contractid' before 'contract' to win
        # against 'Contract Vendor Customer Number'.
        contract = maybe_pick(["contractid", "contract id", "contract_id"])
    else:
        amount = pick(["payment_amount", "ptb received", "ptb", "paid", "amount"])
        ident = pick(["contract_id", "contract #", "contract"])
        contract = None  # non-GA companies collapse the two
    return {
        "customer": cols[customer],
        "amount": cols[amount],
        "id": cols[ident],
        "contract": contract,
    }


def is_whole_dollar(amount) -> bool:
    """True when the amount has no cents (NewLane scan-package signature)."""
    try:
        return round(float(amount) * 100) % 100 == 0
    except (TypeError, ValueError):
        return False


def is_oneplace_flex_contract(contract) -> bool:
    """Per Cash SOP-9: OnePlace flex contracts begin with '04' (5 digits) — anything else
    on a OnePlace remittance is a scan package. The export sometimes pads with a leading
    zero ('004...'), so accept either form."""
    s = str(contract or "").strip()
    # Strip a trailing '.0' float artifact ('40010172988.0' -> '40010172988')
    if "." in s:
        head, _, tail = s.partition(".")
        if tail.strip("0") == "":
            s = head
    return s.startswith("04") or s.startswith("004")


def translate_name(name, name_map: dict):
    """Finance/legal name -> QB payee. Returns (qb_name, found).

    Match is case-insensitive AND whitespace-collapsed so a stored mapping for
    'ABC Animal Hospital, LLC' still hits when the remittance prints it as
    'Abc Animal Hospital,  LLC' (extra space) or all-caps. Other lookups in
    the app (flex_credits._clinic_lookup, flex_unused.match_activity) already
    normalize this way — translate_name is the historical odd one out.
    """
    m = (name_map or {}).get("map", name_map or {})
    raw = str(name).strip()
    if raw in m:
        return m[raw], True
    # Build a case-folded / whitespace-collapsed index on the fly.
    norm = " ".join(raw.casefold().split())
    for k, v in m.items():
        if " ".join(str(k).casefold().split()) == norm:
            return v, True
    return raw, False


def normalize_contract(c) -> str:
    """Strip a float artifact like '40010172988.00' -> '40010172988' while preserving
    leading-zero string contracts ('000000018333')."""
    s = str(c).strip()
    if "." in s:
        head, _, tail = s.partition(".")
        if tail.strip("0") == "":
            s = head
    return s


def strip_invoice_prefix(value) -> str:
    """FP Leasing invoice #s arrive with an alphabetic prefix (EQ42901,
    EQM43234, EQM43612). Accounting needs the bare NUMERIC invoice number —
    no prefix — in both the remittance Invoice # column and the SaasAnt Ref No,
    because that's what reconciles in QBO. Drop a leading run of non-digits and
    a stray '.0' float artifact from xlsx reads. Returns '' when nothing usable
    is left (None / NaN / blank), letting callers fall back to a sequence no.

    Note: this collapses the alpha prefix, so two invoices that differ ONLY by
    prefix (EQ42901 vs EQM42901) would map to the same number. FP Leasing's
    numbers are distinct in their digits, and the per-row Ref-No dedup suffix
    still guards SaasAnt uniqueness, but flag it if a future remittance shows
    digit-identical invoice #s under different prefixes.
    """
    if value is None:
        return ""
    s = str(value).strip()
    if not s or s.lower() == "nan":
        return ""
    if "." in s:
        head, _, tail = s.partition(".")
        if tail.strip("0") == "":
            s = head
    return re.sub(r"^\D+", "", s)


def make_ref_no(company: str, kind: str, *, invoice_number=None, contract=None, seq=None) -> str:
    if company == "GreatAmerica":
        inv = "" if invoice_number is None else str(invoice_number).strip()
        if inv and inv.lower() != "nan":
            return f"GA-{inv}"
        # GA can omit the Payment Invoice Number; fall back to the (dashed)
        # ContractID so the row still gets a unique, traceable Ref No rather than
        # a bare 'GA-' that would collide across blank-invoice rows.
        c = "" if contract is None else str(contract).strip()
        return f"GA-{c}" if c and c.lower() != "nan" else f"GA-{seq}"
    if company == "OnePlace":
        c = normalize_contract(contract)
        # flex contracts are padded with a leading zero in the export -> strip for flex;
        # scan contracts' leading zeros are significant -> keep (matches the SaasAnt templates)
        if kind == "flex":
            c = c.lstrip("0") or c
        return f"OPC{c}"
    if company == "NewLane":
        return f"NewLaneScan - {seq}" if kind == "scan" else f"FlexNewLane - {seq}"
    if company == "FPLeasing":
        # Ref No keeps the 'FPL-' system prefix (accounting wants it), but the
        # invoice # itself must be the bare NUMERIC value — strip the alphabetic
        # EQ/EQM prefix so 'EQ42901' -> 'FPL-42901', matching the (also stripped)
        # Invoice # column. Falls back to seq only if the invoice # is missing.
        return f"FPL-{strip_invoice_prefix(invoice_number) or seq}"
    return f"{company}-{kind}-{invoice_number or contract or seq}"


def _date_str(d):
    try:
        return d.strftime("%m/%d/%Y")
    except AttributeError:
        return str(d)


def _assert_unique(values, where):
    vals = list(values)
    if len(set(vals)) != len(vals):
        dupes = {v for v in vals if vals.count(v) > 1}
        raise ValueError(f"Non-unique Ref No in {where} (SaasAnt will collapse rows): {sorted(map(str, dupes))[:10]}")


def build_contract_qb_map(flex_clinics: list[dict], company: str,
                          extras: dict | None = None) -> dict:
    """Build ``{contract_id: qb_name}`` for one finance company.

    Merges two sources:
      1. The per-clinic ``contract_<company>`` field on each flex_master record
         (curated, immutable, the structural source of truth)
      2. The optional ``extras`` dict — operator-added contracts persisted in
         ``data/contract_qb_map.json`` for clinics that aren't yet (or aren't
         going to be) in flex_master

    Used to resolve remittance rows that carry only a contract ID (typical for
    GreatAmerica — the customer-name column is blank or full of legal-entity
    boilerplate). The contract ID is immutable where clinic names can vary in
    formatting between systems.
    """
    field_by_company = {
        "GreatAmerica": "contract_greatamerica",
        "OnePlace":     "contract_oneplace",
        "NewLane":      "contract_newlane",
    }
    field = field_by_company.get(company)
    if not field:
        return dict(extras or {})
    out: dict[str, str] = {}
    for c in flex_clinics:
        contract = (c.get(field) or "").strip()
        qb_name = (c.get("qb_name") or "").strip()
        if contract and qb_name:
            out[contract] = qb_name
    # Operator-added entries overlay; they win if duplicated (operator's
    # latest edit is the most recent intent).
    for k, v in (extras or {}).items():
        k = (k or "").strip()
        v = (v or "").strip()
        if k and v:
            out[k] = v
    return out


# Companies where contract-ID lookup is the PRIMARY resolution path (not just
# a fallback to name-based mapping). For these companies the remittance's
# customer-name column is unreliable or absent, so unresolved rows surface as
# 'contract:022-XXX' in the unmapped list — the operator maps by contract.
CONTRACT_PRIMARY_COMPANIES = {"GreatAmerica"}

# Partners that legitimately send MORE THAN ONE remittance per month. For these,
# finding the month already in the ledger is expected (not a re-upload signal),
# so Stage 1's month-level pre-check should inform rather than gate. The
# exact-file-hash check and per-row fingerprint dedup still protect against true
# double-posting.
MULTI_REMITTANCE_COMPANIES = {"GreatAmerica"}


def process_remittance(
    df: pd.DataFrame,
    company: str,
    *,
    customer_col: str,
    amount_col: str,
    id_col: str | None,
    contract_id_col: str | None = None,
    payment_date,
    invoice_date,
    start_invoice_no: int,
    name_map: dict,
    contract_qb_map: dict | None = None,
    split: str = "by_cents",
    payment_splits: dict | None = None,
):
    """Turn a remittance into SaasAnt imports.

    split: 'by_cents' (NewLane: whole-dollar=scan, else flex), 'all_flex', or 'all_scan'.
    contract_qb_map: optional ``{contract_id: qb_name}`` lookup. For GreatAmerica
      the remittance carries only a ContractID column (no usable customer name),
      so when this map is provided and the row's contract matches, we use the
      mapped QB name directly. Falls through to name-based ``translate_name``
      when no contract match is found.
    payment_splits: optional ``{incoming_qb_customer: [{"qb_customer": str,
      "amount": float}, ...]}``. Some finance companies wire ONE combined payment
      that actually covers two clinics on a shared contract (e.g. River Trail:
      GreatAmerica pays both Tulsa + Memorial under one ContractID, resolving to a
      single QB customer). When a resolved row's ``_qb_customer`` matches a key
      here AND its amount equals the sum of the part amounts (within 1 cent), the
      row is fanned out into one row per part so each clinic gets its own payment
      and credit memo. Rows that don't match — or whose amount doesn't equal the
      split total — pass through unchanged.
    Returns dict: flex_payments, scan_invoices, scan_payments (DataFrames), plus summary + unmapped.
    Original columns are preserved; SaasAnt columns are appended.
    """
    work = df.copy()
    # Drop only genuine summary/total rows (e.g. a trailing "Pass-Thru received"
    # line). A real payment carries SOME identifier — but GreatAmerica can issue
    # a real payment with a BLANK Payment Invoice Number yet a valid ContractID
    # (confirmed on a live GA remittance — it silently lost a clinic's payment),
    # so keying the drop on id_col alone is wrong. Keep a row when EITHER the
    # invoice id OR the contract id is populated; drop only when both are blank.
    def _nonblank(col):
        return (work[col].notna()
                & work[col].astype(str).str.replace("\xa0", " ").str.strip().ne(""))
    _id_cols = [c for c in (id_col, contract_id_col) if c and c in work.columns]
    if _id_cols:
        has_id = _nonblank(_id_cols[0])
        for c in _id_cols[1:]:
            has_id = has_id | _nonblank(c)
        work = work[has_id]
    # Column used for QB-customer lookup. For GA this is the ContractID column
    # (dashed format) — distinct from id_col which is Payment Invoice Number
    # (used for the SaasAnt Ref No). For non-GA the two collapse.
    lookup_col = contract_id_col or id_col
    # Customer name may be blank for GreatAmerica. When a contract_qb_map is
    # supplied AND the contract resolves, we still accept the row; otherwise
    # fall back to the historical "must have a name" filter.
    if contract_qb_map and lookup_col and lookup_col in work.columns:
        keep_mask = work[customer_col].notna() | work[lookup_col].astype(str).str.strip().isin(contract_qb_map)
        work = work[keep_mask]
    else:
        work = work[work[customer_col].notna()]
    work = work.reset_index(drop=True)
    amounts = work[amount_col].map(coerce_amount)
    work = work[amounts != 0].reset_index(drop=True)
    amounts = work[amount_col].map(coerce_amount)

    # Resolve QB customer for each row. Contract-based map wins when both the
    # contract and a name lookup exist — the contract → QB mapping is curated
    # in flex_master.json and authoritative; the name_map is best-effort.
    qb_pairs = [translate_name(n, name_map) for n in work[customer_col]]
    qb_customers: list[str] = []
    unmapped_set: set[str] = set()
    # For companies where contract is the primary key (GreatAmerica), surface
    # unmapped rows as {contract, remittance_name} so the UI resolver can show
    # the contract ID as the actionable key with the legal name as context.
    contract_primary = company in CONTRACT_PRIMARY_COMPANIES
    unmapped_contracts: dict[str, str] = {}  # {contract_id: remittance_legal_name}
    for i, (qb_from_name, name_found) in enumerate(qb_pairs):
        # Contract lookup uses lookup_col (ContractID for GA, id_col for others).
        lookup_id = (str(work[lookup_col].iloc[i]).strip()
                     if lookup_col and lookup_col in work else "")
        qb_from_contract = (contract_qb_map or {}).get(lookup_id) if lookup_id else None
        if qb_from_contract:
            qb_customers.append(qb_from_contract)
            continue
        qb_customers.append(qb_from_name)
        if name_found and not contract_primary:
            continue
        raw_name = str(work[customer_col].iloc[i]).strip() if pd.notna(work[customer_col].iloc[i]) else ""
        if contract_primary and lookup_id:
            # GA + unresolved → record the contract; later UI maps it to QB name.
            unmapped_contracts.setdefault(lookup_id, raw_name)
        elif not name_found:
            unmapped_set.add(raw_name or f"contract:{lookup_id}")
    work["_qb_customer"] = qb_customers
    unmapped = sorted(unmapped_set)

    if split == "all_flex":
        kinds = ["flex"] * len(work)
    elif split == "all_scan":
        kinds = ["scan"] * len(work)
    elif split == "by_contract_prefix_oneplace":
        # Per Cash SOP-9: OnePlace classifies by contract prefix, not by cents.
        # by_cents misfires when a FLEX payment happens to be a whole-dollar amount.
        contract_vals = list(work[id_col]) if id_col and id_col in work else [None] * len(work)
        kinds = ["flex" if is_oneplace_flex_contract(c) else "scan" for c in contract_vals]
    else:  # by_cents (NewLane, fallback)
        kinds = ["scan" if is_whole_dollar(a) else "flex" for a in amounts]
    work["_kind"] = kinds
    work["_amount"] = amounts.round(2)

    # Payment split: fan a single combined payment out into one row per clinic
    # when the resolved QB customer is a split key AND the row amount equals the
    # sum of that key's part amounts (within 1 cent). River Trail is the live
    # case: GreatAmerica wires ONE payment under a shared ContractID that resolves
    # to a single QB customer but actually covers two clinics. We copy the source
    # row per part (preserving contract/id columns so Ref No generation still
    # produces unique refs via the -2 dedup suffix), overriding only _qb_customer
    # and _amount. Non-matching rows pass through untouched.
    if payment_splits:
        pieces = []
        for i in range(len(work)):
            row = work.iloc[[i]]
            key = row["_qb_customer"].iloc[0]
            parts = payment_splits.get(key)
            if parts and abs(float(row["_amount"].iloc[0])
                             - sum(float(p["amount"]) for p in parts)) <= 0.01:
                for p in parts:
                    part_row = row.copy()
                    part_row["_qb_customer"] = p["qb_customer"]
                    part_row["_amount"] = round(float(p["amount"]), 2)
                    pieces.append(part_row)
            else:
                pieces.append(row)
        if pieces:
            work = pd.concat(pieces, ignore_index=True)

    meta = COMPANY_META.get(company, {"flex_label": f"Flex{company}", "scan_label": f"{company}Scan"})
    flex = work[work["_kind"] == "flex"].reset_index(drop=True)
    scan = work[work["_kind"] == "scan"].reset_index(drop=True)

    flex_payments = _build_payments(flex, company, "flex", meta["flex_label"], payment_date, id_col,
                                    contract_col=contract_id_col)

    scan_invoices = pd.DataFrame()
    scan_payments = pd.DataFrame()
    if len(scan):
        invoice_nos = list(range(int(start_invoice_no), int(start_invoice_no) + len(scan)))
        scan_invoices = _build_scan_invoices(scan, invoice_nos, invoice_date,
                                             company=company, id_col=id_col)
        scan_payments = _build_payments(
            scan, company, "scan", meta["scan_label"], payment_date, id_col,
            invoice_nos=invoice_nos, contract_col=contract_id_col,
        )

    return {
        "flex_payments": flex_payments,
        "scan_invoices": scan_invoices,
        "scan_payments": scan_payments,
        "unmapped": unmapped,
        # For contract-primary companies (GA): list of {contract, remittance_name}
        # for rows where the contract isn't in contract_qb_map. UI uses this to
        # render a contract-based resolver instead of the legal-name one.
        "unmapped_contracts": [
            {"contract": k, "remittance_name": v}
            for k, v in sorted(unmapped_contracts.items())
        ],
        "summary": {
            "flex_count": len(flex), "scan_count": len(scan),
            "flex_total": round(float(flex["_amount"].sum()), 2) if len(flex) else 0.0,
            "scan_total": round(float(scan["_amount"].sum()), 2) if len(scan) else 0.0,
            "total": round(float(work["_amount"].sum()), 2),
            "next_invoice_no": (int(start_invoice_no) + len(scan)) if len(scan) else int(start_invoice_no),
        },
    }


def _passthrough(src: pd.DataFrame) -> pd.DataFrame:
    return src.drop(columns=[c for c in src.columns if c.startswith("_")]).reset_index(drop=True)


def _build_payments(src, company, kind, label, payment_date, id_col, invoice_nos=None, contract_col=None):
    if not len(src):
        return pd.DataFrame()
    out = _passthrough(src)
    n = len(src)

    bases, refs, seen = [], [], {}
    for i in range(n):
        ident = src[id_col].iloc[i] if id_col and id_col in src else None
        # GA: the Ref No's contract fallback is the dashed ContractID (a separate
        # column) so a blank Payment Invoice Number doesn't yield a bare 'GA-'.
        # For other companies contract_col is None and this collapses to ident.
        contract_ident = src[contract_col].iloc[i] if contract_col and contract_col in src else ident
        base = make_ref_no(company, kind, invoice_number=ident, contract=contract_ident, seq=i + 1)
        bases.append(base)
        # a clinic paying twice in one remittance would collide; suffix to keep SaasAnt-unique
        if base in seen:
            seen[base] += 1
            refs.append(f"{base}-{seen[base]}")
        else:
            seen[base] = 1
            refs.append(base)

    customer = src["_qb_customer"].values
    amount = src["_amount"].values

    if company == "OnePlace":
        out["OPDAdd"] = bases
        out["Customer"] = customer
        out["Payment Method"] = PAYMENT_METHOD
        out["Deposit To Account Name"] = DEPOSIT_TO
        out["Ref No (Receive Payment No)"] = refs
        out["Amount"] = amount
        out["Reference No"] = label
        out["PaymentDate"] = _date_str(payment_date)
        out["Invoice No"] = invoice_nos if invoice_nos is not None else ["" for _ in range(n)]
    else:
        out["PaymentDate"] = _date_str(payment_date)
        out["Customer"] = customer
        out["Payment Method"] = PAYMENT_METHOD
        out["Deposit To Account Name"] = DEPOSIT_TO
        out["Ref No (Receive Payment No)"] = refs
        out["Amount"] = amount
        out["Reference No"] = label
        if invoice_nos is not None:
            if company == "FPLeasing" and id_col:
                # One invoice-number column only. FP's own invoice # is preserved
                # in the Ref No (FPL-<n>); the column under the remittance's own
                # Invoice # header now carries the GENERATED SaasAnt invoice
                # number this payment applies to. Overwrite that passthrough
                # column in place so there's no duplicate 'Invoice No' column.
                out[id_col] = invoice_nos
            else:
                out["Invoice No"] = invoice_nos

    _assert_unique(out["Ref No (Receive Payment No)"], f"{company} {kind} payments")
    return out


def _build_scan_invoices(src, invoice_nos, invoice_date, company=None, id_col=None):
    out = _passthrough(src)
    # FP Leasing: drop the remittance's own Invoice # passthrough column (FP's
    # number, preserved on the payment's Ref No) so the invoice file carries a
    # single invoice-number column — the canonical SaasAnt 'Invoice No'.
    if company == "FPLeasing" and id_col and id_col in out.columns:
        out = out.drop(columns=[id_col])
    out["Invoice No"] = invoice_nos
    out["Customer"] = src["_qb_customer"].values
    out["Invoice Date"] = _date_str(invoice_date)
    out["Product/Service Description"] = SCAN_ITEM
    out["Product/Service Quantity"] = 1
    out["Product/Service Rate"] = src["_amount"].values
    out["Product/Service Amount"] = src["_amount"].values
    out["Product/Service Class"] = SCAN_CLASS
    out["Terms"] = SCAN_TERMS
    _assert_unique(out["Invoice No"], "scan invoices")
    return out
