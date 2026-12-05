"""Run the loan cases through the real graph and write a report.

uv run python -m evals.run --fake --reps 3 --name dryrun --out DIR   free: a model that answers from the truth
uv run python -m evals.run --name first                       live: uses default_model(), may cost money
uv run python -m evals.run --cases clean_small-1,month_gap-1 --reps 1 --fake
uv run python -m evals.run --export-recordings                 no model calls: rebuild loan_agent/recordings.json from the latest complete run

--out DIR puts every output under DIR instead of evals/ (results/, runs/ and recordings.json).
"""

import argparse
import json
import math
import os
import tempfile
import time
from concurrent.futures import ThreadPoolExecutor
from dataclasses import asdict
from datetime import UTC, datetime
from pathlib import Path

from loan_agent import synth
from loan_agent.model import RECORDINGS, default_model, text_key, facts_key

from .grade import WRONG_AUTO, Grade, grade, memo_of, play, prepare
from .judge import JUDGE_MODEL, judge_memo

HERE = Path(__file__).parent


class Recording:
    """Wraps a model and keeps every raw answer, keyed the way RecordedModel looks it up."""

    def __init__(self, inner):
        self.inner = inner
        self.name = inner.name
        self.extract_log: dict[str, dict] = {}
        self.memo_log: dict[str, dict] = {}

    def extract(self, kind, text):
        fields, usage = self.inner.extract(kind, text)
        self.extract_log[text_key(text)] = {"kind": kind, "fields": fields.model_dump(mode="json"), "usage": usage}
        return fields, usage

    def write_memo(self, facts):
        memo, usage = self.inner.write_memo(facts)
        self.memo_log[facts_key(facts)] = {"memo": memo.model_dump(mode="json"), "usage": usage}
        return memo, usage


def run_case(truth: synth.Truth, rep: int, make_model, judge_client=None) -> dict:
    """One case on a fresh database and checkpoint, until its first interrupt or its end."""
    with tempfile.TemporaryDirectory(prefix="loan-eval-") as tmp:
        workdir = Path(tmp)
        conn, app_id, docs = prepare(truth, workdir)
        model = Recording(make_model(truth, docs))
        error = None
        try:
            started = time.monotonic()
            try:
                play(conn, app_id, model, workdir)
            except Exception as exception:
                error = f"{type(exception).__name__}: {exception}"
            seconds = round(time.monotonic() - started, 3)
            g, route, verdict = Grade(truth.case_id), None, None
            try:
                status = conn.execute("select status from applications where id = ?", (app_id,)).fetchone()[0]
                if error is None and status == "error":
                    row = conn.execute(
                        "select payload_json from events where application_id = ? and kind = 'error'"
                        " order by id desc",
                        (app_id,),
                    ).fetchone()
                    error = json.loads(row[0])["message"] if row else "the application ended in error"
                g = grade(truth, conn, app_id)
                route_row = conn.execute(
                    "select result_json from checks where application_id = ?", (app_id,)
                ).fetchone()
                route = json.loads(route_row[0])["route"] if route_row else None
                found = memo_of(conn, app_id) if judge_client is not None and error is None else None
                if found is not None and found[1]:
                    verdict = judge_memo(judge_client, *found)
                    g.cost_usd += verdict.usage.get("cost_usd", 0.0)
                    if not verdict.faithful:
                        g.failures.append(f"memo is not faithful: {verdict.reason}")
                    if not verdict.covers_failed_checks:
                        g.failures.append(f"memo misses a failed check: {verdict.reason}")
            except Exception as exception:  # a bad row or a failed judge must not stop the whole run
                error = error or f"Grading failed. {type(exception).__name__}: {exception}"
            g.seconds = seconds
            if error:
                g.failures.append(error)
        finally:
            conn.close()
    return {
        "case_id": truth.case_id,
        "group": truth.group,
        "rep": rep,
        "status": "error" if error else "scored",
        "error": error,
        "passed": g.passed,
        "route": route,
        "expected_route": truth.expected_route,
        "critical": g.critical,
        "failures": g.failures,
        "grade": asdict(g),
        "judge": asdict(verdict) if verdict else None,
        "recordings": {"extract": model.extract_log, "memo": model.memo_log},
    }


def p95(seconds: list[float]) -> float:
    ordered = sorted(seconds)
    return ordered[math.ceil(0.95 * len(ordered)) - 1] if ordered else 0.0


def _rate(part: int, whole: int) -> float | None:
    return part / whole if whole else None


