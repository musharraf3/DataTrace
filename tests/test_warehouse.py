"""The in-warehouse check, rendered for SQLite and run on every bundled
incident, must reproduce DataTrace's own reconciliation exactly."""

import sqlite3

import pytest

from datatrace.cases import all_cases
from datatrace.healthcare import healthcare_cases
from datatrace.inputs import InputError, bundle_dict
from datatrace.investigator import offline_walkthrough
from datatrace.scenarios import realistic_cases
from datatrace.warehouse import parse_sources, render, time_travel

FIXED_SOURCE = "SELECT * FROM {table}_{snap}"


def _load(incident):
    from datatrace.domains import get
    d = get(incident.domain)
    con = sqlite3.connect(":memory:")
    for snap, data in incident.snapshots.items():
        con.execute(f"CREATE TABLE {d.fact}_{snap} ({', '.join(d.fact_columns)})")
        con.execute(f"CREATE TABLE {d.dim}_{snap} ({', '.join(d.dim_columns)})")
        con.executemany(f"INSERT INTO {d.fact}_{snap} VALUES (?,?,?,?,?,?)",
                        [d.translate_fact(r) for r in data["orders"]])
        con.executemany(f"INSERT INTO {d.dim}_{snap} VALUES (?,?)", data["customers"])
    srcs = {snap: {t: FIXED_SOURCE.format(table=t, snap=snap) for t in (d.fact, d.dim)}
            for snap in ("previous", "current")}
    return con, srcs


def _run(con, script):
    results = []
    for stmt in script.split(";\n"):
        body = "\n".join(ln for ln in stmt.splitlines() if not ln.startswith("--")).strip()
        if body:
            cur = con.execute(body)
            if cur.description:
                results.append([dict(zip([c[0] for c in cur.description], row))
                                for row in cur.fetchall()])
    return results


def _incidents():
    cases = list(all_cases()) + list(realistic_cases(seeds=(2026,))) + list(healthcare_cases())
    return [c for c in cases if c.contract["refund_policy"] is not None]


INCIDENTS = _incidents()


def test_there_is_an_incident_of_each_kind():
    domains = {c.domain for c in INCIDENTS}
    assert domains == {"revenue", "healthcare"}
    assert len(INCIDENTS) >= 20


@pytest.mark.parametrize("incident", INCIDENTS, ids=lambda c: c.case_id)
def test_sqlite_rendering_reproduces_the_reconciliation(incident):
    report = offline_walkthrough(incident)
    rec = report["reconciliation"]
    con, srcs = _load(incident)
    script = render(bundle_dict(incident), sources=srcs["current"],
                    previous_sources=srcs["previous"],
                    correction_sql=report["correction_sql"], dialect="sqlite")
    summary, affected = _run(con, script)
    row = summary[0]
    assert row["expected_cents"] == rec["current_expected_cents"]
    assert row["reporting_error_cents"] == rec["current_error_cents"]
    assert row["affected_keys"] == rec["affected_order_count"]
    assert row["previous_expected_cents"] == rec["previous_expected_cents"]
    assert row["underlying_change_cents"] == rec["underlying_change_cents"]
    if report["correction_sql"]:
        assert row["correction_check"] == ("PASS" if report["validation"]["verified"] else "FAIL")
    else:
        assert row["correction_check"] == "not given"
    top = rec["affected_orders"][:100]
    key = "claim_id" if incident.domain == "healthcare" else "order_id"
    assert [r[key] for r in affected] == [o["order_id"] for o in top]
    assert [r["difference_cents"] for r in affected] == [o["difference_cents"] for o in top]


def test_flagship_numbers():
    incident = next(c for c in INCIDENTS if c.case_id == "synpuf-eligibility_spans-2009-11")
    con, srcs = _load(incident)
    script = render(bundle_dict(incident), sources=srcs["current"],
                    previous_sources=srcs["previous"], dialect="sqlite")
    row = _run(con, script)[0][0]
    assert row["reporting_error_cents"] == 64940000    # $649,400
    assert row["affected_keys"] == 69
    assert row["underlying_change_cents"] == 456140000  # $4,561,400


def test_a_wrong_correction_fails():
    incident = next(c for c in INCIDENTS if c.case_id == "synpuf-eligibility_spans-2009-11")
    con, srcs = _load(incident)
    script = render(bundle_dict(incident), sources=srcs["current"], dialect="sqlite",
                    correction_sql=incident.current_sql)
    assert _run(con, script)[0][0]["correction_check"] == "FAIL"


