"""Does the answer-quality rubric score explanations the way a reviewer would? (offline, free)

Takes the 15 recorded agent runs in examples/recorded, keeps each explanation as a control, and
rewrites it four ways with a known answer:

- swapped: the real-change and reporting-error amounts trade places. Dollar split must fail.
- compact: amounts written as "$4.56 million" or "$115k". Dollar split must still pass.
- cause denied: the explanation says the cause did not happen ("no duplicate members from the
  join"). Root cause named must fail.
- denied after: the same denial with the negation after the keyword ("duplicates: none found").
  Reported, not required: the rubric only looks for a negation earlier in the clause.

It also writes a short explanation from each run's reconciliation, three ways:

- signed: the right amounts in the right direction ("an increase of", "overstated the total by").
  Dollar split must pass.
- direction flipped: the same amounts in the opposite direction. Dollar split must fail.
- claims a zero side: where the reconciliation says the error (or the real change) is zero, the
  explanation claims a nonzero amount for it. Dollar split must fail.
- amount denied: one side's right amount is stated and the other side's right amount is denied
  ("The reporting error was not $649,400.00."). Dollar split must fail.
- joined by "and": both amounts in one sentence, written in thousands and joined by "and", so
  the next label after the first amount belongs to the second. Dollar split must pass.

Scores every text with the previous rubric (scripts/scoring_v1.py) and the current one, and writes
results/scoring_eval.md. Exits non-zero if the current rubric gets a required case wrong.
"""

import json
import re
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "src"))
sys.path.insert(0, str(ROOT / "scripts"))

import scoring_v1 as old  # noqa: E402

from datatrace import scoring as new  # noqa: E402

DENIALS = {
    "duplicate_join": ("There were no duplicate customers from the join.", "Duplicate customers from the join: none found."),
    "crm_migration": ("There were no duplicate customers from the join.", "Duplicate customers from the join: none found."),
    "eligibility_spans": ("There were no duplicate members from the eligibility join.",
                          "Duplicate members from the eligibility join: none found."),
    "dropped_records": ("No orders were dropped or missing after the inner join.",
                        "Orders dropped or missing after the inner join: none."),
    "date_filter": ("There was no change to the end bound or the cutoff.", "End bound and cutoff: unchanged."),
    "cutoff_change": ("There was no change to the end bound or the cutoff.", "End bound and cutoff: unchanged."),
    "service_date_cutoff": ("There was no change to the end bound or the cutoff.", "End bound and cutoff: unchanged."),
    "pending_counted": ("No pending claims were counted.", "Pending claims counted: none."),
    "status_filter": ("No pending orders were counted.", "Pending orders counted: none."),
    "ambiguous": ("No refunds were involved.", "Refunds involved: none."),
    "refund_policy": ("No refunds were involved.", "Refunds involved: none."),
    "reversal_policy": ("No reversals were involved.", "Reversals involved: none."),
}
_MONEY = re.compile(r"-?\$[\d,]+(?:\.\d+)?")


def _family(name):
    return name.split("-", 1)[1] if "-" in name else name


def _text(report):
    return " ".join(str(x) for x in [report.get("root_cause"), report.get("model_summary") or report.get("summary"),
                                     (report.get("clarification") or {}).get("question")])


def _value(token):
    return abs(float(token.replace("$", "").replace(",", "")))


def _close(value, cents):
    return cents != 0 and abs(value - abs(cents) / 100) <= max(0.01 * abs(cents) / 100, 1.0)


def swap(text, rec):
    """Trade every written form of the real-change amount with the reporting-error amount."""
    real, error = rec["underlying_change_cents"], rec["current_error_cents"]
    real_forms = {t for t in _MONEY.findall(text) if _close(_value(t), real)}
    error_forms = {t for t in _MONEY.findall(text) if _close(_value(t), error)}
    if not real_forms or not error_forms:
        return None
    real_form, error_form = max(real_forms, key=len), max(error_forms, key=len)

    def flip(match):
        token = match.group(0)
        if _close(_value(token), real):
            return error_form
        if _close(_value(token), error):
            return real_form
        return token

    return _MONEY.sub(flip, text)


def compact(text):
    """Write amounts of $1,000 or more as "$115k" or "$4.56 million"."""
    def short(match):
        token = match.group(0)
        sign = "-" if token.startswith("-") else ""
        value = _value(token)
        if value >= 1e6:
            return f"{sign}${value / 1e6:.3g} million"
        if value >= 1e3:
            return f"{sign}${value / 1e3:.3g}k"
        return token

    out = _MONEY.sub(short, text)
    return out if out != text else None


def _sentence(side, cents):
    if side == "real":
        if cents == 0:
            return "There was no real change."
        return f"The real change was {'an increase' if cents > 0 else 'a decrease'} of ${abs(cents) / 100:,.2f}."
    if cents == 0:
        return "There is no reporting error."
    return f"A reporting error {'overstated' if cents > 0 else 'understated'} the total by ${abs(cents) / 100:,.2f}."


