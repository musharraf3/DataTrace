import json
from pathlib import Path

from datatrace.scoring import amounts, dollar_split_correct, labelled_amounts, root_cause_named

ROOT = Path(__file__).resolve().parents[1]
REC = {"underlying_change_cents": 456140000, "current_error_cents": 64940000}


def _recorded():
    for path in sorted((ROOT / "examples" / "recorded").glob("*.json")):
        report = json.loads(path.read_text(encoding="utf-8"))["report"]
        text = " ".join(str(x) for x in [report.get("root_cause"), report.get("model_summary") or report.get("summary"),
                                         (report.get("clarification") or {}).get("question")])
        yield path.stem.replace("-", "_").replace("classic_", ""), text, report


def test_recorded_runs_still_score_right():
    for family, text, report in _recorded():
        assert root_cause_named(family, text, report.get("classification")), family
        if report.get("reconciliation"):
            assert dollar_split_correct(text, report["reconciliation"]), family


def test_split_needs_each_amount_on_its_own_side():
    right = "$4,561,400 is genuine run-out. The remaining $649,400 is a reporting error from the eligibility join."
    swapped = "$649,400 is genuine run-out. The remaining $4,561,400 is a reporting error from the eligibility join."
    assert dollar_split_correct(right, REC)
    assert not dollar_split_correct(swapped, REC)


def test_unlabelled_amounts_still_count():
    assert dollar_split_correct("Paid claims moved: $4,561,400 and $649,400.", REC)


def test_compact_amounts_are_read():
    assert dollar_split_correct("$4.56 million is genuine run-out; $649k is a duplicate-join error.", REC)
    assert amounts("$5.2M and $1.1 billion and $12K") == [5_200_000, 1_100_000_000, 12_000]


def test_words_after_a_number_are_not_thousands():
    assert amounts("4 kinds of claims and 3 key rows") == [4, 3]


def test_percentages_are_not_amounts():
    assert amounts("paid claims jumped 40% and 12 percent") == []
    assert not dollar_split_correct("Real growth was 4561400% and the error 649400 percent.", REC)


def test_nearest_label_decides():
    assert labelled_amounts("The defect is $80.00, not the $100.00 of genuine growth.") == [(80.0, "error"), (100.0, "real")]


def test_denied_cause_is_not_named():
    assert root_cause_named("eligibility_spans", "Duplicate members from the eligibility join inflated paid claims.")
    assert not root_cause_named("eligibility_spans", "There were no duplicate members from the eligibility join.")
    assert not root_cause_named("pending_counted", "The query did not count pending claims.")
    assert not root_cause_named("reversal_policy", "It isn't about reversals; this is run-out.")
    assert root_cause_named("pending_counted", "No change in volume, but pending claims were counted as paid.")


def test_a_bare_date_is_not_a_cutoff_cause():
    assert not root_cause_named("cutoff_change", "Orders dated 2026-12-01 grew because of new sales.")
    assert root_cause_named("cutoff_change", "The end bound changed to <= '2026-12-01'.")


def test_known_gap_negation_after_the_keyword():
    # The rubric only looks for a negation earlier in the clause; scripts/scoring_eval.py reports these.
    assert root_cause_named("reversal_policy", "Reversals weren't part of it; this is run-out.")
