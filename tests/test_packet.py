"""Import, replay, sign-off and sealed-answer runs, through the real command line."""

import csv
import hashlib
import json
from pathlib import Path

import pytest

from datatrace.cases import make_case
from datatrace.cli import main
from datatrace.extract import build_incident
from datatrace.inputs import InputError, bundle_dict, load_bundle, load_csv
from datatrace.investigator import offline_walkthrough
from datatrace.packet import decide, explain_rows

ROOT = Path(__file__).resolve().parents[1]
IMPORT, PRACTICE = ROOT / "examples" / "import", ROOT / "examples" / "practice"
FILES = {"previous": {"fact": "previous_claims.csv", "dim": "previous_eligibility.csv"},
         "current": {"fact": "current_claims.csv", "dim": "current_eligibility.csv"}}


def exports():
    return {s: {t: (IMPORT / name).read_bytes() for t, name in tables.items()} for s, tables in FILES.items()}


def mapping(**fact):
    spec = json.loads((IMPORT / "mapping.json").read_text())
    spec["fact"].update(fact)
    return json.dumps(spec).encode()


def fails(capsys, *args):
    with pytest.raises(SystemExit) as exc:
        main(list(args))
    return exc.value.code, capsys.readouterr().err


# ---- input that used to be accepted quietly -------------------------------------------------

def test_unsupported_contract_field_is_an_error_not_ignored():
    bundle = bundle_dict(make_case("duplicate_join"))
    bundle["contract"]["minimum_revenue_cents"] = 5000
    with pytest.raises(InputError, match="minimum_revenue_cents"):
        load_bundle(json.dumps(bundle))


def test_unknown_incident_field_and_repeated_json_field_are_errors():
    bundle = bundle_dict(make_case("duplicate_join"))
    with pytest.raises(InputError, match="excluded_order_ids"):
        load_bundle(json.dumps({**bundle, "excluded_order_ids": [1]}))
    twice = json.dumps(bundle).replace('"start": "2026-10-01"', '"start": "2026-10-01", "start": "2026-10-15"')
    with pytest.raises(InputError, match="repeats the field 'start'"):
        load_bundle(twice)


@pytest.mark.parametrize("amount", ["1_000", " 12 ", "+5", "٣", "007", "", "1e3", "12.0"])
def test_csv_amounts_must_be_plain_whole_numbers(amount):
    text = f"order_id,customer_id,order_date,status,kind,revenue_cents\n1,1,2026-10-02,paid,sale,{amount}\n"
    with pytest.raises(InputError, match="revenue_cents must be a whole number"):
        load_csv(text.encode(), "orders")


def test_csv_ids_with_leading_zeros_are_not_merged():
    with pytest.raises(InputError, match="customer_id must be a whole number"):
        load_csv(b"customer_id,region\n007,West\n7,East\n", "customers")


# ---- a corrected old error is not growth ------------------------------------------------------

def test_fixing_last_months_error_is_not_called_genuine_change():
    incident = load_bundle((PRACTICE / "old_report_was_wrong.json").read_bytes())
    report = offline_walkthrough(incident)
    assert report["reconciliation"]["underlying_change_cents"] == 0
    assert report["reconciliation"]["previous_error_cents"] == -61000
    assert report["classification"] == "calculation_defect" and report["correction_sql"] is None
    assert "not new activity" in report["summary"]


def test_old_error_plus_real_change_is_mixed():
    incident = load_bundle((PRACTICE / "old_report_was_wrong.json").read_bytes())
    incident.snapshots["current"]["orders"].append((29, 1, "2026-10-22", "paid", "sale", 500))
    assert offline_walkthrough(incident)["classification"] == "mixed_change"


# ---- row reasons ------------------------------------------------------------------------------

def test_every_reason_is_named_and_the_differences_add_up():
    bundle = bundle_dict(make_case("growth"))
    orders = [[1, 1, "2026-10-05", "paid", "sale", 100], [2, 2, "2026-10-06", "pending", "sale", 200],
              [3, 1, "2026-11-01", "paid", "sale", 400], [4, 1, "2026-10-07", "paid", "refund", -50],
              [5, 9, "2026-10-08", "paid", "sale", 800], [6, 3, "2026-10-09", "paid", "sale", 1600]]
    bundle["snapshots"]["current"] = {"orders": orders, "customers": [[1, "W"], [2, "E"], [3, "N"], [3, "S"]]}
    bundle["current_sql"] = (
        "SELECT order_id, CASE WHEN order_id = 1 THEN 90 ELSE revenue_cents END AS revenue_cents "
        "FROM orders JOIN customers USING (customer_id) UNION ALL SELECT 77, 5")
    incident = load_bundle(json.dumps(bundle))
    rows = {row["key"]: row for row in explain_rows(incident)}
    assert {k: v["reason"] for k, v in rows.items()} == {
        1: "different amount", 2: "wrong status", 3: "outside the period", 4: "excluded refunds",
        5: "left out", 6: "counted more than once", 77: "not in the source"}
    result = decide(incident)
    assert sum(r["difference_cents"] for r in rows.values()) == result["report"]["reconciliation"]["current_error_cents"]


