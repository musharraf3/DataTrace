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

It compares them as exact multisets of (key, cents) pairs, the way
DataTrace's own verifier does: a key (claim_id or order_id) differs when any
of its amounts occurs a different number of times on the two sides. So a
double-counted claim, a dropped one, or amounts moved between rows show up
even when totals, counts, smallest and largest amounts agree. Rows with a
NULL key or a NULL or fractional amount are counted as invalid rather than
patched over, and an invalid contract reference fails closed. It ends with
one summary row:

  reported_cents, expected_cents, reporting_error_cents, affected_keys,
  invalid-row counts, check_status (OK / INVALID REFERENCE / INVALID REPORTED), correction_check
  (PASS / FAIL / INVALID REFERENCE / not given), and with a previous
  snapshot, previous_expected_cents and underlying_change_cents.

The worksheet is SQL for an analyst to read before running, not a sandbox:
sources, current SQL and correction are pasted in as given. It creates only
temporary tables with a per-render name and never drops or replaces one.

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
import secrets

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


def _invalid(dialect: str, k: str, v: str) -> str:
    """Rows that break the metric-query contract: a missing key, a missing
    amount, or an amount that is not a whole number of cents. They are
    counted, never patched over, because a NULL or a fraction would otherwise
    compare equal to something it is not."""
    if dialect == "sqlite":
        return f"{k} IS NULL OR {v} IS NULL OR typeof({v}) <> 'integer'"
    return f"{k} IS NULL OR {v} IS NULL OR {v} <> ROUND({v}, 0)"


def render(incident: dict, *, sources: dict[str, str], correction_sql: str | None = None,
           previous_sources: dict[str, str] | None = None, dialect: str = "snowflake",
           prefix: str = "datatrace_", run_id: str | None = None) -> str:
    """The worksheet as one SQL script. ``incident`` needs ``contract``,
    ``current_sql`` and ``domain`` (an incident bundle or a smaller JSON).

    The script is SQL for an analyst to read before running, not a sandbox:
    the sources, current SQL and correction are pasted in as given. It only
    creates temporary tables whose names carry ``run_id`` (random unless
    given), and it never drops or replaces anything."""
    if dialect not in DIALECTS:
        raise InputError(f"Dialect must be one of {', '.join(DIALECTS)}.")
    if not re.fullmatch(r"[A-Za-z_][A-Za-z0-9_]{0,30}", prefix):
        raise InputError("Prefix must be a short SQL identifier.")
    run_id = secrets.token_hex(4) if run_id is None else run_id
    if not re.fullmatch(r"[a-z0-9]{1,16}", run_id):
        raise InputError("Run id must be 1 to 16 lower-case letters or digits.")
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

    # Temporary tables only, under names no existing object should have.
    # SQLite qualifies them with the temp schema so nothing in main is ever
    # touched; Snowflake has no OR REPLACE, so a clash fails instead of
    # replacing a table.
    create = "CREATE TEMPORARY TABLE" if dialect == "snowflake" else "CREATE TEMP TABLE"
    schema = "temp." if dialect == "sqlite" else ""
    k, v = d.key, d.value
    t = {name: f"{schema}{prefix}{run_id}_{name}" for name in
         ("reported", "expected", "correction", "previous_expected", "by_key", "correction_by_key")}
    bad = _invalid(dialect, k, v)

    out = [f"-- DataTrace in-warehouse check: {contract['name']}",
           f"-- Domain: {d.name}. Metric queries return {k}, {v} (whole cents, no NULLs).",
           f"-- Contract: status {d.status(contract['status'])}, {d.date} in "
           f"[{contract['start']}, {contract['end_exclusive']}), "
           f"{d.reversal_noun} {'included' if contract['refund_policy'] == 'include' else 'excluded'}.",
           "-- Read this script before running it: the sources and SQL below are pasted in as given.",
           f"-- It only creates temporary tables named {prefix}{run_id}_*; it drops and replaces nothing.",
           ""]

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
        # Exact (key, cents) multiplicities: every pair is counted on each
        # side, and a key differs when any of its pairs occurs a different
        # number of times. GROUP BY keeps a NULL key as its own group, so a
        # row with no key shows up instead of vanishing in a join.
        out.append(
            f"{create} {t[name]} AS\n"
            f"WITH pairs AS (\n"
            f"  SELECT {k} AS k, {v} AS cents, 1 AS l, 0 AS r FROM {t[left]}\n"
            f"  UNION ALL\n"
            f"  SELECT {k}, {v}, 0, 1 FROM {t[right]}\n"
            f"),\n"
            f"counted AS (SELECT k, cents, SUM(l) AS l, SUM(r) AS r FROM pairs GROUP BY k, cents)\n"
            f"SELECT k AS {k},\n"
            f"  SUM(cents * l) AS reported_cents, SUM(l) AS reported_rows,\n"
            f"  SUM(cents * r) AS expected_cents, SUM(r) AS expected_rows,\n"
            f"  SUM(cents * l) - SUM(cents * r) AS difference_cents,\n"
            f"  MAX(CASE WHEN l <> r THEN 1 ELSE 0 END) AS differs\n"
            f"FROM counted GROUP BY k;\n")

    by_key("by_key", "reported", "expected")
    if correction_sql:
        by_key("correction_by_key", "correction", "expected")

    total = lambda name: f"(SELECT COALESCE(SUM({v}), 0) FROM {t[name]})"  # noqa: E731
    invalid = lambda name: f"(SELECT COUNT(*) FROM {t[name]} WHERE {bad})"  # noqa: E731
    ref_bad = invalid("expected")
    if previous_sources:
        ref_bad = f"({ref_bad} + {invalid('previous_expected')})"
    cols = [f"{total('reported')} AS reported_cents",
            f"{total('expected')} AS expected_cents",
            f"{total('reported')} - {total('expected')} AS reporting_error_cents",
            f"(SELECT COUNT(*) FROM {t['by_key']} WHERE differs = 1) AS affected_keys",
            f"{invalid('reported')} AS reported_invalid_rows",
            f"{invalid('expected')} AS expected_invalid_rows"]
    if previous_sources:
        cols.append(f"{invalid('previous_expected')} AS previous_expected_invalid_rows")
    cols.append(f"CASE WHEN {ref_bad} > 0 THEN 'INVALID REFERENCE' "
                f"WHEN {invalid('reported')} > 0 THEN 'INVALID REPORTED' ELSE 'OK' END AS check_status")
    if correction_sql:
        cols.append(f"{invalid('correction')} AS correction_invalid_rows")
        cols.append(f"CASE WHEN {ref_bad} > 0 THEN 'INVALID REFERENCE'\n"
                    f"       WHEN {invalid('correction')} > 0 THEN 'FAIL'\n"
                    f"       WHEN (SELECT COUNT(*) FROM {t['correction_by_key']} WHERE differs = 1) = 0 "
                    f"THEN 'PASS' ELSE 'FAIL' END AS correction_check")
    else:
        cols.append("'not given' AS correction_check")
    if previous_sources:
        cols.append(f"{total('previous_expected')} AS previous_expected_cents")
        cols.append(f"{total('expected')} - {total('previous_expected')} AS underlying_change_cents")
    out.append("-- One row: how much of the reported number is a reporting error. check_status")
    out.append("-- is INVALID REFERENCE when the contract rows themselves have a NULL key or a")
    out.append("-- NULL or fractional amount; then no correction can PASS.")
    out.append("-- INVALID REPORTED means reported rows break the contract; totals may be incomplete.")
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
