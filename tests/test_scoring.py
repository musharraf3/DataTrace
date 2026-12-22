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


def test_direction_must_match_the_sign():
    assert dollar_split_correct("Genuine run-out rose $4,561,400. An error overstated paid claims by $649,400.", REC)
    assert not dollar_split_correct("Genuine run-out fell $4,561,400. An error overstated paid claims by $649,400.", REC)
    assert not dollar_split_correct("Genuine run-out rose $4,561,400. An error understated paid claims by $649,400.", REC)
    assert not dollar_split_correct("Real change: -$4,561,400. Reporting error: $649,400.", REC)
    assert not dollar_split_correct("Real change: ($4,561,400). Reporting error: $649,400.", REC)
    down = {"underlying_change_cents": 10000, "current_error_cents": -60000}
    assert dollar_split_correct("Real growth was $100. Dropped orders understated revenue by $600.", down)
    assert not dollar_split_correct("Real growth was $100. A duplicate join overstated revenue by $600.", down)


def test_a_claimed_error_where_none_is_expected_fails():
    zero = {"underlying_change_cents": 30000, "current_error_cents": 0, "previous_expected_cents": 100000,
            "current_expected_cents": 130000, "previous_error_cents": 0}
    assert dollar_split_correct("Revenue grew $300 from $1,000 to $1,300; it is genuine.", zero)
    assert dollar_split_correct("Real growth of $300. There is no reporting error of any amount, not even $5.", zero)
    assert not dollar_split_correct("Real growth of $300. A reporting error overstated revenue by $45.", zero)
    assert not dollar_split_correct("Real growth of $300, plus a $45 duplicate-join error.", zero)
    no_change = {"underlying_change_cents": 0, "current_error_cents": -10000}
    assert not dollar_split_correct("Real growth of $250, and a refund error of -$100.", no_change)


def test_a_labelled_error_matching_the_real_change_still_fails():
    decline = {"underlying_change_cents": -100000, "current_error_cents": 0}
    claims_both = "Revenue fell $1,000; this is a real decline. Separately, a $1,000 reporting error overstated revenue."
    assert not dollar_split_correct(claims_both, decline)
    assert dollar_split_correct("Revenue fell $1,000, a real decline, not a reporting error.", decline)
    assert dollar_split_correct("The $1,000 drop is real; the error check found nothing.", decline)


def test_amounts_in_cents_are_read_as_dollars():
    assert labelled_amounts("A defect of 64940000 cents.") == [(649400.0, "error")]


REC_MIXED = {"underlying_change_cents": 500000, "current_error_cents": 64940000,
             "previous_expected_cents": None, "current_expected_cents": None}


def test_a_denied_amount_is_not_a_claim_of_it():
    # Saying the error was NOT the right amount must not earn the dollar split.
    assert not dollar_split_correct("Real growth was $5,000 and the error was not $649,400.", REC_MIXED)
    assert not dollar_split_correct("Real growth was $5,000; there was no error of $649,400.", REC_MIXED)


def test_a_denial_after_the_amount_does_not_deny_it():
    # "not the $654,400 reported" denies a different figure; the $5,000 before it stands.
    text = "Real change was $5,000 — not the $654,400 reported — and the error was $649,400."
    assert dollar_split_correct(text, REC_MIXED)


def test_a_label_past_and_belongs_to_the_next_amount():
    # "duplicate" is fewer characters from "$5 thousand" than "growth" is, but it sits past
    # the "and", so it labels the second amount, not the first.
    text = "Real growth was about $5 thousand and the duplicate error was roughly $649 thousand."
    assert labelled_amounts(text) == [(5000.0, "real"), (649000.0, "error")]
    assert dollar_split_correct(text, REC_MIXED)
    assert not dollar_split_correct(
        "The error was about $5 thousand and real growth was roughly $649 thousand.", REC_MIXED)



def test_negation_in_other_explicit_side_does_not_deny_amount():
    rec = {**REC_MIXED, "underlying_change_cents": 0}
    assert dollar_split_correct("There was no real change and the reporting error was $649,400.", rec)
    assert not dollar_split_correct("There was no real change and the reporting error was not $649,400.", rec)
    assert not dollar_split_correct("Real change was not $5,000 and reporting error was $649,400.", REC_MIXED)



def test_bare_claim_counts_do_not_earn_currency_split():
    assert not dollar_split_correct("Real growth was 5,000 claims; reporting error involved 649,400 claims.", REC_MIXED)
    assert dollar_split_correct("Real growth was 5,000 dollars; reporting error was 649,400 USD.", REC_MIXED)
