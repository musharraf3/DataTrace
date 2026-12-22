"""Run DataTrace's check on your own warehouse tables (Snowflake).

DataTrace investigates on synthetic snapshots in an in-memory SQLite sandbox.
The question it answers ("how much of this jump is a reporting error?") is
asked of a real warehouse, where the rows cannot leave. This module writes a
paste-and-run Snowflake worksheet that asks the same question in place:

  1. the reported metric       your current SQL, as written
  2. the contract reference    the metric contract as SQL (status, date
                               window, reversal policy), built the same way
                               as DataTrace's independent verifier
  3. the proposed correction   optional, from a DataTrace report or a file

It compares them per key (claim_id or order_id: sum, row count, smallest
and largest amount), so a double-counted claim or a dropped one shows up
even when totals happen to agree, and ends with one summary row:

  reported_cents, expected_cents, reporting_error_cents, affected_keys,
  correction_check (PASS / FAIL / not given), and with a previous snapshot,
  previous_expected_cents and underlying_change_cents.

A previous snapshot comes from Snowflake Time Travel: --previous-at reads
each source table AT(TIMESTAMP => ...), so "the table before the rebuild" is
one argument, not a copy someone forgot to keep.

The same statements render for SQLite (dialect="sqlite"), which is how the
tests prove the comparison logic against DataTrace's own reconciliation on
every bundled incident. The Snowflake rendering itself has not been run
against a Snowflake account in this repository.
"""

from __future__ import annotations

import re

from .cases import canonical_sql
from .domains import get
from .inputs import InputError, validate_contract

_NAME = re.compile(r"^[A-Za-z_][A-Za-z0-9_$]*(\.[A-Za-z_][A-Za-z0-9_$]*){0,2}$")
_TS = re.compile(r"^\d{4}-\d{2}-\d{2}([ T]\d{2}:\d{2}(:\d{2})?)?$")
DIALECTS = ("snowflake", "sqlite")


def _source_sql(source: str) -> str:
    """A source is a table name (DB.SCHEMA.TABLE) or a SELECT that renames
    your columns to DataTrace's (claim_id, member_id, service_date, status,
    kind, paid_cents)."""
    s = source.strip().rstrip(";").strip()
    if _NAME.match(s):
        return f"SELECT * FROM {s}"
    if re.match(r"(?is)^(select|with)\b", s):
        return s
    raise InputError(f"Source must be a table name or a SELECT, got {source[:60]!r}.")


def time_travel(sources: dict[str, str], at: str) -> dict[str, str]:
    """The same table names read AT(TIMESTAMP => at). Only plain table names
    can be shifted; for a SELECT source, pass the previous SELECT yourself."""
    if not _TS.match(at.strip()):
        raise InputError("Previous time must look like 2026-11-30 or 2026-11-30 06:00.")
    out = {}
    for name, source in sources.items():
        s = source.strip().rstrip(";").strip()
        if not _NAME.match(s):
            raise InputError(f"Time travel needs a table name for {name}; give the previous "
                             "SELECT as a previous source instead.")
        out[name] = f"SELECT * FROM {s} AT(TIMESTAMP => '{at.strip()}'::TIMESTAMP_LTZ)"
    return out


def _with_sources(sql: str, sources: dict[str, str]) -> str:
    """Put the sources in front of a metric query as CTEs named like
    DataTrace's tables, so the query runs unchanged. A query that already
    starts with WITH keeps its own CTEs after ours."""
    body = sql.strip().rstrip(";").strip()
    ctes = ",\n".join(f"{name} AS (\n  {_source_sql(src)}\n)" for name, src in sources.items())
    m = re.match(r"(?is)^with\s+(recursive\s+)?", body)
    if m:
        return f"WITH {m.group(1) or ''}{ctes},\n{body[m.end():]}"
    return f"WITH {ctes}\n{body}"