def test_flagship_error_splits_into_double_counts_and_dropped_claims(tmp_path, capsys):
    out = tmp_path / "packet"
    main(["replay", "--output-dir", str(out)])
    assert capsys.readouterr().out.startswith("HOLD: The current report is wrong by $649,400.00 across 69 item(s).")
    review = (out / "review.md").read_text()
    for text in ["| counted more than once | 64 | $718,400.00 |", "| left out | 5 | -$69,000.00 |", "$17,566,180.00"]:
        assert text in review
    with (out / "affected_rows.csv").open() as handle:
        rows = list(csv.DictReader(handle))
    assert len(rows) == 69 and sum(int(r["difference_cents"]) for r in rows) == 64940000
    main(["audit-report", str(out / "incident.json"), str(out / "report.json")])


def test_errors_that_cancel_still_hold():
    result = decide(load_bundle((PRACTICE / "errors_that_cancel.json").read_bytes()))
    assert result["decision"] == "HOLD" and "cancel out" in result["why"] and len(result["rows"]) == 2


def test_query_that_cannot_run_is_unknown_not_a_pass(tmp_path, capsys):
    bundle = bundle_dict(make_case("growth"))
    bundle["current_sql"] = "SELECT order_id, revenue_cents FROM orders_v2"
    path = tmp_path / "incident.json"
    path.write_text(json.dumps(bundle))
    main(["replay", str(path), "--output-dir", str(tmp_path / "out")])
    assert capsys.readouterr().out.startswith("UNKNOWN: A metric query could not be replayed")
    code, err = fails(capsys, "sign-off", str(tmp_path / "out"), "--reviewer", "R", "--decision", "accept-report", "--minutes", "1")
    assert code == 2 and "UNKNOWN can be signed as: hold, needs-work" in err


def test_decisions_on_every_built_in_incident():
    from datatrace.cases import all_cases, heldout_cases
    from datatrace.healthcare import SCENARIOS as CLAIMS
    from datatrace.healthcare import make_claims_case
    from datatrace.scenarios import SCENARIOS, make_realistic_case
    cases = all_cases() + heldout_cases() + [make_realistic_case(x) for x in SCENARIOS] + [make_claims_case(x) for x in CLAIMS]
    want = {"genuine_change": "MATCHES", "insufficient_evidence": "UNKNOWN"}
    for case in cases:
        assert decide(case)["decision"] == want.get(case.expected_classification, "HOLD"), case.case_id
    assert len(cases) == 50


# ---- sign-off ---------------------------------------------------------------------------------

def test_sign_off_records_measured_minutes_once(tmp_path, capsys):
    out = tmp_path / "packet"
    main(["replay", str(PRACTICE / "denied_claims_counted.json"), "--output-dir", str(out)])
    assert "Not signed" in (out / "review.md").read_text() and not (out / "sign_off.json").exists()
    main(["sign-off", str(out), "--reviewer", "R. Viewer", "--decision", "accept-correction", "--minutes", "6.5"])
    record = json.loads((out / "sign_off.json").read_text())
    assert record["minutes"] == 6.5 and record["manual_minutes"] is None
    assert record["manifest_sha256"] == hashlib.sha256((out / "manifest.json").read_bytes()).hexdigest()
    capsys.readouterr()
    code, err = fails(capsys, "sign-off", str(out), "--reviewer", "R", "--decision", "hold", "--minutes", "1")
    assert code == 2 and "already signed" in err


@pytest.mark.parametrize("change", ["review.md", "incident.json", "affected_rows.csv", "decision"])
def test_sign_off_refuses_a_changed_packet(tmp_path, capsys, change):
    out = tmp_path / "packet"
    main(["replay", str(PRACTICE / "denied_claims_counted.json"), "--output-dir", str(out)])
    if change == "decision":
        manifest = json.loads((out / "manifest.json").read_text())
        manifest["decision"] = "MATCHES"
        (out / "manifest.json").write_text(json.dumps(manifest))
    else:
        (out / change).write_text((out / change).read_text() + " ")
    capsys.readouterr()
    code, err = fails(capsys, "sign-off", str(out), "--reviewer", "R", "--decision", "hold", "--minutes", "1")
    assert code == 2 and "Build a new packet" in err and not (out / "sign_off.json").exists()


