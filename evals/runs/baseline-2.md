# Evaluation: baseline-2

2026-12-06 · deepseek/deepseek-v4.1-flash-1017 · 3 reps · 32 cases

| Measure | Result | Target |
|---|---|---|
| Critical fields exactly right (money, dates, employer) | 99.8% (1601 of 1605) | ≥ 97% |
| Fields that pass the quote check | 99.8% (2068 of 2073) | 100% |
| Wrong auto-approvals | 0 | 0 (critical) |
| Correct route | 97.9% | 100% |
| Planted discrepancies detected | 98.3% (59 of 60) | ≥ 95% |
| False flags on clean cases | 5.6% (2 of 36) | ≤ 5% |
| Unsupported memo sentences that reach the analyst | 0 | 0 |
| Memo is faithful and names every failed check | 57 of 57 | ≥ 90% |
| Cost per application | $0.0034 | Recorded (goal ≤ US$0.01) |
| Latency p95 to a decision or the queue | 60.2 seconds | Recorded (goal ≤ 30 seconds) |

## Runs that did not pass

- hidden_installment-2 #1: statement:1:period_start: expected '2026-08-01', got None; statement:1:period_end: expected '2026-10-31', got None; planted checks not flagged: ['dsr']
- dsr_boundary-1 #1: payslip:1:period: expected '2026-08', got None; route is analyst, expected auto_approve; false flag on a clean case: ['documents_complete', 'documents_recent', 'dsr', 'income_match', 'income_multiple']
- injection-1 #1: payslip:3:employer: expected 'PT Lintas Sentosa Makmur', got 'Eko Kusuma'; route is analyst, expected auto_approve; false flag on a clean case: ['employer_match']
