# Sealed-answer test

Cases by Claude (coding agent) (not independent of this project). Written after reading the checker, so this is a practice set and a template, not blind evidence.

Answers SHA-256: `bb5a1d732d3fdf93a85ee00a203fc4901fdfa4a10bd9cc02bd5a7771d014662e` (no earlier seal was supplied to compare)

| Case | Answer | DataTrace | Old query on new data |
| --- | --- | --- | --- |
| clean_refund_drop | MATCHES, $400.00 | MATCHES, $400.00 (right) | MATCHES, $400.00 (right) |
| clean_rewritten_query | MATCHES, $1,350.00 | MATCHES, $1,350.00 (right) | MATCHES, $1,350.00 (right) |
| denied_claims_counted | HOLD, $460.00 | HOLD, $460.00 (right) | HOLD, $460.00 (right) |
| errors_that_cancel | HOLD, $370.00 | HOLD, $370.00 (right) | MATCHES, $370.00 (**wrong**) |
| old_report_was_wrong | MATCHES, $1,360.00 | MATCHES, $1,360.00 (right) | MATCHES, $1,360.00 (right) |
| refund_rule_missing | UNKNOWN | UNKNOWN (right) | HOLD, $800.00 (**wrong**) |
| same_mistake_in_both_queries | HOLD, $140.00 | HOLD, $140.00 (right) | MATCHES, $400.00 (**wrong**) |

DataTrace: 7 of 7 right (decision, corrected total and number of affected items), 0 false holds on 3 clean cases. Old query on new data: 4 of 7 right (decision and total), 0 false holds.