def signed(rec, flip=1):
    real, error = rec["underlying_change_cents"], rec["current_error_cents"]
    return _sentence("real", flip * real) + " " + _sentence("error", flip * error)


def claims_zero_side(rec):
    """Claim a nonzero amount, unlike any other figure in the case, for the side that should be zero."""
    real, error = rec["underlying_change_cents"], rec["current_error_cents"]
    other = abs(real or error)
    made_up = max(other * 7 // 100, 5000)
    if error == 0:
        return _sentence("real", real) + " " + _sentence("error", made_up)
    if real == 0:
        return _sentence("real", made_up) + " " + _sentence("error", error)
    return None


def amount_denied(rec):
    """State one side's right amount and deny the other side's right amount."""
    real, error = rec["underlying_change_cents"], rec["current_error_cents"]
    if error:
        return _sentence("real", real) + f" The reporting error was not ${abs(error) / 100:,.2f}."
    if real:
        return f"The real change was not ${abs(real) / 100:,.2f}. " + _sentence("error", error)
    return None


def joined_by_and(rec):
    """Both amounts in one sentence, in thousands, joined by "and"."""
    real, error = rec["underlying_change_cents"], rec["current_error_cents"]
    if not real or not error:
        return None
    return (f"The real change was {'an increase' if real > 0 else 'a decrease'} of about "
            f"${abs(real) / 1e5:.4g} thousand and a reporting error "
            f"{'overstated' if error > 0 else 'understated'} the total by ${abs(error) / 1e5:.4g} thousand.")


def main():
    rows, failures = [], []
    for path in sorted((ROOT / "examples" / "recorded").glob("*.json")):
        name = path.stem
        family = _family(name).replace("-", "_")
        scoring_family = name.replace("-", "_").replace("classic_", "")
        report = json.loads(path.read_text(encoding="utf-8"))["report"]
        text, rec, label = _text(report), report.get("reconciliation"), report.get("classification")
        mixed = rec and rec["current_error_cents"] != 0 and rec["underlying_change_cents"] != 0

        def score(kind, variant, check, expected, required=True, name=name, rec=rec, family=scoring_family,
                  label=label):
            if variant is None:
                return
            if check == "split":
                was = bool(old.dollar_split_correct(variant, rec))
                now = bool(new.dollar_split_correct(variant, rec))
            else:
                was = bool(old.root_cause_named(family, variant, label))
                now = bool(new.root_cause_named(family, variant, label))
            rows.append({"case": name, "kind": kind, "check": check, "expected": expected, "was": was, "now": now,
                         "required": required})
            if required and now != expected:
                failures.append(f"{name} {kind} {check}: expected {expected}, got {now}")

        score("control", text, "named", True)
        if rec:
            score("control", text, "split", True)
            score("compact", compact(text), "split", True)
        if mixed:
            score("swapped", swap(text, rec), "split", False)
        if rec:
            score("signed", signed(rec), "split", True)
            score("direction flipped", signed(rec, flip=-1), "split", False)
            score("claims a zero side", claims_zero_side(rec), "split", False)
            score("amount denied", amount_denied(rec), "split", False)
        if mixed:
            score("joined by \"and\"", joined_by_and(rec), "split", True)
        if family in DENIALS:
            before, after = DENIALS[family]
            score("cause denied", before + " The change is genuine run-out.", "named", False)
            score("denied after", after + " The change is genuine run-out.", "named", False, required=False)

    lines = ["# Scoring rubric eval", "",
             (f"{len({r['case'] for r in rows})} recorded agent runs from `examples/recorded`, each scored as written "
              "and rewritten with a known answer. Generated by `python scripts/scoring_eval.py`."), "",
             "| Rewrite | Check | Should score | Previous rubric right | Current rubric right |",
             "| --- | --- | --- | --- | --- |"]
    groups = {}
    for r in rows:
        groups.setdefault((r["kind"], r["check"], r["expected"]), []).append(r)
    for (kind, check, expected), group in groups.items():
        n = len(group)
        was = sum(r["was"] == expected for r in group)
        now = sum(r["now"] == expected for r in group)
        check_name = "Dollar split correct" if check == "split" else "Root cause named"
        lines.append(f"| {kind} | {check_name} | {'pass' if expected else 'fail'} | {was} of {n} | {now} of {n} |")
    missed = [r for r in rows if not r["required"] and r["now"] != r["expected"]]
    lines += ["", "## Still scored wrong", ""]
    if missed:
        lines.append("Denials with the negation after the keyword, which the rubric does not read:")
        lines.append("")
        lines += [f"- {r['case']}" for r in missed]
    else:
        lines.append("None.")
    out = ROOT / "results" / "scoring_eval.md"
    out.write_text("\n".join(lines) + "\n", encoding="utf-8")
    print("\n".join(lines))
    if failures:
        print("\nRequired cases scored wrong:\n" + "\n".join(failures))
        return 1
    return 0


if __name__ == "__main__":
    sys.exit(main())
