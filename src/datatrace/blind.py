"""Test DataTrace on incidents someone else wrote, with the answers sealed first.

The author keeps answers.json, and hands over the incident files plus the seal (its
SHA-256). DataTrace's decisions are written before the answers are opened, and the
seal shows the answers were not changed afterwards. Whether the author is
independent is their statement; the result repeats it and cannot check it.
"""

import hashlib
import json
from pathlib import Path

from .inputs import InputError, load_bundle, reject_unknown, strict_json
from .investigator import Investigation
from .packet import HOLD, MATCHES, UNKNOWN, decide
from .runner import QueryRejected

ANSWER_KEYS = ["answers_version", "author", "independent", "how_written", "cases"]
CASE_KEYS = ["decision", "correct_total_cents", "affected_items", "note"]


def seal(answers_raw):
    read_answers(answers_raw)
    return hashlib.sha256(answers_raw).hexdigest()


def read_answers(raw):
    data = strict_json(raw, "Answers")
    if not isinstance(data, dict) or data.get("answers_version") != 1:
        raise InputError("Expected answers_version 1.")
    reject_unknown(data, ANSWER_KEYS, "Answers")
    if not isinstance(data.get("author"), str) or not data["author"].strip():
        raise InputError("Answers need an author.")
    if type(data.get("independent")) is not bool:
        raise InputError("Answers must say independent: true or false.")
    if not isinstance(data.get("how_written"), str) or not data["how_written"].strip():
        raise InputError("Answers must say how_written, so a reader can judge independence.")
    if not isinstance(data.get("cases"), dict) or not data["cases"]:
        raise InputError("Answers need at least one case.")
    for name, case in data["cases"].items():
        if not isinstance(case, dict):
            raise InputError(f"Answer {name} must be an object.")
        reject_unknown(case, CASE_KEYS, f"Answer {name}")
        if case.get("decision") not in {HOLD, MATCHES, UNKNOWN}:
            raise InputError(f"Answer {name}: decision must be HOLD, MATCHES or UNKNOWN.")
        known = case["decision"] != UNKNOWN
        for field in ("correct_total_cents", "affected_items"):
            if (type(case.get(field)) is int) != known:
                raise InputError(f"Answer {name}: {field} must be " + ("a whole number." if known else "null for UNKNOWN."))
    return data


def _ours(incident):
    result = decide(incident)
    rec = (result["report"] or {}).get("reconciliation")
    known = result["decision"] != UNKNOWN
    return {"decision": result["decision"], "correct_total_cents": rec["current_expected_cents"] if known else None,
            "affected_items": len(result["rows"]) if known else None}


def _old_query(incident):
    """The usual quick check: run last month's query on this month's data and
    call any difference in the total the error."""
    session = Investigation(incident)
    try:
        replay = session.replay()
    except QueryRejected:
        return {"decision": UNKNOWN, "correct_total_cents": None, "affected_items": None}
    finally:
        session.close()
    old, new = replay[1]["revenue_cents"], replay[3]["revenue_cents"]
    return {"decision": MATCHES if old == new else HOLD, "correct_total_cents": old, "affected_items": None}


def run_blind(folder, answers_raw, expected_seal=None):
    digest = hashlib.sha256(answers_raw).hexdigest()
    if expected_seal and expected_seal.strip().lower() != digest:
        raise InputError("The answers do not match the seal, so they changed after it was given.")
    paths = sorted(Path(folder).glob("*.json"))
    incidents = {path.stem: path for path in paths if path.name != "answers.json"}
    if not incidents:
        raise InputError("No incident files (*.json) in that folder.")
    decided = {}
    for name, path in incidents.items():
        incident = load_bundle(path.read_bytes())
        decided[name] = (_ours(incident), _old_query(incident))
    answers = read_answers(answers_raw)
    if set(answers["cases"]) != set(decided):
        odd = sorted(set(answers["cases"]) ^ set(decided))
        raise InputError(f"Every incident needs one answer and the reverse. Unpaired: {', '.join(odd)}.")
    rows = []
    for name, (ours, simple) in decided.items():
        truth = {key: answers["cases"][name].get(key) for key in ("decision", "correct_total_cents", "affected_items")}
        rows.append({"case": name, "answer": truth, "datatrace": ours, "old_query": simple,
                     "datatrace_right": ours == truth,
                     "old_query_right": all(simple[k] == truth[k] for k in ("decision", "correct_total_cents"))})
    clean = [r for r in rows if r["answer"]["decision"] == MATCHES]
    return {"author": answers["author"], "independent": answers["independent"], "how_written": answers["how_written"],
            "answers_sha256": digest, "seal_checked": bool(expected_seal), "cases": rows,
            "datatrace_right": sum(r["datatrace_right"] for r in rows),
            "old_query_right": sum(r["old_query_right"] for r in rows), "total": len(rows),
            "clean_cases": len(clean),
            "datatrace_false_holds": sum(r["datatrace"]["decision"] == HOLD for r in clean),
            "old_query_false_holds": sum(r["old_query"]["decision"] == HOLD for r in clean)}


def _show(cell):
    total = cell["correct_total_cents"]
    return cell["decision"] + (f", ${total / 100:,.2f}" if total is not None else "")


def markdown(result):
    who = "the author says they are independent of this project" if result["independent"] else "not independent of this project"
    lines = ["# Sealed-answer test", "", f"Cases by {result['author']} ({who}). {result['how_written']}", "",
             f"Answers SHA-256: `{result['answers_sha256']}`"
             + ("" if result["seal_checked"] else " (no earlier seal was supplied to compare)"), "",
             "| Case | Answer | DataTrace | Old query on new data |", "| --- | --- | --- | --- |"]
    for r in result["cases"]:
        mark = lambda good: "right" if good else "**wrong**"
        lines.append(f"| {r['case']} | {_show(r['answer'])} | {_show(r['datatrace'])} ({mark(r['datatrace_right'])}) | "
                     f"{_show(r['old_query'])} ({mark(r['old_query_right'])}) |")
    lines += ["", f"DataTrace: {result['datatrace_right']} of {result['total']} right "
              f"(decision, corrected total and number of affected items), "
              f"{result['datatrace_false_holds']} false holds on {result['clean_cases']} clean cases. "
              f"Old query on new data: {result['old_query_right']} of {result['total']} right "
              f"(decision and total), {result['old_query_false_holds']} false holds."]
    return "\n".join(lines) + "\n"


def dump(result):
    return json.dumps(result, indent=2) + "\n"
