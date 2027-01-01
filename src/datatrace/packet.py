"""One command from an incident to a decision a person can sign.

build_packet replays the wrong report, works out every affected row and why it is
wrong, checks the corrected query, and writes one folder. The decision is one of
three words, and UNKNOWN is a real answer. sign_off records what a named person
decided after re-checking that nothing in the folder changed.
"""

import csv
import hashlib
import io
import json
from datetime import datetime
from pathlib import Path

from .audit import audit_report
from .handoff import _money
from .inputs import bundle_dict, load_bundle, strict_json
from .investigator import Investigation, offline_walkthrough
from .reporting import markdown_report
from .runner import QueryRejected

HOLD, MATCHES, UNKNOWN = "HOLD", "MATCHES", "UNKNOWN"
SIGN_OFF_CHOICES = {
    HOLD: ["hold", "accept-correction", "needs-work"],
    MATCHES: ["accept-report", "hold", "needs-work"],
    UNKNOWN: ["hold", "needs-work"],
}


def explain_rows(incident):
    """Every affected item with the reason it is wrong, read from the source rows.

    No model and no sampling. The differences add up to the reporting error.
    """
    session = Investigation(incident)
    try:
        session.replay()
        d, contract = session.domain, incident.contract
        reported, expected = session.metric_rows[("current", "current")], session._contract_rows("current")
        snapshot = incident.snapshots["current"]
        source = {row[0]: row for row in snapshot["orders"]}
        members = {}
        for member, _ in snapshot["customers"]:
            members[member] = members.get(member, 0) + 1
        rows = {}
        for side, counter in [("reported", reported), ("expected", expected)]:
            for (key, cents), count in counter.items():
                item = rows.setdefault(key, {"key": key, "reported_rows": 0, "expected_rows": 0,
                                             "reported_cents": 0, "expected_cents": 0})
                item[f"{side}_rows"] += count
                item[f"{side}_cents"] += cents * count
        wrong = {key for key, _ in (reported - expected) | (expected - reported)}
        output = []
        for key in sorted(wrong):
            item, found = rows[key], source.get(key)
            item["difference_cents"] = item["reported_cents"] - item["expected_cents"]
            if found is None:
                reason, detail = "not in the source", f"no such {d.item} in the current snapshot"
            else:
                _, member, day, status, kind, _ = found
                matches = members.get(member, 0)
                if not item["expected_rows"]:
                    if status != contract["status"]:
                        reason, detail = "wrong status", f"status is {d.status(status)}"
                    elif not contract["start"] <= day < contract["end_exclusive"]:
                        reason, detail = "outside the period", f"dated {day}"
                    else:
                        reason, detail = f"excluded {d.reversal_noun}", f"kind is {d.kind(kind)}"
                elif not item["reported_rows"]:
                    reason = "left out"
                    detail = (f"{d.member_noun} has no {d.dim} row" if not matches
                              else f"eligible {d.item} missing from the report")
                elif item["reported_rows"] > item["expected_rows"]:
                    reason = "counted more than once"
                    detail = f"{item['reported_rows']} rows reported; {d.member_noun} has {matches} {d.dim} rows"
                else:
                    reason, detail = "different amount", "one row on each side, amounts differ"
            output.append({**item, "reason": reason, "detail": detail})
        return output
    finally:
        session.close()


def _open_questions(incident, reconciliation):
    """Things the check noticed but cannot settle. Listed even when the total is right."""
    from .domains import get
    d = get(incident.domain)
    snapshot = incident.snapshots["current"]
    counts = {}
    for member, _ in snapshot["customers"]:
        counts[member] = counts.get(member, 0) + 1
    repeated = sum(n > 1 for n in counts.values())
    unmatched = sum(row[1] not in counts for row in snapshot["orders"])
    blank = sum(not str(value).strip() for _, value in snapshot["customers"])
    open_items = []
    if incident.contract["refund_policy"] is None:
        open_items.append(f"The contract does not say whether {d.reversal_noun} count. Only the metric owner can answer.")
    if reconciliation and reconciliation["previous_error_cents"]:
        open_items.append("The previous report was wrong too, by "
                          f"{_money(reconciliation['previous_error_cents'])}. Anyone who used it needs the restated figure.")
    if repeated:
        open_items.append(f"{repeated:,} {d.member_noun}(s) have more than one {d.dim} row. Any report that joins "
                          "this table can double-count; ask its owner whether that is intended.")
    if unmatched:
        open_items.append(f"{unmatched:,} {d.item} row(s) have no matching {d.dim} row. An inner join drops them.")
    if blank:
        open_items.append(f"{blank:,} {d.dim} row(s) have a blank {d.attr}.")
    return open_items