def test_same_total_different_rows_still_counts_as_affected():
    # One claim reported as two rows of 50 against an expected single row of
    # 100: totals agree, the row count does not.
    incident = bundle_dict(INCIDENTS[0])
    con = sqlite3.connect(":memory:")
    con.executescript("""
        CREATE TABLE f (order_id, customer_id, order_date, status, kind, revenue_cents);
        INSERT INTO f VALUES (1, 1, '2026-10-05', 'paid', 'sale', 100);
        CREATE TABLE c (customer_id, region);
    """)
    incident = {**incident, "domain": "revenue",
                "current_sql": "SELECT order_id, 50 AS revenue_cents FROM orders "
                               "UNION ALL SELECT order_id, 50 FROM orders"}
    incident["contract"] = {**incident["contract"], "start": "2026-10-01",
                            "end_exclusive": "2026-11-01", "status": "paid",
                            "refund_policy": "include"}
    script = render(incident, sources={"orders": "SELECT * FROM f", "customers": "SELECT * FROM c"},
                    dialect="sqlite")
    row = _run(con, script)[0][0]
    assert row["reporting_error_cents"] == 0
    assert row["affected_keys"] == 1


def test_snowflake_rendering_uses_time_travel_and_temp_tables():
    incident = bundle_dict(INCIDENTS[-1])
    srcs = {"claims": "ANALYTICS.CLAIMS.INPATIENT", "eligibility": "ANALYTICS.ELIG.SPANS"}
    sql = render(incident, sources=srcs, previous_sources=time_travel(srcs, "2009-12-18 06:00"))
    assert "CREATE TEMPORARY TABLE datatrace_" in sql and "_reported AS" in sql
    assert "AT(TIMESTAMP => '2009-12-18 06:00'::TIMESTAMP_LTZ)" in sql
    assert "SELECT * FROM ANALYTICS.CLAIMS.INPATIENT\n" in sql
    assert "DROP TABLE" not in sql


def test_select_source_and_existing_with_clause():
    incident = {**bundle_dict(INCIDENTS[-1]),
                "current_sql": "WITH paid AS (SELECT * FROM claims WHERE status = 'paid') "
                               "SELECT claim_id, paid_cents FROM paid"}
    sql = render(incident, sources={
        "claims": "SELECT clm_id AS claim_id, mbr AS member_id, svc_dt AS service_date, status, "
                  "kind, paid_cents FROM RAW.CLAIMS",
        "eligibility": "RAW.ELIG"})
    assert "WITH claims AS (\n  SELECT clm_id AS claim_id" in sql
    assert "),\npaid AS (SELECT * FROM claims" in sql


def test_bad_inputs_are_refused():
    incident = bundle_dict(INCIDENTS[-1])
    with pytest.raises(InputError):
        render(incident, sources={"claims": "X"})            # eligibility missing
    with pytest.raises(InputError):
        render(incident, sources={"claims": "DROP TABLE X", "eligibility": "Y"})
    with pytest.raises(InputError):
        time_travel({"claims": "SELECT * FROM X"}, "2009-12-18")
    with pytest.raises(InputError):
        time_travel({"claims": "X"}, "yesterday")
    with pytest.raises(InputError):
        render({**incident, "contract": {**incident["contract"], "refund_policy": None}},
               sources={"claims": "X", "eligibility": "Y"})
    with pytest.raises(InputError):
        parse_sources(["claims"])


def test_command_line_writes_the_worksheet(tmp_path):
    import json

    from datatrace.cli import main
    incident = INCIDENTS[-1]
    (tmp_path / "incident.json").write_text(json.dumps(bundle_dict(incident)))
    (tmp_path / "fix.sql").write_text(incident.previous_sql)
    out = tmp_path / "check.sql"
    main(["warehouse-check", str(tmp_path / "incident.json"),
          "--source", "claims=ANALYTICS.CLAIMS.INPATIENT",
          "--source", "eligibility=ANALYTICS.ELIG.SPANS",
          "--previous-at", "2009-12-18", "--correction-sql", str(tmp_path / "fix.sql"),
          "--output", str(out)])
    sql = out.read_text()
    assert "_correction_by_key" in sql
    assert "AT(TIMESTAMP => '2009-12-18'::TIMESTAMP_LTZ)" in sql


# --- Review follow-up: exact multiplicities, NULLs, contract, namespace ----

def _tiny(current_sql, rows, *, correction_sql=None, run_id="t1", extra_sql=""):
    """A one-table revenue incident over hand-written rows, rendered and run."""
    incident = bundle_dict(INCIDENTS[0])
    incident = {**incident, "domain": "revenue", "current_sql": current_sql}
    incident["contract"] = {**incident["contract"], "start": "2026-10-01",
                            "end_exclusive": "2026-11-01", "status": "paid",
                            "refund_policy": "include"}
    con = sqlite3.connect(":memory:")
    con.executescript("CREATE TABLE f (order_id, customer_id, order_date, status, kind, revenue_cents);"
                      "CREATE TABLE c (customer_id, region);" + extra_sql)
    con.executemany("INSERT INTO f VALUES (?,?,?,?,?,?)", rows)
    script = render(incident, sources={"orders": "SELECT * FROM f", "customers": "SELECT * FROM c"},
                    correction_sql=correction_sql, dialect="sqlite", run_id=run_id)
    return con, script, _run(con, script)


def _paid(order_id, cents):
    return (order_id, 1, "2026-10-05", "paid", "sale", cents)


