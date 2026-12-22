"""Portable evidence handoff: fail closed when numbers or SQL are changed."""

import hashlib
import json
from copy import deepcopy

import pytest

from datatrace.audit import audit_report
from datatrace.cases import make_case
from datatrace.cli import main
from datatrace.investigator import offline_walkthrough
from datatrace.scenarios import make_realistic_case


def test_reproduces_current_and_repair_checks():
    case = make_case("duplicate_join", 1)
    report = offline_walkthrough(case)
    result = audit_report(case, report)
    assert result["passed"]
    assert result["source_sha256_matches"]
    assert result["tested_sql"] == "published_correction"
    assert result["current_sql"]["actual_revenue_cents"] == 170000
    assert not result["current_sql"]["verified"]
    assert result["sql_verification"]["verified"]
    assert result["sql_verification"]["actual_revenue_cents"] == 130000


@pytest.mark.parametrize(("section", "field", "value"), [
    ("replay", "revenue_cents", 1),
    ("replay", "row_count", True),
    ("reconciliation", "current_error_cents", 0),
    ("reconciliation", "affected_order_count", 0),
    ("validation", "actual_revenue_cents", 1),
    ("validation", "verified", False),
    ("metric_contract", "refund_policy", "include"),
])
def test_detects_tampered_numeric_evidence(section, field, value):
    case = make_case("duplicate_join")
    report = offline_walkthrough(case)
    target = report[section][0] if section == "replay" else report[section]
    target[field] = value
    result = audit_report(case, report)
    assert not result["passed"]


def test_same_total_wrong_item_values_fail_audit():
    case = make_case("duplicate_join")
    report = offline_walkthrough(case)
    # Correct total, but concentrated into one order instead of all three.
    report["correction_sql"] = "SELECT 1 AS order_id, 60000 AS revenue_cents"
    result = audit_report(case, report)
    assert not result["passed"]
    assert result["sql_verification"]["expected_revenue_cents"] == 60000
    assert result["sql_verification"]["actual_revenue_cents"] == 60000
    assert result["sql_verification"]["missing_row_count"] > 0


def test_omitting_required_repair_or_using_wrong_incident_fails():
    case = make_case("duplicate_join")
    report = offline_walkthrough(case)
    report["correction_sql"] = None
    assert not audit_report(case, report)["passed"]
    assert not audit_report(make_case("growth"), report)["checks"]["input_sha256"]
    report.pop("correction_sql")
    assert not audit_report(case, report)["checks"]["correction_sql_shape"]


def test_valid_current_sql_and_nonblocking_source_difference():
    case = make_case("growth")
    report = offline_walkthrough(case)
    report["source_sha256"] = "different-build"
    result = audit_report(case, report)
    assert result["passed"]
    assert result["tested_sql"] == "current"
    assert not result["source_sha256_matches"]


def test_live_report_without_published_correction_still_checks_current_sql():
    for family in ("growth", "duplicate_join"):
        case = make_case(family)
        report = offline_walkthrough(case)
        # Mock only the live report envelope, not a real inference.
        report.update(mode="meta_live", status="complete", correction_sql=None, validation=None)
        assert audit_report(case, report)["passed"] == (family == "growth")


def test_missing_contract_and_unsupported_run_modes_cannot_pass():
    case = make_case("ambiguous")
    report = offline_walkthrough(case)
    result = audit_report(case, report)
    assert not result["passed"] and "unresolved" in result["reason"]
    for mode, status in [("meta_baseline", "complete"), ("meta_live", "needs_clarification")]:
        bad = deepcopy(report)
        bad.update(mode=mode, status=status)
        with pytest.raises(ValueError, match="completed"):
            audit_report(case, bad)


def test_realistic_fixture_reconciliation_is_reproducible():
    case = make_realistic_case("crm_migration")
    report = offline_walkthrough(case)
    result = audit_report(case, report)
    assert result["passed"]
    assert result["current_sql"]["unexpected_row_count"] > 0


def test_cli_handoff_success_and_nonzero_tampering(tmp_path, capsys):
    incident_path = tmp_path / "incident.json"
    report_dir = tmp_path / "report"
    main(["sample", "--output", str(incident_path)])
    main(["investigate", str(incident_path), "--output-dir", str(report_dir)])
    capsys.readouterr()
    report_path = report_dir / "report.json"
    main(["audit-report", str(incident_path), str(report_path)])
    audit = json.loads(capsys.readouterr().out)
    assert audit["passed"]
    assert audit["report_sha256"] == hashlib.sha256(report_path.read_bytes()).hexdigest()
    report = json.loads(report_path.read_text())
    report["reconciliation"]["current_error_cents"] += 1
    report_path.write_text(json.dumps(report))
    with pytest.raises(SystemExit) as exc:
        main(["audit-report", str(incident_path), str(report_path)])
    assert exc.value.code == 1
    assert not json.loads(capsys.readouterr().out)["checks"]["contract_reconciliation"]
    report_path.write_text("not JSON")
    with pytest.raises(SystemExit) as exc:
        main(["audit-report", str(incident_path), str(report_path)])
    assert exc.value.code == 2
