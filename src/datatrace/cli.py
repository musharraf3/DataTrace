"""Headless incident import, investigation and artifact export."""

import argparse
import hashlib
import json
from pathlib import Path

from .audit import audit_report
from .cases import make_case
from .inputs import bundle_dict, load_bundle
from .investigator import Investigation, offline_walkthrough
from .meta import MetaAPIError, investigate_meta, investigate_baseline
from .reporting import markdown_report
from .scenarios import SCENARIOS, make_realistic_case


def _print_event(event):
    kind = event["type"]
    if kind == "tool_call":
        print(f"[{event['t']:6.1f}s] {event['tool']}: {event.get('purpose') or event.get('question') or ''}", flush=True)
    elif kind in {"diagnosis", "review", "clarification", "verified"}:
        detail = event.get("classification") or event.get("verdict") or event.get("question") or event.get("reason")
        print(f"[{event['t']:6.1f}s] {kind}: {detail}", flush=True)


def main(argv=None):
    parser = argparse.ArgumentParser(prog="datatrace")
    commands = parser.add_subparsers(dest="command", required=True)
    handoff = commands.add_parser("reviewer-handoff", help="Build the offline synthetic buyer review packet.")
    handoff.add_argument("--output-dir", default="artifacts/handoff")
    sample = commands.add_parser("sample", help="Create a reusable incident input template.")
    sample.add_argument("--family", choices=["duplicate_join", "dropped_records", "date_filter", "growth", "ambiguous"], default="duplicate_join")
    sample.add_argument("--realistic", choices=list(SCENARIOS), help="Write a ~4k-order realistic incident instead.")
    sample.add_argument("--output", default="incident.json")
    run = commands.add_parser("investigate", help="Investigate an incident JSON bundle.")
    run.add_argument("incident")
    run.add_argument("--mode", choices=["offline", "meta", "baseline"], default="offline")
    run.add_argument("--allow-paid", action="store_true")
    run.add_argument("--review", action="store_true", help="Add the independent muse-wonder-1.0 reviewer (meta mode).")
    run.add_argument("--output-dir", default="artifacts/investigation")
    verify = commands.add_parser("verify", help="Independently check candidate SQL.")
    verify.add_argument("incident")
    verify.add_argument("sql_file")
    wh = commands.add_parser(
        "warehouse-check",
        help="Write a Snowflake worksheet that runs this check on your own tables.")
    wh.add_argument("incident", help="Incident JSON: needs contract, current_sql and domain.")
    wh.add_argument("--source", action="append", default=[], metavar="NAME=TABLE_OR_SELECT",
                    help="Where each DataTrace table lives, e.g. claims=ANALYTICS.CLAIMS.INPATIENT. "
                         "A SELECT can rename your columns to DataTrace's.")
    wh.add_argument("--previous-at", metavar="TIMESTAMP",
                    help="Read the previous snapshot with Snowflake Time Travel at this time.")
    wh.add_argument("--previous-source", action="append", default=[], metavar="NAME=TABLE_OR_SELECT",
                    help="Previous snapshot sources, instead of --previous-at.")
    fix = wh.add_mutually_exclusive_group()
    fix.add_argument("--report", help="A DataTrace report.json whose correction SQL to check too.")
    fix.add_argument("--correction-sql", help="A file with correction SQL to check too.")
    wh.add_argument("--dialect", choices=["snowflake", "sqlite"], default="snowflake")
    wh.add_argument("--output", help="Write the worksheet here instead of printing it.")
    audit = commands.add_parser("audit-report", help="Reproduce numerical evidence in an exported report without a model.")
    audit.add_argument("incident")
    audit.add_argument("report")
    args = parser.parse_args(argv)
    try:
        if args.command == "reviewer-handoff":
            from .handoff import generate_handoff
            print(f"Created {generate_handoff(args.output_dir)}")
            return
        if args.command == "sample":
            destination = Path(args.output)
            destination.parent.mkdir(parents=True, exist_ok=True)
            incident = make_realistic_case(args.realistic) if args.realistic else make_case(args.family)
            destination.write_text(json.dumps(bundle_dict(incident), indent=2), encoding="utf-8")
            print(f"Created {destination}")
            return
        if args.command == "warehouse-check":
            from .warehouse import parse_sources, render, time_travel
            spec = json.loads(Path(args.incident).read_text(encoding="utf-8"))
            sources = parse_sources(args.source)
            previous = parse_sources(args.previous_source) or None
            if args.previous_at:
                if previous:
                    parser.error("Use --previous-at or --previous-source, not both.")
                previous = time_travel(sources, args.previous_at)
            correction = None
            if args.report:
                correction = json.loads(Path(args.report).read_text(encoding="utf-8")).get("correction_sql")
            elif args.correction_sql:
                correction = Path(args.correction_sql).read_text(encoding="utf-8")
            sql = render(spec, sources=sources, previous_sources=previous,
                         correction_sql=correction, dialect=args.dialect)
            if args.output:
                Path(args.output).parent.mkdir(parents=True, exist_ok=True)
                Path(args.output).write_text(sql, encoding="utf-8")
                print(f"Wrote {args.output}")
            else:
                print(sql, end="")
            return
        incident = load_bundle(Path(args.incident).read_bytes())
        if args.command == "audit-report":
            with Path(args.report).open("rb") as report_file:
                raw = report_file.read(32 * 1024 * 1024 + 1)
            if len(raw) > 32 * 1024 * 1024:
                raise ValueError("Report JSON must be at most 32 MiB.")
            try:
                result = audit_report(incident, json.loads(raw))
            except RecursionError:
                raise ValueError("Report JSON nesting is too deep.") from None
            result["report_sha256"] = hashlib.sha256(raw).hexdigest()
            print(json.dumps(result, indent=2))
            if not result["passed"]:
                raise SystemExit(1)
            return
        if args.command == "verify":
            session = Investigation(incident)
            try:
                result = session.verify(Path(args.sql_file).read_text(encoding="utf-8"))
            finally:
                session.close()
            print(json.dumps(result, indent=2))
            if not result["verified"]:
                raise SystemExit(1)
            return
        if args.mode != "offline" and not args.allow_paid:
            parser.error("Live modes require --allow-paid.")
        if args.mode != "offline":
            from dotenv import load_dotenv
            load_dotenv()
        if args.mode == "meta":
            from .openweight import make_agent_client
            report = investigate_meta(incident, client=make_agent_client(), review=args.review, on_event=_print_event)
            report.pop("resume_state", None)
        else:
            report = {"offline": offline_walkthrough, "baseline": investigate_baseline}[args.mode](incident)
        destination = Path(args.output_dir)
        destination.mkdir(parents=True, exist_ok=True)
        (destination / "report.json").write_text(json.dumps(report, indent=2), encoding="utf-8")
        (destination / "report.md").write_text(markdown_report(report), encoding="utf-8")
        print(json.dumps({"classification": report["classification"], "report_directory": str(destination)}, indent=2))
    except (OSError, ValueError, KeyError, MetaAPIError) as exc:
        parser.exit(2, f"DataTrace: {exc}\n")
