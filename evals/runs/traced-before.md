# Evaluation: traced-before

2026-12-07 · deepseek/deepseek-v4.1-flash-1017 · 3 reps · 32 cases

| Measure | Result | Target |
|---|---|---|
| Critical fields exactly right (money, dates, employer) | 99.8% (1601 of 1605) | ≥ 97% |
| Fields that pass the quote check | 99.8% (2068 of 2073) | 100% |
| Wrong auto-approvals | 0 | 0 (critical) |
| Correct route | 100.0% | 100% |
| Planted discrepancies detected | 100.0% (60 of 60) | ≥ 95% |
| False flags on clean cases | 0.0% (0 of 36) | ≤ 5% |
| Unsupported memo sentences that reach the analyst | 0 | 0 |
| Memo is faithful and names every failed check | 54 of 56 | ≥ 90% |
| Cost per application | $0.0040 | Recorded (goal ≤ US$0.01) |
| Latency p95 to a decision or the queue | 69.2 seconds | Recorded (goal ≤ 30 seconds) |

## Where the time goes

Seconds per stage, over the runs that reached it, with 4 application(s) running at a time.
Output tokens are the mean per model task and include reasoning tokens.

| Stage | Count | p50 | p95 | Output tokens |
|---|---|---|---|---|
| ingest | 96 | 0.0 s | 0.0 s |  |
| extract | 96 | 28.5 s | 65.4 s |  |
| one extract call | 372 | 4.6 s | 27.0 s | 1454 |
| check | 96 | 0.0 s | 0.0 s |  |
| write_memo | 57 | 4.0 s | 12.2 s | 718 |
| total | 96 | 32.1 s | 69.2 s |  |

## Runs that did not pass

- clean_large-2 #3: memo is not faithful: The memo is not faithful because the Rp28,000,000 loan exceeds the Rp10,000,000 auto-approve limit, so a policy check fails even though the failed_checks list is empty and therefore vacuously covered.
- two_payslips-2 #3: statement:1:period_start: expected '2026-08-01', got None; statement:1:period_end: expected '2026-10-31', got None
- short_tenure-1 #2: payslip:1:employer: expected 'PT Mitra Boga Sejahtera', got None
- dsr_declared-2 #2: memo is not faithful: faithful=false and covers_failed_checks=true because the memo correctly names and explains the DSR failure, but it is not faithful since it claims all other checks passed even though the facts do not establish the outcomes for employer match, income match, tenure, or document checks.
- image_only-1 #3: payslip:3:period: expected '2026-10', got '2024-11'
