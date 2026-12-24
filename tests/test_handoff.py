import hashlib
import json
from pathlib import Path

import pytest

from datatrace.cli import main


def test_reviewer_handoff_actual_cli(tmp_path, capsys):
    out = tmp_path / "handoff"
    main(["reviewer-handoff", "--output-dir", str(out)])
    brief = (out / "review.md").read_text()
    for expected in ("HOLD", "$5,210,800.00", "$4,561,400.00", "$649,400.00",
                     "$17,566,180.00", "69 affected claim IDs", "Separate retail"):
        assert expected in brief
    preview = (Path(__file__).resolve().parents[1] / "docs" / "reviewer_handoff.md").read_text()
    # The public preview must retain the generated reconciliation table.
    assert [line for line in preview.splitlines() if line.startswith("|")] == [
        line for line in brief.splitlines() if line.startswith("|")
    ]
    for case in ("healthcare", "retail"):
        incident = out / case / "incident.json"
        report = out / case / "report.json"
        audit = json.loads((out / case / "audit.json").read_text())
        assert audit["passed"]
        assert audit["current_sql"]["verified"] is False
        assert audit["sql_verification"]["verified"]
        assert audit["report_sha256"] == hashlib.sha256(report.read_bytes()).hexdigest()
        capsys.readouterr()
        main(["audit-report", str(incident), str(report)])
        assert json.loads(capsys.readouterr().out) == audit

    altered = json.loads(report.read_text())
    altered["reconciliation"]["current_error_cents"] += 1
    tampered = tmp_path / "tampered.json"
    tampered.write_text(json.dumps(altered))
    with pytest.raises(SystemExit) as exc:
        main(["audit-report", str(incident), str(tampered)])
    assert exc.value.code == 1

    with pytest.raises(SystemExit) as exc:
        main(["reviewer-handoff", "--output-dir", str(out)])
    assert exc.value.code == 2
    assert (out / "review.md").read_text() == brief