def render(incident: dict, *, sources: dict[str, str], correction_sql: str | None = None,
           previous_sources: dict[str, str] | None = None, dialect: str = "snowflake",
           prefix: str = "datatrace_") -> str:
    """The worksheet as one SQL script. ``incident`` needs ``contract``,
    ``current_sql`` and ``domain`` (an incident bundle or a smaller JSON)."""
    if dialect not in DIALECTS:
        raise InputError(f"Dialect must be one of {', '.join(DIALECTS)}.")
    if not re.fullmatch(r"[A-Za-z_][A-Za-z0-9_]{0,30}", prefix):
        raise InputError("Prefix must be a short SQL identifier.")
    d = get(incident.get("domain"))
    contract = validate_contract(incident["contract"])
    if contract["refund_policy"] is None:
        raise InputError("The metric contract does not say how reversals count. Settle that "
                         "before checking a warehouse.")
    missing = {d.fact, d.dim} - set(sources)
    if missing:
        raise InputError(f"Give a source for: {', '.join(sorted(missing))}.")
    current_sql = incident["current_sql"]
    reference_sql = canonical_sql(contract, d)

    create = ("CREATE OR REPLACE TEMPORARY TABLE" if dialect == "snowflake"
              else "CREATE TEMP TABLE")
    k, v = d.key, d.value
    t = {name: f"{prefix}{name}" for name in
         ("reported", "expected", "correction", "previous_expected", "by_key", "correction_by_key")}

    out = [f"-- DataTrace in-warehouse check: {contract['name']}",
           f"-- Domain: {d.name}. Metric queries return {k}, {v} (integer cents).",
           f"-- Contract: status {d.status(contract['status'])}, {d.date} in "
           f"[{contract['start']}, {contract['end_exclusive']}), "
           f"{d.reversal_noun} {'included' if contract['refund_policy'] == 'include' else 'excluded'}.",
           "-- Read-only on your tables: it creates temporary tables in your session only.",
           ""]
    if dialect == "sqlite":
        out = [ln for ln in out if not ln.startswith("-- Read-only")]
        for name in t.values():
            out.append(f"DROP TABLE IF EXISTS {name};")

    def table(name, sql, srcs):
        out.append(f"{create} {t[name]} AS\n{_with_sources(sql, srcs)};\n")

    table("reported", current_sql, sources)
    table("expected", reference_sql, sources)
    if correction_sql:
        table("correction", correction_sql, sources)
    if previous_sources:
        missing = {d.fact, d.dim} - set(previous_sources)
        if missing:
            raise InputError(f"Give a previous source for: {', '.join(sorted(missing))}.")
        table("previous_expected", reference_sql, previous_sources)

    def by_key(name, left, right):
        out.append(
            f"{create} {t[name]} AS\n"
            f"WITH l AS (SELECT {k} AS k, SUM({v}) AS cents, COUNT(*) AS n, MIN({v}) AS lo, "
            f"MAX({v}) AS hi FROM {t[left]} GROUP BY {k}),\n"
            f"r AS (SELECT {k} AS k, SUM({v}) AS cents, COUNT(*) AS n, MIN({v}) AS lo, "
            f"MAX({v}) AS hi FROM {t[right]} GROUP BY {k}),\n"
            f"keys AS (SELECT k FROM l UNION SELECT k FROM r)\n"
            f"SELECT keys.k AS {k},\n"
            f"  COALESCE(l.cents, 0) AS reported_cents, COALESCE(l.n, 0) AS reported_rows,\n"
            f"  COALESCE(r.cents, 0) AS expected_cents, COALESCE(r.n, 0) AS expected_rows,\n"
            f"  COALESCE(l.cents, 0) - COALESCE(r.cents, 0) AS difference_cents,\n"
            f"  CASE WHEN COALESCE(l.cents, 0) <> COALESCE(r.cents, 0)\n"
            f"         OR COALESCE(l.n, 0) <> COALESCE(r.n, 0)\n"
            f"         OR COALESCE(l.lo, -1) <> COALESCE(r.lo, -1)\n"
            f"         OR COALESCE(l.hi, -1) <> COALESCE(r.hi, -1) THEN 1 ELSE 0 END AS differs\n"
            f"FROM keys LEFT JOIN l ON l.k = keys.k LEFT JOIN r ON r.k = keys.k;\n")

    by_key("by_key", "reported", "expected")
    if correction_sql:
        by_key("correction_by_key", "correction", "expected")

    total = lambda name: f"(SELECT COALESCE(SUM({v}), 0) FROM {t[name]})"  # noqa: E731
    cols = [f"{total('reported')} AS reported_cents",
            f"{total('expected')} AS expected_cents",
            f"{total('reported')} - {total('expected')} AS reporting_error_cents",
            f"(SELECT COUNT(*) FROM {t['by_key']} WHERE differs = 1) AS affected_keys"]
    if correction_sql:
        cols.append(f"CASE WHEN (SELECT COUNT(*) FROM {t['correction_by_key']} WHERE differs = 1) = 0 "
                    f"THEN 'PASS' ELSE 'FAIL' END AS correction_check")
    else:
        cols.append("'not given' AS correction_check")
    if previous_sources:
        cols.append(f"{total('previous_expected')} AS previous_expected_cents")
        cols.append(f"{total('expected')} - {total('previous_expected')} AS underlying_change_cents")
    out.append("-- One row: how much of the reported number is a reporting error.")
    out.append("SELECT\n  " + ",\n  ".join(cols) + ";\n")
    out.append(f"-- The {d.items} behind the error, largest first.")
    out.append(f"SELECT {k}, reported_cents, expected_cents, reported_rows, expected_rows, "
               f"difference_cents\nFROM {t['by_key']}\nWHERE differs = 1\n"
               f"ORDER BY ABS(difference_cents) DESC, {k}\nLIMIT 100;")
    return "\n".join(out) + "\n"


def parse_sources(pairs: list[str]) -> dict[str, str]:
    out = {}
    for pair in pairs or []:
        name, sep, value = pair.partition("=")
        if not sep or not name.strip() or not value.strip():
            raise InputError(f"Use NAME=TABLE_OR_SELECT, got {pair[:60]!r}.")
        out[name.strip()] = value.strip()
    return out
