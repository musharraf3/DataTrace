"""Build a two-case, no-key reviewer packet for the bundled synthetic demo."""

import hashlib
import json
from pathlib import Path

from .audit import audit_report
from .healthcare import make_claims_case
from .inputs import bundle_dict, load_bundle
from .investigator import offline_walkthrough
from .reporting import markdown_report
from .scenarios import make_realistic_case


def _money(cents):
    whole, fraction = divmod(abs(cents), 100)
    return f"{'-' if cents < 0 else ''}${whole:,}.{fraction:02d}"


def _case_packet(incident):
    # Audit the serialized incident and report, not only the in-memory objects.
    incident_bytes = json.dumps(bundle_dict(incident), indent=2).encode("utf-8")
    loaded = load_bundle(incident_bytes)
    report = offline_walkthrough(loaded)
    report_bytes = json.dumps(report, indent=2).encode("utf-8")
    audit = audit_report(loaded, json.loads(report_bytes))
    if not audit["passed"]:
        raise ValueError(f"Could not reproduce the numerical evidence for {incident.case_id}.")
    audit["report_sha256"] = hashlib.sha256(report_bytes).hexdigest()
    return incident_bytes, report_bytes, report, audit


def _write_case(path, packet):
    incident, report_bytes, report, audit = packet
    path.mkdir()
    (path / "incident.json").write_bytes(incident)
    (path / "report.json").write_bytes(report_bytes)
    (path / "report.md").write_text(markdown_report(report), encoding="utf-8")
    (path / "audit.json").write_text(json.dumps(audit, indent=2) + "\n", encoding="utf-8")


def generate_handoff(destination):
    """Write an independently reproducible demo packet into a new directory."""
    destination = Path(destination)
    if destination.exists():
        raise ValueError("Choose a new output directory; existing reviewer packets are not overwritten.")
    claims = _case_packet(make_claims_case())
    retail = _case_packet(make_realistic_case("crm_migration"))
    # This is a deliberately selected fixture, not a general-purpose release rule.
    hc, audit = claims[2]["reconciliation"], claims[3]
    if (audit["current_sql"]["verified"] or not audit["sql_verification"]["verified"]
            or audit["tested_sql"] != "published_correction"):
        raise ValueError("The healthcare fixture no longer illustrates hold and verified repair.")
    rt = retail[2]["reconciliation"]
    current = audit["current_sql"]["actual_revenue_cents"]
    previous = hc["previous_expected_cents"] + hc["previous_error_cents"]
    brief = f"""# DataTrace | Release or hold the migrated dashboard?

**Decision: HOLD the rebuilt paid-claims dashboard.** A corrected candidate can
be considered for controlled re-review, not automatically released.

## 1. Evidence for the decision (synthetic healthcare)

| Reconciliation | Amount |
| --- | ---: |
| Previous reported paid claims | {_money(previous)} |
| Current reported paid claims | {_money(current)} |
| Reported increase | {_money(current - previous)} |
| Genuine run-out in this simulation | {_money(hc["underlying_change_cents"])} |
| Current net reporting error | {_money(hc["current_error_cents"])} |
| Corrected current paid claims | {_money(hc["current_expected_cents"])} |

The simulated eligibility rebuild introduces duplicate coverage rows and drops
deceased members. There are **{hc["affected_order_count"]} affected claim IDs**.
Current SQL fails the exact per-item/value check. The published correction passes
with {audit["sql_verification"]["missing_row_count"]} missing and
{audit["sql_verification"]["unexpected_row_count"]} unexpected rows.

Evidence: [Healthcare report](healthcare/report.md),
[incident bundle](healthcare/incident.json), [audit JSON](healthcare/audit.json).
These are newly executed offline checks on the bundled CMS synthetic data with
simulated defects, not a new live model run or production evidence.

## 2. Reviewer ownership: reproduce the evidence

From the repository root, replace `artifacts/handoff` if you used another path:

```sh
python -m datatrace audit-report artifacts/handoff/healthcare/incident.json artifacts/handoff/healthcare/report.json
```

Exit 0 means the scoped numerical audit reproduced the supplied report and
verified its published correction. It does **not** mean the original current
query passed (it did not), the data is authentic, or a production release is authorized.

## 3. Separate retail exercise (no model key)

The CRM-migration retail case is distinct from the healthcare case.
Its offline report found {_money(rt["underlying_change_cents"])} genuine simulated
growth and {_money(rt["current_error_cents"])} net reporting error across
{rt["affected_order_count"]} affected order IDs.
To build it separately from scratch:

```sh
python -m datatrace sample --realistic crm_migration --output artifacts/retail-inc.json
python -m datatrace investigate artifacts/retail-inc.json --output-dir artifacts/retail-review
python -m datatrace audit-report artifacts/retail-inc.json artifacts/retail-review/report.json
```

The packet also includes [retail report](retail/report.md) and [retail audit](retail/audit.json).
Both audits check the input fingerprint, contract, four-way SQL replay,
reconciliation, and complete per-item/value multiset.

## 4. Before a real release

Use the exact finalized incident and approved data boundary. Independently
review the metric definition, source lineage and refresh validity; review changes
with the dashboard owner; validate on the actual warehouse/approved snapshots
and obtain the organization's release sign-off. The SQL template for Snowflake
has not been run on a live Snowflake account. This packet does not authenticate
the source data, validate every model claim or authorize a production deployment.
"""
    destination.mkdir(parents=True)
    _write_case(destination / "healthcare", claims)
    _write_case(destination / "retail", retail)
    (destination / "review.md").write_text(brief, encoding="utf-8")
    return destination / "review.md"
