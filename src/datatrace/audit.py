"""Recalculate a portable report's numerical evidence without calling a model."""

import json

from .inputs import fingerprint, validate_incident
from .investigator import Investigation
from .reporting import source_fingerprint
from .runner import QueryRejected


_SCOPE = (
    "Input fingerprint, metric contract, four-way replay, contract reconciliation "
    "and published correction (or current SQL when no correction is proposed). "
    "Not a signature, authentication of the source data, narrative validation, "
    "tool-trace audit, or production deployment approval."
)
_COUNTS = ("expected_revenue_cents", "actual_revenue_cents",
           "missing_row_count", "unexpected_row_count")


def _same(left, right):
    # JSON equality preserves types (e.g. true is not the integer 1).
    return json.dumps(left, sort_keys=True, allow_nan=False) == json.dumps(
        right, sort_keys=True, allow_nan=False
    )


def _verification_counts(result):
    return {key: result.get(key) for key in ("verified", *_COUNTS)}


def audit_report(incident, report):
    """Check a version-1 completed report using the original finalized incident.

    This intentionally does not rerun the model, trust its claimed verdict, or
    execute arbitrary diagnostic queries from its trace. A different build may
    reproduce the numerical results; the source hash comparison is informational.
    """
    if not isinstance(report, dict) or type(report.get("report_version")) is not int or report["report_version"] != 1:
        raise ValueError("Expected a DataTrace report_version 1 JSON object.")
    mode = report.get("mode")
    if not (mode == "offline_scripted" or (mode == "meta_live" and report.get("status") == "complete")):
        raise ValueError("Audit supports completed offline or live agent reports, not baseline or paused reports.")
    incident = validate_incident(incident)
    expected_hash = fingerprint(incident)
    checks = {
        "input_sha256": report.get("input_sha256") == expected_hash,
        "metric_contract": _same(report.get("metric_contract"), incident.contract),
        "domain": report.get("domain") == incident.domain,
    }
    result = {
        "passed": False, "scope": _SCOPE,
        "input_sha256": expected_hash,
        "source_sha256_matches": report.get("source_sha256") == source_fingerprint(),
        "checks": checks,
    }
    if not all(checks.values()):
        result["reason"] = "Input provenance does not match. Supply the exact finalized incident bundle."
        return result
    if incident.contract["refund_policy"] is None:
        result["reason"] = "The metric definition is unresolved; clarify refund treatment before a complete audit."
        return result

    # All SQL still passes through the bounded, read-only SQLite runner.
    session = Investigation(incident)
    try:
        replay = session.replay()
        reconciliation = session.reconcile(replay)
        checks["four_way_replay"] = _same(report.get("replay"), replay)
        checks["contract_reconciliation"] = _same(report.get("reconciliation"), reconciliation)

        current = session.verify(incident.current_sql)
        correction = report.get("correction_sql")
        # A missing correction field must not silently become an explicit null.
        valid_shape = "correction_sql" in report and (
            correction is None or isinstance(correction, str) and bool(correction.strip())
        )
        checks["correction_sql_shape"] = valid_shape
        result["current_sql"] = _verification_counts(current)
        if not valid_shape:
            result["reason"] = "Report has a missing or invalid correction_sql field."
            return result

        tested = current if correction is None else session.verify(correction)
        result["tested_sql"] = "current" if correction is None else "published_correction"
        result["sql_verification"] = _verification_counts(tested)
        checks["tested_sql_verified"] = tested["verified"]
        claimed = report.get("validation")
        # Live genuine-change reports may omit a validation object when no repair
        # was published; still run the independent current-SQL check above.
        if claimed is None and mode == "meta_live" and correction is None:
            checks["reported_validation"] = "validation" in report
        else:
            checks["reported_validation"] = (
                isinstance(claimed, dict)
                and _same(_verification_counts(claimed), _verification_counts(tested))
            )
        result["passed"] = all(checks.values())
        result["reason"] = (
            "Scoped numerical evidence reproduced and tested SQL matched the supplied contract."
            if result["passed"]
            else "One or more numerical evidence or SQL verification checks failed."
        )
        return result
    except QueryRejected:
        result["reason"] = "Metric replay could not complete within the supported SQL boundary."
        return result
    finally:
        session.close()
