"""Warehouse-neutral input contract: turn four table exports into one incident.

DataTrace's own CSV template fixes the column names, the status words and integer
IDs. Real exports have none of those. A mapping file says, once and in writing,
what each column and code means; nothing is guessed. Every row is either loaded
or the import stops and lists the reasons. There is no "loaded with warnings".
"""

import csv
import hashlib
import io
import re
from datetime import datetime
from decimal import Decimal

from .cases import Incident
from .domains import DOMAINS
from .inputs import (MAX_BYTES, MAX_ROWS, WHOLE_NUMBER, InputError, reject_unknown,
                     strict_json, validate_contract, validate_incident)

MAPPING_KEYS = ["mapping_version", "domain", "description", "contract", "previous_sql", "current_sql", "fact", "dim"]
FACT_KEYS = ["columns", "key_type", "date_format", "amount_unit", "status", "kind", "every_row_kind"]
DIM_KEYS = ["columns"]
MISSING = {"", "null", "none", "nan", "na", "n/a", "\\n"}
DOLLARS = re.compile(r"-?(0|[1-9][0-9]*)(\.[0-9]+)?")
MAX_ISSUES = 20


class _Issues:
    def __init__(self):
        self.count, self.shown = 0, []

    def add(self, where, text):
        self.count += 1
        if len(self.shown) < MAX_ISSUES:
            self.shown.append(f"{where}: {text}")

    def stop_if_any(self):
        if self.count:
            more = f"\n  ... and {self.count - len(self.shown)} more" if self.count > len(self.shown) else ""
            raise InputError(f"Nothing was loaded. {self.count} problem(s) in the exports:\n  "
                             + "\n  ".join(self.shown) + more)


def _text_map(value, label, allowed):
    if not isinstance(value, dict) or not value:
        raise InputError(f"{label} must map each code in the export to one of: {', '.join(allowed)}.")
    for code, meaning in value.items():
        if meaning not in allowed:
            raise InputError(f"{label}: {code!r} maps to {str(meaning)[:20]!r}; use one of {', '.join(allowed)}.")
    return value


def read_mapping(raw):
    """Check the mapping itself before any data is read."""
    try:
        spec = strict_json(raw, "Mapping")
    except (UnicodeError, ValueError, RecursionError) as exc:
        if isinstance(exc, InputError):
            raise
        raise InputError("Mapping is not valid JSON.") from None
    if not isinstance(spec, dict) or spec.get("mapping_version") != 1:
        raise InputError("Expected mapping_version 1.")
    reject_unknown(spec, MAPPING_KEYS, "Mapping")
    missing = [key for key in MAPPING_KEYS if key not in spec]
    if missing:
        raise InputError(f"Mapping is missing: {', '.join(missing)}.")
    if not isinstance(spec["domain"], str) or spec["domain"] not in DOMAINS:
        raise InputError(f"Mapping domain must be one of {', '.join(DOMAINS)}.")
    d = DOMAINS[spec["domain"]]
    fact, dim = spec["fact"], spec["dim"]
    if not isinstance(fact, dict) or not isinstance(dim, dict):
        raise InputError("Mapping fact and dim must be objects.")
    reject_unknown(fact, FACT_KEYS, "Mapping fact")
    reject_unknown(dim, DIM_KEYS, "Mapping dim")
    one_kind = fact.get("every_row_kind")
    needed = [c for c in d.fact_columns if not (c == "kind" and one_kind is not None)]
    for part, columns, label in [(fact, needed, "fact"), (dim, d.dim_columns, "dim")]:
        given = part.get("columns")
        if not isinstance(given, dict) or set(given) != set(columns) or not all(
                isinstance(v, str) and v for v in given.values()):
            raise InputError(f"Mapping {label}.columns must name an export column for each of: {', '.join(columns)}.")
        if len(set(given.values())) != len(given):
            raise InputError(f"Mapping {label}.columns uses one export column twice.")
    if fact.get("key_type") not in {"integer", "text"}:
        raise InputError('Mapping fact.key_type must be "integer" or "text".')
    if fact.get("amount_unit") not in {"cents", "dollars"}:
        raise InputError('Mapping fact.amount_unit must be "cents" or "dollars".')
    if not isinstance(fact.get("date_format"), str) or not all(x in fact["date_format"] for x in ("%d", "%m")):
        raise InputError('Mapping fact.date_format must be a date pattern such as "%Y-%m-%d" or "%m/%d/%Y".')
    _text_map(fact.get("status"), "Mapping fact.status", list(d.status_map.values()))
    if one_kind is None:
        _text_map(fact.get("kind"), "Mapping fact.kind", list(d.kind_map.values()))
    elif "kind" in fact or one_kind not in d.kind_map.values():
        raise InputError(f"Mapping fact.every_row_kind must be one of {', '.join(d.kind_map.values())}, "
                         "without fact.kind beside it.")
    if not isinstance(spec["contract"], dict):
        raise InputError("Mapping contract must be an object.")
    contract = dict(spec["contract"])
    if contract.get("status") not in d.status_map.values():
        raise InputError(f"Mapping contract.status must be one of {', '.join(d.status_map.values())}.")
    contract["status"] = d.internal_status(contract["status"])
    return spec, d, validate_contract(contract)


