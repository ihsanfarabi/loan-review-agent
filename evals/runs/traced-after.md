# Evaluation: traced-after

2026-12-07 · deepseek/deepseek-v4.1-flash-1017 · 3 reps · 32 cases

| Measure | Result | Target |
|---|---|---|
| Critical fields exactly right (money, dates, employer) | 99.8% (1602 of 1605) | ≥ 97% |
| Fields that pass the quote check | 99.9% (2070 of 2073) | 100% |
| Wrong auto-approvals | 0 | 0 (critical) |
| Correct route | 100.0% | 100% |
| Planted discrepancies detected | 100.0% (60 of 60) | ≥ 95% |
| False flags on clean cases | 0.0% (0 of 36) | ≤ 5% |
| Unsupported memo sentences that reach the analyst | 0 | 0 |
| Memo is faithful and names every failed check | 54 of 54 | ≥ 90% |
| Cost per application | $0.0037 | Recorded (goal ≤ US$0.01) |
| Latency p95 to a decision or the queue | 53.4 seconds | Recorded (goal ≤ 30 seconds) |

## Where the time goes

Seconds per stage, over the runs that reached it, with 4 application(s) running at a time.
Output tokens are the mean per model task and include reasoning tokens.

| Stage | Count | p50 | p95 | Output tokens |
|---|---|---|---|---|
| ingest | 96 | 0.0 s | 0.0 s |  |
| extract | 96 | 13.3 s | 53.4 s |  |
| one extract call | 372 | 4.3 s | 26.7 s | 1398 |
| check | 96 | 0.0 s | 0.0 s |  |
| write_memo | 57 | 4.3 s | 11.2 s | 708 |
| total | 96 | 16.4 s | 53.4 s |  |

## Runs that did not pass

- clean_large-1 #2: Grading failed. JudgeError: The grading model stopped early (length).
- clean_large-2 #2: Grading failed. JudgeError: The grading model stopped early (length).
- income_mismatch-2 #2: payslip:3:hire_date: expected '2023-05-12', got None
- employer_mismatch-2 #2: statement:1:period_start: expected '2026-08-01', got None; statement:1:period_end: expected '2026-10-31', got None