def test_same_count_sum_min_max_but_different_amounts_is_affected():
    # Expected 10, 40, 60, 90 for order 1; reported 10, 30, 70, 90. Count,
    # sum, smallest and largest all agree; the multiset does not.
    rows = [_paid(1, c) for c in (10, 40, 60, 90)]
    sql = ("SELECT order_id, CASE revenue_cents WHEN 40 THEN 30 WHEN 60 THEN 70 "
           "ELSE revenue_cents END AS revenue_cents FROM orders")
    _, _, (summary, affected) = _tiny(sql, rows, correction_sql=sql)
    assert summary[0]["reporting_error_cents"] == 0
    assert summary[0]["affected_keys"] == 1
    assert summary[0]["correction_check"] == "FAIL"
    assert affected[0]["order_id"] == 1


def test_duplicated_rows_must_match_in_number():
    rows = [_paid(1, 50), _paid(1, 50), _paid(2, 70)]
    sql = "SELECT DISTINCT order_id, revenue_cents FROM orders"   # loses one 50
    _, _, (summary, affected) = _tiny(sql, rows)
    assert summary[0]["reporting_error_cents"] == -50
    assert summary[0]["affected_keys"] == 1
    assert affected[0]["reported_rows"] == 1 and affected[0]["expected_rows"] == 2


def test_a_null_key_is_not_lost_in_the_comparison():
    rows = [_paid(1, 100)]
    sql = ("SELECT order_id, revenue_cents FROM orders "
           "UNION ALL SELECT NULL, 500")
    _, _, (summary, affected) = _tiny(sql, rows)
    assert summary[0]["reporting_error_cents"] == 500
    assert summary[0]["affected_keys"] == 1
    assert summary[0]["reported_invalid_rows"] == 1
    assert summary[0]["check_status"] == "INVALID REPORTED"
    assert affected[0]["order_id"] is None and affected[0]["difference_cents"] == 500


def test_a_non_integer_correction_cannot_pass():
    rows = [_paid(1, 100), _paid(2, 250)]
    good = "SELECT order_id, revenue_cents FROM orders"
    _, _, (summary, _) = _tiny(good, rows, correction_sql=good)
    assert summary[0]["correction_check"] == "PASS"
    real = "SELECT order_id, revenue_cents * 1.0 AS revenue_cents FROM orders"
    _, _, (summary, _) = _tiny(good, rows, correction_sql=real)
    assert summary[0]["correction_invalid_rows"] == 2
    assert summary[0]["correction_check"] == "FAIL"


def test_an_invalid_reference_fails_closed():
    # A qualifying source row with no amount (or no id) makes the contract
    # reference itself invalid: nothing can PASS against it.
    for bad in (_paid(2, None), _paid(None, 250)):
        rows = [_paid(1, 100), bad]
        good = "SELECT order_id, revenue_cents FROM orders"
        _, _, (summary, _) = _tiny(good, rows, correction_sql=good)
        assert summary[0]["expected_invalid_rows"] == 1
        assert summary[0]["check_status"] == "INVALID REFERENCE"
        assert summary[0]["correction_check"] == "INVALID REFERENCE"


def test_worksheet_never_drops_or_replaces_anything():
    rows = [_paid(1, 100)]
    keep = "CREATE TABLE datatrace_reported (x); INSERT INTO datatrace_reported VALUES (42);"
    con, script, _ = _tiny("SELECT order_id, revenue_cents FROM orders", rows, extra_sql=keep)
    code = "\n".join(ln for ln in script.splitlines() if not ln.startswith("--")).upper()
    assert "DROP" not in code and "OR REPLACE" not in code
    assert con.execute("SELECT x FROM main.datatrace_reported").fetchall() == [(42,)]
    assert "CREATE TEMP TABLE temp.datatrace_t1_reported" in script


def test_each_render_gets_its_own_temp_names():
    incident = bundle_dict(INCIDENTS[-1])
    srcs = {"claims": "ANALYTICS.CLAIMS.INPATIENT", "eligibility": "ANALYTICS.ELIG.SPANS"}
    a, b = render(incident, sources=srcs), render(incident, sources=srcs)
    name = lambda s: s.split("CREATE TEMPORARY TABLE ")[1].split()[0]  # noqa: E731
    assert name(a) != name(b) and name(a).startswith("datatrace_")
    with pytest.raises(InputError):
        render(incident, sources=srcs, run_id="x; DROP TABLE y")


def test_null_reported_amount_is_explicitly_invalid_even_if_correction_passes():
    rows = [_paid(1, 100), _paid(2, 250)]
    broken = "SELECT order_id, CASE WHEN order_id=1 THEN NULL ELSE revenue_cents END AS revenue_cents FROM orders"
    good = "SELECT order_id, revenue_cents FROM orders"
    _, _, (summary, _) = _tiny(broken, rows, correction_sql=good)
    assert summary[0]["reported_invalid_rows"] == 1
    assert summary[0]["check_status"] == "INVALID REPORTED"
    assert summary[0]["correction_check"] == "PASS"