def _rows(raw, label, wanted):
    """Yield (line, {export column: text}); the header must be unambiguous."""
    if not isinstance(raw, bytes) or len(raw) > MAX_BYTES:
        raise InputError(f"{label}: provide a CSV of at most 32 MiB.")
    try:
        text = raw.decode("utf-8-sig")
    except UnicodeError:
        raise InputError(f"{label}: the file is not UTF-8.") from None
    reader = csv.reader(io.StringIO(text, newline=""), strict=True)
    try:
        header = next(reader, None)
        if not header:
            raise InputError(f"{label}: the file is empty. An export with no rows still needs its header.")
        repeated = sorted({name for name in header if header.count(name) > 1})
        if repeated:
            raise InputError(f"{label}: column {repeated[0]!r} appears more than once.")
        absent = [name for name in wanted if name not in header]
        if absent:
            raise InputError(f"{label}: missing column(s) {', '.join(absent)}.")
        rows = []
        for row in reader:
            if not row:  # A completely blank line holds no record.
                continue
            if len(rows) >= MAX_ROWS:
                raise InputError(f"{label}: more than {MAX_ROWS:,} rows.")
            rows.append((reader.line_num, dict(zip(header, row)) if len(row) == len(header) else None, len(row)))
    except csv.Error as exc:
        raise InputError(f"{label}: not a readable CSV ({exc}).") from None
    return header, rows


def _key(value, key_type):
    """Return (key, problem). IDs are opaque: "007" and "7" are different people."""
    if value.strip().lower() in MISSING:
        return None, "is blank"
    if value != value.strip():
        return None, f"has spaces around it ({value[:20]!r})"
    if key_type == "integer":
        if not WHOLE_NUMBER.fullmatch(value) or int(value) <= 0 or int(value) > 10**16:
            return None, f"is not a positive whole number ({value[:20]!r}); use key_type text for codes"
        return int(value), None
    return value, None


def _cents(value, unit):
    if value.strip().lower() in MISSING:
        return None, "is blank; a missing amount is not zero"
    pattern = WHOLE_NUMBER if unit == "cents" else DOLLARS
    if not pattern.fullmatch(value):
        return None, f"is not a plain {unit} number ({value[:20]!r})"
    amount = Decimal(value) * (1 if unit == "cents" else 100)
    if amount != amount.to_integral_value():
        return None, f"has a fraction of a cent ({value[:20]!r})"
    if abs(amount) > 10**16:
        return None, "is outside the supported range"
    return int(amount), None


