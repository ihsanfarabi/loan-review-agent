"""Check the grading model before trusting it. This uses paid API calls.

uv run python -m evals.check_judge

It must label all ten memos in judge_cases.yaml correctly: five good ones accepted, five bad ones rejected.
"""

from pathlib import Path

import yaml

from loan_agent.model import explain_error

from .judge import judge_memo, live_judge

CASES = Path(__file__).parent / "judge_cases.yaml"


def load_judge_cases() -> list[dict]:
    return yaml.safe_load(CASES.read_text(encoding="utf-8"))


def check_judge(client, model: str | None = None) -> bool:
    ok = True
    for case in load_judge_cases():
        verdict = judge_memo(client, case["facts"], case["sentences"], **({"model": model} if model else {}))
        accepted = verdict.faithful and verdict.covers_failed_checks
        correct = accepted == (case["label"] == "good")
        ok &= correct
        print(f"{'ok  ' if correct else 'FAIL'} {case['id']} ({case['label']}): {verdict.reason}")
    return ok


if __name__ == "__main__":
    judge = live_judge()
    if judge is None:
        raise SystemExit("No credentials. Set OPENCODE_API_KEY, or ANTHROPIC_AUTH_TOKEN with ANTHROPIC_BASE_URL at openrouter.ai.")
    try:
        raise SystemExit(0 if check_judge(*judge) else 1)
    except Exception as error:
        raise SystemExit(explain_error(error) or f"{type(error).__name__}: {error}")