def decide(incident):
    """Return the report, audit, affected rows and a decision. Never guesses."""
    try:
        report = offline_walkthrough(incident)
    except QueryRejected as exc:
        return {"decision": UNKNOWN, "why": f"A metric query could not be replayed: {exc}",
                "report": None, "audit": None, "rows": [], "open": _open_questions(incident, None)}
    audit = audit_report(incident, json.loads(json.dumps(report)))
    reconciliation = report["reconciliation"]
    open_items = _open_questions(incident, reconciliation)
    if reconciliation is None:
        return {"decision": UNKNOWN, "why": "The metric definition is incomplete, so no total can be called right.",
                "report": report, "audit": audit, "rows": [], "open": open_items}
    if not audit["passed"]:
        return {"decision": UNKNOWN, "why": "The evidence did not reproduce: " + audit["reason"],
                "report": report, "audit": audit, "rows": [], "open": open_items}
    rows = explain_rows(incident)
    if sum(row["difference_cents"] for row in rows) != reconciliation["current_error_cents"]:
        raise ValueError("Row differences do not add up to the reporting error. This is a DataTrace bug.")
    if rows:
        net = reconciliation["current_error_cents"]
        why = (f"The current report is wrong by {_money(net)} across {len(rows):,} item(s)." if net else
               f"The current total happens to be right, but {len(rows):,} item(s) in it are wrong and cancel out.")
        return {"decision": HOLD, "why": why, "report": report, "audit": audit, "rows": rows, "open": open_items}
    return {"decision": MATCHES, "why": "Every row of the current report matches the metric contract.",
            "report": report, "audit": audit, "rows": rows, "open": open_items}


def _cell(value):
    return str(value).replace("\\", "\\\\").replace("|", "\\|").replace("\n", " ")


def _review(incident, result, keys):
    from .domains import get
    d = get(incident.domain)
    report, rows = result["report"], result["rows"]
    lines = [f"# {result['decision']}: {_cell(incident.contract['name'])}", "", result["why"], ""]
    if report:
        replay, rec = report["replay"], report["reconciliation"]
        before, after = replay[0]["revenue_cents"], replay[3]["revenue_cents"]
        lines += ["## What moved", "", "| | Amount |", "| --- | ---: |",
                  f"| Previous report | {_money(before)} |"]
        if rec:
            lines += [f"| Error already in the previous report, removed | {_money(-rec['previous_error_cents'])} |",
                      f"| Real change | {_money(rec['underlying_change_cents'])} |",
                      f"| Error in the current report | {_money(rec['current_error_cents'])} |"]
        lines += [f"| Current report | {_money(after)} |"]
        if rec:
            lines += [f"| **Current total under the contract** | **{_money(rec['current_expected_cents'])}** |"]
        lines += [""]
    if rows:
        groups = {}
        for row in rows:
            group = groups.setdefault(row["reason"], [0, 0])
            group[0] += 1
            group[1] += row["difference_cents"]
        lines += ["## Why it is wrong", "", f"| Reason | {d.items.capitalize()} | Effect on the total |",
                  "| --- | ---: | ---: |"]
        lines += [f"| {reason} | {n:,} | {_money(cents)} |" for reason, (n, cents) in sorted(
            groups.items(), key=lambda g: (-abs(g[1][1]), g[0]))]
        lines += [f"| **Total** | **{len(rows):,}** | **{_money(sum(r['difference_cents'] for r in rows))}** |", "",
                  f"Largest {min(10, len(rows))} of {len(rows):,}; all of them are in `affected_rows.csv`.", "",
                  f"| {d.key} | Reported | Should be | Reason |", "| --- | ---: | ---: | --- |"]
        names = (keys or {}).get(d.key, {})
        for row in sorted(rows, key=lambda r: (-abs(r["difference_cents"]), r["key"]))[:10]:
            lines.append(f"| {_cell(names.get(str(row['key']), row['key']))} | {_money(row['reported_cents'])} | "
                         f"{_money(row['expected_cents'])} | {row['reason']}: {row['detail']} |")
        lines += ["", "## The corrected query", "", "```sql", report["correction_sql"].replace("```", "` ` `"), "```", "",
                  "Written from the metric contract, not by editing your query, so a breakdown your query adds (such as a "
                  "join to another table) is not in it. Checked row by row against the contract: 0 missing, 0 unexpected."]
    lines += ["", "## Not settled", ""]
    lines += [f"- {text}" for text in result["open"]] or ["- Nothing else was noticed in the supplied rows."]
    choices = ", ".join(f"`{x}`" for x in SIGN_OFF_CHOICES[result["decision"]])
    lines += ["- Whether the supplied rows are the real, complete source. This check cannot see that.", "",
              "## Sign-off", "", "Not signed. A person records their decision with:", "",
              "```sh", 'python -m datatrace sign-off THIS_FOLDER --reviewer "NAME" --decision CHOICE --minutes N', "```", "",
              f"Choices here: {choices}. `--minutes` is the reviewer's own time; `--manual-minutes` "
              "records how long the same question took without this packet, if someone measured it. "
              "No time saving is claimed until both exist.", "",
              "Deterministic check of the supplied rows. Not proof that the source is authentic, "
              "and not permission to release."]
    return "\n".join(lines) + "\n"