def build_incident(mapping_raw, files):
    """files: {"previous": {"fact": bytes, "dim": bytes}, "current": {...}}.

    Returns (incident, receipt, keys). keys maps the integers used inside the
    sandbox back to the IDs in the export when key_type is text, else None.
    """
    spec, d, contract = read_mapping(mapping_raw)
    fact, dim = spec["fact"], spec["dim"]
    fc, dc = fact["columns"], dim["columns"]
    key_type, issues = fact["key_type"], _Issues()
    receipt = {"mapping_sha256": hashlib.sha256(mapping_raw).hexdigest(), "domain": d.name,
               "key_type": key_type, "amount_unit": fact["amount_unit"], "files": {}}
    loaded = {}
    for snapshot in ("previous", "current"):
        label = f"{snapshot} {d.fact}"
        header, rows = _rows(files[snapshot]["fact"], label, list(fc.values()))
        facts, seen = [], {}
        for line, row, width in rows:
            where = f"{label} line {line}"
            if row is None:
                issues.add(where, f"expected {len(header)} values, found {width}")
                continue
            problems = []
            key, bad = _key(row[fc[d.key]], key_type)
            if bad:
                problems.append(f"{fc[d.key]} {bad}")
            elif key in seen:
                problems.append(f"{fc[d.key]} {str(key)[:40]!r} is already on line {seen[key]}; "
                                f"source {d.items} must be one row each")
            else:
                seen[key] = line
            member, bad = _key(row[fc[d.member]], key_type)
            if bad:
                problems.append(f"{fc[d.member]} {bad}")
            try:
                day = datetime.strptime(row[fc[d.date]], fact["date_format"]).date().isoformat()
            except ValueError:
                problems.append(f"{fc[d.date]} does not match {fact['date_format']} ({row[fc[d.date]][:20]!r})")
            status = fact["status"].get(row[fc["status"]])
            if status is None:
                problems.append(f"{fc['status']} {row[fc['status']][:20]!r} is not in the mapping")
            kind = fact.get("every_row_kind") or fact["kind"].get(row[fc["kind"]])
            if kind is None:
                problems.append(f"{fc['kind']} {row[fc['kind']][:20]!r} is not in the mapping")
            cents, bad = _cents(row[fc[d.value]], fact["amount_unit"])
            if bad:
                problems.append(f"{fc[d.value]} {bad}")
            for text in problems:
                issues.add(where, text)
            if not problems:
                facts.append((key, member, day, d.internal_status(status), d.internal_kind(kind), cents))
        receipt["files"][label] = {"sha256": hashlib.sha256(files[snapshot]["fact"]).hexdigest(),
                                   "rows": len(rows), "loaded": len(facts),
                                   "columns_not_used": [x for x in header if x not in fc.values()]}
        label = f"{snapshot} {d.dim}"
        header, rows = _rows(files[snapshot]["dim"], label, list(dc.values()))
        dims = []
        for line, row, width in rows:
            where = f"{label} line {line}"
            if row is None:
                issues.add(where, f"expected {len(header)} values, found {width}")
                continue
            # A repeated member is kept: a dimension with two rows per member is
            # one of the defects this tool exists to find.
            member, bad = _key(row[dc[d.member]], key_type)
            if bad:
                issues.add(where, f"{dc[d.member]} {bad}")
            elif len(row[dc[d.attr]]) > 80:
                issues.add(where, f"{dc[d.attr]} is longer than 80 characters")
            else:
                dims.append((member, row[dc[d.attr]]))
        receipt["files"][label] = {"sha256": hashlib.sha256(files[snapshot]["dim"]).hexdigest(),
                                   "rows": len(rows), "loaded": len(dims),
                                   f"blank_{d.attr}": sum(not value.strip() for _, value in dims),
                                   "columns_not_used": [x for x in header if x not in dc.values()]}
        loaded[snapshot] = (facts, dims)
    issues.stop_if_any()

    keys = None
    if key_type == "text":
        # One numbering across both snapshots, so a claim keeps its number.
        items = sorted({row[0] for facts, _ in loaded.values() for row in facts})
        members = sorted({row[1] for facts, _ in loaded.values() for row in facts}
                         | {row[0] for _, dims in loaded.values() for row in dims})
        item_no = {text: n for n, text in enumerate(items, 1)}
        member_no = {text: n for n, text in enumerate(members, 1)}
        keys = {d.key: {str(n): text for text, n in item_no.items()},
                d.member: {str(n): text for text, n in member_no.items()}}
        loaded = {name: ([(item_no[r[0]], member_no[r[1]], *r[2:]) for r in facts],
                         [(member_no[r[0]], r[1]) for r in dims])
                  for name, (facts, dims) in loaded.items()}
    incident = Incident("imported", spec["description"], contract,
                        {name: {"orders": facts, "customers": dims} for name, (facts, dims) in loaded.items()},
                        spec["previous_sql"], spec["current_sql"], "unlabeled", "custom", d.name)
    return validate_incident(incident), receipt, keys