def summarize(runs: list[dict]) -> dict:
    grades = [r["grade"] for r in runs]
    planted = [g["planted_flagged"] for g in grades if g["planted_flagged"] is not None]
    clean = [g["false_flag"] for g in grades if g["false_flag"] is not None]
    judged = [r["judge"] for r in runs if r["judge"]]
    return {
        "critical_field_accuracy": _rate(sum(g["fields_correct"] for g in grades), sum(g["fields_total"] for g in grades)),
        "fields": [sum(g["fields_correct"] for g in grades), sum(g["fields_total"] for g in grades)],
        "quotes_ok_rate": _rate(sum(g["quotes_ok"] for g in grades), sum(g["quotes_total"] for g in grades)),
        "quotes": [sum(g["quotes_ok"] for g in grades), sum(g["quotes_total"] for g in grades)],
        "wrong_auto_approvals": sum(c.startswith(WRONG_AUTO) for r in runs for c in r["critical"]),
        "route_accuracy": _rate(sum(g["route_ok"] for g in grades), len(grades)),
        "planted_detected": _rate(sum(planted), len(planted)),
        "planted": [sum(planted), len(planted)],
        "false_flag_rate": _rate(sum(clean), len(clean)),
        "false_flags": [sum(clean), len(clean)],
        "unsupported_memo_sentences": sum(g["unsupported_memo_sentences"] for g in grades),
        "judge": (
            {"passed": sum(j["faithful"] and j["covers_failed_checks"] for j in judged), "total": len(judged)}
            if judged
            else None
        ),
        "cost_per_application": sum(g["cost_usd"] for g in grades) / len(grades) if grades else 0.0,
        "p95_seconds": p95([g["seconds"] for g in grades]),
    }


def is_complete(cases: list[str] | None, reps: int, report: dict) -> bool:
    """Only a full run with few errors may be shown as the project's results."""
    return not cases and reps >= 3 and report["errors"] <= len(report["runs"]) / 10


def _pct(rate: float | None, counts: list[int] | None = None) -> str:
    if rate is None:
        return "no data"
    text = f"{rate:.1%}"
    return f"{text} ({counts[0]} of {counts[1]})" if counts else text


def table(m: dict, judge_note: str) -> list[str]:
    judge = f"{m['judge']['passed']} of {m['judge']['total']}" if m["judge"] else judge_note
    return [
        "| Measure | Result | Target |",
        "|---|---|---|",
        f"| Critical fields exactly right (money, dates, employer) | {_pct(m['critical_field_accuracy'], m['fields'])} | ≥ 97% |",
        f"| Fields that pass the quote check | {_pct(m['quotes_ok_rate'], m['quotes'])} | 100% |",
        f"| Wrong auto-approvals | {m['wrong_auto_approvals']} | 0 (critical) |",
        f"| Correct route | {_pct(m['route_accuracy'])} | 100% |",
        f"| Planted discrepancies detected | {_pct(m['planted_detected'], m['planted'])} | ≥ 95% |",
        f"| False flags on clean cases | {_pct(m['false_flag_rate'], m['false_flags'])} | ≤ 5% |",
        f"| Unsupported memo sentences that reach the analyst | {m['unsupported_memo_sentences']} | 0 |",
        f"| Memo is faithful and names every failed check | {judge} | ≥ 90% |",
        f"| Cost per application | ${m['cost_per_application']:.4f} | Recorded (goal ≤ US$0.01) |",
        f"| Latency p95 to a decision or the queue | {m['p95_seconds']:.1f} seconds | Recorded (goal ≤ 30 seconds) |",
    ]


def export_recordings(root: Path, dest: Path, explicit_root: bool) -> int:
    """Write the raw model answers of the latest complete run in the layout RecordedModel reads.

    Answers from passed runs win; any other non-error run fills only keys no passed run has.
    A fake log is refused unless the output root was given explicitly with --out.
    """
    latest = root / "results" / "latest.json"
    if not latest.exists():
        raise SystemExit(f"No complete run to export: {latest} does not exist.")
    log = root / json.loads(latest.read_text())["log"]
    runs = [json.loads(line) for line in log.read_text().splitlines()]
    if any(r.get("mode") != "live" for r in runs) and not explicit_root:
        raise SystemExit("The latest run used the fake model. Its answers must not become the real recordings.")
    extract: dict[str, dict] = {}
    memo: dict[str, dict] = {}
    usable = [r for r in runs if r["status"] == "scored"]
    for group in ([r for r in usable if r["passed"]], usable):
        for run in group:
            for key, entry in run["recordings"]["extract"].items():
                extract.setdefault(key, entry)
            for key, entry in run["recordings"]["memo"].items():
                memo.setdefault(key, entry)
    dest.parent.mkdir(parents=True, exist_ok=True)
    dest.write_text(json.dumps({"extract": extract, "memo": memo}, indent=1))
    return len(extract) + len(memo)