def _rows_csv(incident, rows, keys):
    from .domains import get
    d = get(incident.domain)
    names = (keys or {}).get(d.key, {})
    out = io.StringIO(newline="")
    writer = csv.writer(out, lineterminator="\n")
    writer.writerow([d.key, "reported_rows", "expected_rows", "reported_cents", "expected_cents",
                     "difference_cents", "reason", "detail"])
    for row in rows:
        name = str(names.get(str(row["key"]), row["key"]))
        # A spreadsheet runs a cell that starts like a formula; an ID never should.
        name = "'" + name if name[:1] in "=+-@\t\r" else name
        writer.writerow([name, *(row[x] for x in ["reported_rows", "expected_rows", "reported_cents",
                                                  "expected_cents", "difference_cents", "reason", "detail"])])
    return out.getvalue()


def _sha(raw):
    return hashlib.sha256(raw).hexdigest()


def build_packet(incident, destination, keys=None):
    destination = Path(destination)
    if destination.exists():
        raise ValueError("Choose a new output directory; existing packets are not overwritten.")
    raw = json.dumps(bundle_dict(incident), indent=2).encode("utf-8")
    incident = load_bundle(raw)  # Decide on exactly what is written down.
    result = decide(incident)
    files = {"incident.json": raw, "review.md": _review(incident, result, keys).encode("utf-8")}
    if result["report"]:
        report_bytes = json.dumps(result["report"], indent=2).encode("utf-8")
        files["report.json"] = report_bytes
        files["report.md"] = markdown_report(result["report"]).encode("utf-8")
        files["audit.json"] = (json.dumps({**result["audit"], "report_sha256": _sha(report_bytes)}, indent=2)
                               + "\n").encode("utf-8")
    if result["rows"]:
        files["affected_rows.csv"] = _rows_csv(incident, result["rows"], keys).encode("utf-8")
    if keys:
        files["keys.json"] = json.dumps(keys, indent=2).encode("utf-8")
    manifest = {"packet_version": 1, "decision": result["decision"], "why": result["why"],
                "files": {name: _sha(content) for name, content in sorted(files.items())}}
    destination.mkdir(parents=True)
    for name, content in files.items():
        (destination / name).write_bytes(content)
    (destination / "manifest.json").write_text(json.dumps(manifest, indent=2) + "\n", encoding="utf-8")
    return manifest


def sign_off(folder, *, reviewer, decision, minutes, manual_minutes=None, note="", now=None):
    """Record a person's decision, but only on a packet that still checks out."""
    folder = Path(folder)
    target = folder / "sign_off.json"
    if target.exists():
        raise ValueError("This packet is already signed. Build a new packet to decide again.")
    if not reviewer.strip():
        raise ValueError("A sign-off needs the name of the person making it.")
    for value in [minutes] + ([] if manual_minutes is None else [manual_minutes]):
        if not 0 < value < 100000:
            raise ValueError("Minutes must be a positive number that someone measured.")
    manifest_raw = (folder / "manifest.json").read_bytes()
    manifest = strict_json(manifest_raw, "manifest.json")
    for name, digest in manifest["files"].items():
        path = folder / name
        if Path(name).name != name or not path.is_file() or _sha(path.read_bytes()) != digest:
            raise ValueError(f"{name} changed or is missing since the packet was built. Build a new packet.")
    fresh = decide(load_bundle((folder / "incident.json").read_bytes()))
    if (fresh["decision"], fresh["why"]) != (manifest["decision"], manifest["why"]):
        raise ValueError("Re-checking the incident gives a different decision than the packet. Build a new packet.")
    allowed = SIGN_OFF_CHOICES[fresh["decision"]]
    if decision not in allowed:
        raise ValueError(f"A packet that says {fresh['decision']} can be signed as: {', '.join(allowed)}.")
    record = {"reviewer": reviewer.strip(), "decision": decision, "packet_decision": fresh["decision"],
              "manifest_sha256": _sha(manifest_raw), "minutes": minutes, "manual_minutes": manual_minutes,
              "note": note, "signed_at": (now or datetime.now().astimezone()).isoformat(timespec="seconds"),
              "scope": "A typed record of who decided what, tied to these files. Not a cryptographic signature."}
    target.write_text(json.dumps(record, indent=2) + "\n", encoding="utf-8")
    return record