@pytest.mark.parametrize("minutes", ["0", "-3", "nan", "inf"])
def test_sign_off_minutes_must_be_measured(tmp_path, capsys, minutes):
    out = tmp_path / "packet"
    main(["replay", str(PRACTICE / "clean_refund_drop.json"), "--output-dir", str(out)])
    code, err = fails(capsys, "sign-off", str(out), "--reviewer", "R", "--decision", "hold", f"--minutes={minutes}")
    assert code == 2 and "positive number" in err


# ---- import -----------------------------------------------------------------------------------

def test_import_then_replay_shows_the_original_ids(tmp_path, capsys):
    args = [x for s, tables in FILES.items() for t, name in tables.items() for x in (f"--{s}-{t}", str(IMPORT / name))]
    main(["import", str(IMPORT / "mapping.json"), *args, "--output-dir", str(tmp_path / "in")])
    receipt = json.loads((tmp_path / "in" / "receipt.json").read_text())
    assert receipt["files"]["current claims"]["rows"] == receipt["files"]["current claims"]["loaded"] == 4
    assert receipt["files"]["current claims"]["columns_not_used"] == ["LOAD_TS"]
    main(["replay", str(tmp_path / "in"), "--output-dir", str(tmp_path / "out")])
    assert "| C-003 | $620.50 | $310.25 | counted more than once" in (tmp_path / "out" / "review.md").read_text()
    assert (tmp_path / "out" / "affected_rows.csv").read_text().splitlines()[1].startswith("C-003,2,1,62050,31025,31025")
    main(["sign-off", str(tmp_path / "out"), "--reviewer", "R", "--decision", "hold", "--minutes", "2"])


def test_import_keeps_007_and_7_apart():
    incident, _, keys = build_incident(mapping(), exports())
    assert sorted(keys["member_id"].values()) == ["007", "7", "A19"]
    assert len({row[1] for row in incident.snapshots["current"]["orders"]}) == 3


@pytest.mark.parametrize("old, new, message", [
    (b"C-002,7,", b",7,", "CLM_NBR is blank"),
    (b"C-002,7,", b"NULL,7,", "CLM_NBR is blank"),
    (b"C-002,7,", b"C-001,7,", "already on line 2"),
    (b"C-002,7,", b"C-002 ,7,", "spaces around it"),
    (b"C-002,7,", b"C-002,,", "MBR_KEY is blank"),
    (b"80.00", b"", "missing amount is not zero"),
    (b"80.00", b"80.005", "fraction of a cent"),
    (b"80.00", b"1_080.00", "not a plain dollars number"),
    (b"80.00", b"$80.00", "not a plain dollars number"),
    (b"10/09/2026", b"2026-10-09", "does not match"),
    (b"10/09/2026", b"02/30/2026", "does not match"),
    (b"2026,P,O,80", b"2026,p,O,80", "CLM_STAT 'p' is not in the mapping"),
    (b"2026,P,O,80", b"2026,P,X,80", "ADJ_CD 'X' is not in the mapping"),
    (b"80.00,2026-12-01", b"80.00", "expected 7 values, found 6"),
    (b"LOAD_TS", b"PAID_AMT", "appears more than once"),
    (b"SVC_DT", b"SVC_DATE", "missing column(s) SVC_DT"),
])
def test_import_stops_on_bad_rows_and_says_where(old, new, message):
    files = exports()
    assert old in files["current"]["fact"]
    files["current"]["fact"] = files["current"]["fact"].replace(old, new, 1)
    with pytest.raises(InputError) as exc:
        build_incident(mapping(), files)
    assert message in str(exc.value) and "current claims" in str(exc.value)


def test_import_counts_every_problem_and_shows_twenty():
    files = exports()
    files["current"]["fact"] = files["current"]["fact"].splitlines(keepends=True)[0] + b"".join(
        b"C-%d,7,10/09/2026,P,O,,x\n" % n for n in range(50))
    with pytest.raises(InputError, match=r"50 problem\(s\)") as exc:
        build_incident(mapping(), files)
    assert "and 30 more" in str(exc.value)


@pytest.mark.parametrize("change, message", [
    ({"amount_unit": "euros"}, "amount_unit"), ({"key_type": "auto"}, "key_type"),
    ({"status": {"P": "settled"}}, "'settled'"), ({"date_format": "%Y"}, "date_format"),
    ({"every_row_kind": "claim", "columns": {"claim_id": "CLM_NBR", "member_id": "MBR_KEY", "service_date": "SVC_DT",
                                            "status": "CLM_STAT", "paid_cents": "PAID_AMT"}}, "without fact.kind"),
    ({"filter": "x"}, "filter"),
])
def test_mapping_itself_is_checked(change, message):
    with pytest.raises(InputError, match=message):
        build_incident(mapping(**change), exports())