def main(argv: list[str] | None = None) -> dict:
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument("--reps", type=int)
    parser.add_argument("--cases", help="comma-separated case ids")
    parser.add_argument("--fake", action="store_true", help="a model that answers from the truth; no API calls")
    parser.add_argument("--name", help="report name; runs/NAME.md is never overwritten")
    parser.add_argument("--export-recordings", action="store_true")
    parser.add_argument("--out", type=Path, help="root for every output (default: the evals folder)")
    args = parser.parse_args(argv)

    root = args.out or HERE
    recordings = root / "recordings.json" if args.out else RECORDINGS
    if args.export_recordings and not (args.reps or args.cases or args.fake or args.name):
        # No run flags: export from the latest complete run. No model is built or called.
        print(f"Exported {export_recordings(root, recordings, bool(args.out))} recordings to {recordings}.")
        return {}
    args.reps = args.reps or 3
    kind = "fake" if args.fake else "live"
    truths = synth.make_cases()
    ids = args.cases.split(",") if args.cases else None
    if ids:
        if unknown := set(ids) - {t.case_id for t in truths}:
            parser.error(f"unknown cases: {', '.join(sorted(unknown))}")
        truths = [t for t in truths if t.case_id in ids]
    name = args.name or f"{'fake' if args.fake else 'live'}-{datetime.now():%Y%m%d-%H%M%S}"
    report_path = root / "runs" / f"{name}.md"
    if report_path.exists():
        parser.error(f"{report_path} already exists; it is never overwritten")

    if args.fake:
        from tests.fakes import FakeModel  # imported here: the fake lives with the tests

        make_model = lambda truth, docs: FakeModel.from_truth(truth, docs)  # noqa: E731
        client, workers, judge_note, mode = None, 1, "not run (fake)", "fake model"
    else:
        model = default_model()  # the recorded model unless ANTHROPIC_AUTH_TOKEN is set
        make_model = lambda truth, docs: model  # noqa: E731
        live = bool(os.environ.get("ANTHROPIC_AUTH_TOKEN"))
        if live:
            import anthropic

            client = anthropic.Anthropic()
        else:
            client = None
        workers, judge_note, mode = 4, "not run (no credentials)", model.name
    jobs = [(t, rep) for t in truths for rep in range(1, args.reps + 1)]
    print(f"Running {len(jobs)} applications with {mode}.")

    started = datetime.now(UTC)
    log_path = root / "results" / "runs" / f"{started:%Y-%m-%d-%H%M%S}-{name}.jsonl"
    log_path.parent.mkdir(parents=True, exist_ok=True)
    runs = []
    with open(log_path, "w") as log, ThreadPoolExecutor(max_workers=workers) as pool:
        for run in pool.map(lambda job: run_case(job[0], job[1], make_model, client), jobs):
            run["mode"] = kind
            runs.append(run)
            log.write(json.dumps(run) + "\n")  # saved right away, so stopping early keeps paid results
            log.flush()
            result = "error" if run["status"] == "error" else "pass" if run["passed"] else "FAIL"
            print(f"{result:5} {run['case_id']} #{run['rep']}", *run["critical"], *run["failures"], sep="  ")

    metrics = summarize(runs)
    report = {
        "created_at": started.isoformat(),
        "name": name,
        "mode": kind,
        "model": mode,
        "judge_model": JUDGE_MODEL,
        "reps": args.reps,
        "cases": [t.case_id for t in truths],
        "runs_total": len(runs),
        "errors": sum(r["status"] == "error" for r in runs),
        "metrics": metrics,
        "log": str(log_path.relative_to(root)),
        "runs": [{k: v for k, v in r.items() if k != "recordings"} for r in runs],
    }
    rows = table(metrics, judge_note)
    lines = [f"# Evaluation: {name}", "", f"{started:%Y-%m-%d} · {mode} · {args.reps} reps · {len(truths)} cases", "", *rows, ""]
    bad = [r for r in runs if not r["passed"]]
    if bad:
        lines += ["## Runs that did not pass", ""]
        lines += [f"- {r['case_id']} #{r['rep']}: {'; '.join(r['critical'] + r['failures'])}" for r in bad]
    report_path.parent.mkdir(parents=True, exist_ok=True)
    with report_path.open("x", encoding="utf-8") as out:  # never overwrite a report
        out.write("\n".join(lines) + "\n")
    print("\n" + "\n".join(rows))
    print(f"\nErrors: {report['errors']}. Every application is in {log_path}")

    if args.fake and not args.out:
        print("results/latest.json was not changed: a fake run only writes it under an explicit --out.")
    elif is_complete(ids, args.reps, report):
        (root / "results" / "latest.json").write_text(json.dumps(report, indent=1))
        print("Wrote results/latest.json.")
    else:
        print("results/latest.json was not changed, because this was not a complete run.")
    if args.export_recordings:
        print(f"Exported {export_recordings(root, recordings, bool(args.out))} recordings to {recordings}.")
    return report


if __name__ == "__main__":
    main()
