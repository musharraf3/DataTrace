"""Write the practice cases in examples/practice.

The answers are typed by hand from the rows below, not computed by DataTrace, and
the script uses no DataTrace code. They were written by the same coding agent that
wrote the checker, so they are a regression test and a template, not blind evidence.
"""

import json
from pathlib import Path

OUT = Path(__file__).resolve().parents[1] / "examples" / "practice"


def contract(name, start, end, refunds):
    return {"name": name, "start": start, "end_exclusive": end, "status": "paid", "refund_policy": refunds}


def case(name, domain, description, terms, previous, current, previous_sql, current_sql):
    tables = ("orders", "customers")
    body = {"format_version": 1, "domain": domain, "description": description, "contract": terms,
            "snapshots": {"previous": dict(zip(tables, previous)), "current": dict(zip(tables, current))},
            "previous_sql": previous_sql, "current_sql": current_sql}
    (OUT / f"{name}.json").write_text(json.dumps(body, indent=1) + "\n", encoding="utf-8")


OCT = ("2026-10-01", "2026-11-01")
ORDERS = "SELECT order_id, revenue_cents FROM orders WHERE status = 'paid' AND order_date >= '2026-10-01' AND order_date < '2026-11-01'"
CLAIMS = "SELECT claim_id, paid_cents FROM claims WHERE status = 'paid' AND service_date >= '2026-10-01' AND service_date < '2026-11-01'"


def main():
    OUT.mkdir(parents=True, exist_ok=True)
    regions = [[1, "West"], [2, "East"], [3, "North"], [4, "South"]]
    plans = [[1, "Gold"], [2, "Silver"], [3, "Gold"], [4, "Bronze"]]

    # Order 12 is counted twice and order 14 is dropped. Both are 12,000 cents, so the total looks right.
    orders = [[11, 1, "2026-10-03", "paid", "sale", 8000], [12, 2, "2026-10-09", "paid", "sale", 12000],
              [13, 3, "2026-10-15", "paid", "sale", 5000], [14, 4, "2026-10-21", "paid", "sale", 12000]]
    joined = ORDERS.replace("FROM orders", "FROM orders JOIN customers USING (customer_id)")
    case("errors_that_cancel", "revenue", "The region breakdown was added this week. The total did not move at all.",
         contract("Paid October revenue", *OCT, "exclude"), (orders, regions),
         (orders, [[1, "West"], [2, "East"], [2, "East Coast"], [3, "North"]]), ORDERS, joined)

    # Last month's query dropped member 4. This month's does not. Nothing real changed.
    claims = [[21, 1, "2026-10-02", "paid", "sale", 30000], [22, 2, "2026-10-11", "paid", "sale", 45000],
              [23, 4, "2026-10-19", "paid", "sale", 61000]]
    old_join = CLAIMS.replace("FROM claims", "FROM claims JOIN eligibility USING (member_id)")
    case("old_report_was_wrong", "healthcare", "Paid claims jumped after the report was rewritten.",
         contract("Paid October claims", *OCT, "exclude"), (claims, plans[:3]), (claims, plans), old_join, CLAIMS)

    # The edit lets denied claim 34 in. Claim 33 is a real late claim.
    before = [[31, 1, "2026-10-05", "paid", "sale", 20000], [32, 2, "2026-10-06", "paid", "sale", 15000],
              [34, 3, "2026-10-08", "cancelled", "sale", 90000], [35, 3, "2026-10-09", "pending", "sale", 7000]]
    after = before + [[33, 4, "2026-10-28", "paid", "sale", 11000]]
    case("denied_claims_counted", "healthcare", "The status filter was simplified and paid claims rose.",
         contract("Paid October claims", *OCT, "exclude"), (before, plans), (after, plans), CLAIMS,
         CLAIMS.replace("status = 'paid'", "status <> 'pending'"))

    # Both queries count November 1. Comparing the two queries shows no difference.
    edge = [[41, 1, "2026-10-31", "paid", "sale", 9900], [42, 2, "2026-10-12", "paid", "sale", 4100]]
    edge_now = edge + [[43, 3, "2026-11-01", "paid", "sale", 26000]]
    inclusive = ORDERS.replace("order_date < '2026-11-01'", "order_date <= '2026-11-01'")
    case("same_mistake_in_both_queries", "revenue", "Revenue rose overnight. Nobody changed the query.",
         contract("Paid October revenue", *OCT, "exclude"), (edge, regions), (edge_now, regions), inclusive, inclusive)

    # Clean: the query looks different but returns the same rows; the rise is two late claims.
    late = claims[:2] + [[24, 3, "2026-10-25", "paid", "sale", 52000], [25, 4, "2026-10-30", "paid", "sale", 8000]]
    rewritten = ("SELECT c.claim_id, c.paid_cents FROM (SELECT * FROM claims WHERE service_date BETWEEN '2026-10-01' "
                 "AND '2026-10-31') c LEFT JOIN eligibility e ON e.member_id = c.member_id WHERE c.status IN ('paid')")
    case("clean_rewritten_query", "healthcare", "The query was rewritten and paid claims rose by a third.",
         contract("Paid October claims", *OCT, "exclude"), (claims[:2], plans), (late, plans), CLAIMS, rewritten)

    # Clean: revenue halves because refunds were posted, and the contract counts refunds.
    sold = [[51, 1, "2026-10-04", "paid", "sale", 40000], [52, 2, "2026-10-14", "paid", "sale", 40000]]
    refunded = sold + [[53, 2, "2026-10-20", "paid", "refund", -40000]]
    case("clean_refund_drop", "revenue", "October revenue halved between refreshes.",
         contract("Net October revenue", *OCT, "include"), (sold, regions), (refunded, regions), ORDERS, ORDERS)

    # Unclear: same rows, but nobody wrote down whether refunds count.
    case("refund_rule_missing", "revenue", "October revenue halved and the team disagrees about refunds.",
         contract("October revenue", *OCT, None), (sold, regions), (refunded, regions),
         ORDERS + " AND kind <> 'refund'", ORDERS)

    def answer(decision, total=None, items=None, note=""):
        return {"decision": decision, "correct_total_cents": total, "affected_items": items, "note": note}

    answers = {
        "answers_version": 1, "author": "Claude (coding agent)", "independent": False,
        "how_written": "Written after reading the checker, so this is a practice set and a template, not blind evidence.",
        "cases": {
            "errors_that_cancel": answer("HOLD", 37000, 2, "8,000 + 12,000 + 5,000 + 12,000; order 12 twice, order 14 gone"),
            "old_report_was_wrong": answer("MATCHES", 136000, 0, "30,000 + 45,000 + 61,000"),
            "denied_claims_counted": answer("HOLD", 46000, 1, "20,000 + 15,000 + 11,000; claim 34 is denied"),
            "same_mistake_in_both_queries": answer("HOLD", 14000, 1, "9,900 + 4,100; order 43 is November"),
            "clean_rewritten_query": answer("MATCHES", 135000, 0, "30,000 + 45,000 + 52,000 + 8,000"),
            "clean_refund_drop": answer("MATCHES", 40000, 0, "40,000 + 40,000 - 40,000"),
            "refund_rule_missing": answer("UNKNOWN", note="40,000 or 80,000 depending on the missing rule"),
        }}
    (OUT / "answers.json").write_text(json.dumps(answers, indent=1) + "\n", encoding="utf-8")


if __name__ == "__main__":
    main()