def test_integer_keys_refuse_codes():
    with pytest.raises(InputError, match="use key_type text"):
        build_incident(mapping(key_type="integer"), exports())


# ---- sealed answers ---------------------------------------------------------------------------

def test_practice_cases_reproduce_the_committed_results(tmp_path, capsys):
    main(["blind-eval", str(PRACTICE), "--answers", str(PRACTICE / "answers.json"), "--output", str(tmp_path / "r.md")])
    assert (tmp_path / "r.md").read_text() == (ROOT / "results" / "practice_cases.md").read_text()
    result = json.loads((tmp_path / "r.json").read_text())
    assert result["independent"] is False and (result["datatrace_right"], result["old_query_right"], result["total"]) == (7, 4, 7)


def test_changed_answers_and_missing_answers_are_refused(tmp_path, capsys):
    answers = PRACTICE / "answers.json"
    main(["blind-seal", str(answers)])
    good = capsys.readouterr().out.strip()
    data = json.loads(answers.read_text())
    data["cases"]["clean_refund_drop"]["correct_total_cents"] = 1
    edited = tmp_path / "answers.json"
    edited.write_text(json.dumps(data))
    code, err = fails(capsys, "blind-eval", str(PRACTICE), "--answers", str(edited), "--seal", good)
    assert code == 2 and "do not match the seal" in err
    code, _ = fails(capsys, "blind-eval", str(PRACTICE), "--answers", str(edited))
    assert code == 1  # A wrong result is a failing exit, never a quiet table.
    del data["cases"]["clean_refund_drop"]
    edited.write_text(json.dumps(data))
    code, err = fails(capsys, "blind-eval", str(PRACTICE), "--answers", str(edited))
    assert code == 2 and "Unpaired: clean_refund_drop" in err


def test_practice_files_match_their_script(tmp_path, monkeypatch):
    import runpy
    script = runpy.run_path(str(ROOT / "scripts" / "make_practice_cases.py"))
    script["main"].__globals__["OUT"] = tmp_path
    script["main"]()
    for path in PRACTICE.glob("*.json"):
        assert path.read_bytes() == (tmp_path / path.name).read_bytes()

@pytest.mark.parametrize("change", ["missing_entry", "missing_artifact", "unlisted_artifact", "inconsistent_rows", "report"])
def test_sign_off_requires_complete_reproduced_evidence(tmp_path, capsys, change):
    out = tmp_path / "packet"
    main(["replay", str(PRACTICE / "denied_claims_counted.json"), "--output-dir", str(out)])
    manifest = json.loads((out / "manifest.json").read_text())
    rows = out / "affected_rows.csv"
    if change in {"missing_entry", "missing_artifact"}:
        del manifest["files"][rows.name]
        if change == "missing_artifact":
            rows.unlink()
    elif change == "unlisted_artifact":
        (out / "unexpected.csv").write_text("unexpected\n")
    elif change == "inconsistent_rows":
        rows.write_text(rows.read_text().splitlines()[0] + "\n")
        manifest["files"][rows.name] = hashlib.sha256(rows.read_bytes()).hexdigest()
    else:
        report = out / "report.json"
        data = json.loads(report.read_text())
        data["summary"] = "Unverified summary"
        report.write_text(json.dumps(data, indent=2))
        manifest["files"][report.name] = hashlib.sha256(report.read_bytes()).hexdigest()
    (out / "manifest.json").write_text(json.dumps(manifest))
    capsys.readouterr()
    code, err = fails(capsys, "sign-off", str(out), "--reviewer", "R", "--decision", "hold", "--minutes", "1")
    assert code == 2 and "Build a new packet" in err and not (out / "sign_off.json").exists()


def test_sign_off_can_require_an_independently_pinned_manifest(tmp_path, capsys):
    out = tmp_path / "packet"
    main(["replay", str(PRACTICE / "denied_claims_counted.json"), "--output-dir", str(out)])
    seal = hashlib.sha256((out / "manifest.json").read_bytes()).hexdigest()
    capsys.readouterr()
    code, err = fails(capsys, "sign-off", str(out), "--reviewer", "R", "--decision", "hold",
                      "--minutes", "1", "--manifest-sha256", "0" * 64)
    assert code == 2 and "independently recorded digest" in err
    main(["sign-off", str(out), "--reviewer", "R", "--decision", "hold", "--minutes", "1",
          "--manifest-sha256", seal])
    assert json.loads((out / "sign_off.json").read_text())["independently_pinned_manifest"]
