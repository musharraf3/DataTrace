"""Uploads and validation speak the domain's own words.

A claims analyst uploads claim_id, member_id, paid/pending/denied and
claim/reversal. Errors used to come back in retail words (order_id,
cancelled, sale or refund), and a claims file that used the retail words
"cancelled" or "sale" passed silently."""

import pytest

from datatrace.healthcare import make_claims_case
from datatrace.inputs import InputError, load_csv, snapshot_csv, validate_snapshot

CLAIMS = b"claim_id,member_id,service_date,status,kind,paid_cents\n"
ELIG = b"member_id,plan\n"


def test_claims_round_trip_still_works():
    case = make_claims_case()
    text = snapshot_csv(case, "current", "orders").encode()
    assert load_csv(text, "orders", "healthcare") == case.snapshots["current"]["orders"]


@pytest.mark.parametrize("body, message", [
    (b"1,1,2009-11-02,approved,claim,100\n",
     "line 2: status must be paid, pending, or denied \\(got 'approved'\\)"),
    (b"1,1,2009-11-02,paid,refund,100\n",
     "line 2: kind must be claim or reversal \\(got 'refund'\\)"),
    (b"1,1,2009-11-02,paid,claim,100\n1,2,2009-11-03,paid,claim,5\n",
     "claims row 2: claim_id 1 appears more than once; source claims must be unique"),
    (b"0,1,2009-11-02,paid,claim,100\n", "claims row 1: claim_id must be"),
    (b"1,1,2009-13-02,paid,claim,100\n", "claims row 1: service_date is not a real"),
])
def test_claims_errors_use_claims_words(body, message):
    with pytest.raises(InputError, match=message):
        load_csv(CLAIMS + body, "orders", "healthcare")


@pytest.mark.parametrize("word", [b"cancelled", b"sale"])
def test_retail_words_are_not_accepted_in_a_claims_file(word):
    row = (b"1,1,2009-11-02,cancelled,claim,100\n" if word == b"cancelled"
           else b"1,1,2009-11-02,paid,sale,100\n")
    with pytest.raises(InputError):
        load_csv(CLAIMS + row, "orders", "healthcare")


def test_denied_and_reversal_map_to_the_internal_values():
    rows = load_csv(CLAIMS + b"1,1,2009-11-02,denied,reversal,-100\n", "orders", "healthcare")
    assert rows == [(1, 1, "2009-11-02", "cancelled", "refund", -100)]


def test_eligibility_errors_name_the_plan_column():
    with pytest.raises(InputError, match="eligibility row 1: Plan must be text"):
        load_csv(ELIG + b"1," + b"x" * 81 + b"\n", "customers", "healthcare")


def test_retail_errors_are_unchanged_in_meaning():
    with pytest.raises(InputError, match="orders row 1: order_id 5 appears|orders row 2: order_id 5"):
        validate_snapshot({"orders": [[5, 1, "2026-11-01", "paid", "sale", 1],
                                      [5, 1, "2026-11-01", "paid", "sale", 1]],
                           "customers": []})



def test_unicode_noninteger_is_a_domain_input_error_not_a_crash():
    row = "1,1,2009-11-02,paid,claim,²\n".encode()
    with pytest.raises(InputError, match="CSV line 2: paid_cents must be a whole number"):
        load_csv(CLAIMS + row, "orders", "healthcare")


def test_csv_error_uses_physical_line_after_blank_row():
    row = b"\n1,1,2009-11-02,paid,claim,not-an-integer\n"
    with pytest.raises(InputError, match="CSV line 3: paid_cents must be a whole number"):
        load_csv(CLAIMS + row, "orders", "healthcare")
