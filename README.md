# Loan Review Agent

A loan-review workflow for synthetic Indonesian KTA applications. A KTA is an unsecured loan for employees. Loans are Rp5–50 million over 6–36 months, from a fictional lender. An applicant uploads three payslips and a bank statement. The workflow reads them, checks them against a credit policy, and either approves a clean small loan or sends the case to an analyst.

This is a workflow, not a free agent. The model is used at two points only: reading the documents, and writing the memo for the analyst. Python does every calculation, every check and every routing decision. The system never declines an application. Only an analyst can.

![A clean small application is approved and paid out automatically. A second application, with an installment hidden in the bank statement, goes to the analyst queue with the installment line quoted. The server is restarted, the analyst approves, and the loan is disbursed.](docs/demo.gif)

The demo runs on recorded model answers, so it needs no API key.

## How it works

```mermaid
flowchart LR
    I[ingest] --> E[extract] --> C[check]
    C -->|documents missing| D[await_documents]
    D --> I
    C -->|all checks pass,<br>loan up to Rp10 million| A[auto_approve]
    C -->|a check failed| M[write_memo] --> W[await_analyst]
    W --> F[after_decision]
    A --> F
    F -->|approved| P[disburse]
    F -->|declined| X[end]
    F -.->|no decision yet| W
    P --> X
```

- **The model never calculates.** It reads fields out of the documents. Python computes the installment, the debt-to-income ratio and every other number.
- **Every extracted field carries a quote.** Python checks that the quote is in the document and that it contains the value. A field that fails this check is not used. The check cannot notice a line the model left out entirely, so it is not complete on its own (see Known limits).
- **The system never declines.** A case that fails a check goes to the analyst queue with the reasons.

The credit rules are in [`loan_agent/policy.md`](loan_agent/policy.md):

- Interest is 18% per year, with equal monthly installments.
- Three payslips for three consecutive months are needed, with a bank statement that covers all three. The latest payslip must be from one of the two months before the application date.
- The employer must be the same on the form, the payslips and the salary transfers.
- Average payslip net pay and average salary transfers may differ by at most 5%.
- The employee must have worked there at least 12 months.
- Total monthly installments, including the new one, may be at most 35% of verified income. Verified income is the smaller of the two averages. Installments are the larger of the declared amount and the amount found in the bank statement.
- The loan may be at most 10 times verified income.
- All checks pass and the loan is at most Rp10 million: auto-approve. Anything else: analyst.
- Missing, stale or unreadable documents: the applicant is asked to upload again.

## Why resume matters

An application can wait days for an analyst, and the server can stop at any time. The graph state is saved in SQLite. After a restart, the workflow continues where it stopped. These tests in [`tests/test_graph.py`](tests/test_graph.py) check that.

| Crash point | Checked after the restart |
| --- | --- |
| Each of the four fault points: after extraction rows are saved, after the check result is saved, after the auto-approval is recorded, after the disbursement is saved (`FAULT_POINTS`) | The loan is disbursed once. Every document is extracted once in total. Except for the first point, the restart makes no model call. |
| After an analyst decision is saved, before the graph resumes | The loan is disbursed once. The restart makes no model call. |
| After a missing payslip is uploaded, before the graph resumes | The loan is disbursed once. The restart reads only the new payslip (1 model call). |
| The process is killed with `os._exit` right after the disbursement is saved (slow test, real subprocess) | There is still one disbursement. No model call. The application is finished. |

Two more tests cover the analyst. A declined decision resumes to the end with no disbursement. An application waiting for the analyst is still waiting after the database is reopened, and can then be approved and disbursed once.

A double click is also safe. The web API refuses a second request for the same application with a 409 while the first is running. The decision is written with a compare-and-set before the graph resumes, so only one decision is recorded. The second one gets a 409 and does not change anything. The tests are in [`tests/test_web.py`](tests/test_web.py).

## Case study: the memo that explained the wrong check

In the first paid run, 8 of 9 memos for income mismatches named the right check and then explained it wrongly. The memo writer had never been shown what the check means. The judge had. After one shared policy text was given to both, 57 of 57 memos passed. [Read the case study](docs/case-study.md).

## Evaluation

The workflow was run on 32 synthetic applications, 3 times each (96 runs).

| Measure | Result | Target |
| --- | --- | --- |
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

- **Models.** `deepseek/deepseek-v4.1-flash-1017` reads the documents and writes the memo. `qwen/qwen3.8-flash` is the judge. Both are called through OpenRouter Chat Completions with a strict JSON schema.
- **Who graded what.** Python grades the fields, the routes, the checks, the final database state and whether each memo sentence is supported by the facts. The judge grades only whether a memo is faithful and names every failed check. The judge was first tested on 10 memos labelled by hand ([`evals/check_judge.py`](evals/check_judge.py)). It reached 10 of 10 after three prompt revisions on the same 10 memos (5/10, 8/10, then 10/10).
- **Cost.** Cost per application includes the judge's cost.
- **The demo hides the model's mistakes.** The recorded answers come from passed runs, so the demo does not show the model's mistakes.
- **Reports.** [baseline-2](evals/runs/baseline-2.md) is the run in the table. [baseline](evals/runs/baseline.md) is the first run. It stopped halfway when the account ran out of credit. [Saved results](evals/results/latest.json).

## Known limits

- **Four targets were missed in baseline-2.** Route: 97.9% against 100%. False flags: 5.6% against ≤ 5%. Quote check: 99.8% against 100%. p95 latency: 60.2 seconds against a 30 second goal. The three failing runs each happened in 1 of 3 repetitions. All three went to the analyst, and none was auto-approved. The plan was to record misses and not tune on the test set, so they are left as they are. The three failures are listed in [baseline-2](evals/runs/baseline-2.md). In `hidden_installment-2 #1` the statement period was not extracted, so DSR showed as passed. This is fixed now: DSR fails when the statement period is unknown.
- **Fixes made after baseline-2.** The table above was measured before all of these fixes.
  - The memo filter dropped some true sentences. While recording the demo, a sentence like "Rp30.000.000 for a 24-month tenor" was dropped, because the filter did not accept "24-month". This hit 23 of 233 memo sentences in baseline-2. Nothing false reached the analyst, but the analyst lost true lines. It is fixed in [`loan_agent/memo.py`](loan_agent/memo.py).
  - A statement line with an empty or cut-short description passed the quote check. The rules count a debit only by its description, so a hidden installment could be ignored. Such a line now fails, and so does a quote that spans two rows of the statement.
  - When the statement period was not extracted, DSR showed as passed. It now fails.
  - Two different payslips for the same month: the later one was used and the other was dropped without a trace. The case now goes to the analyst. A re-upload of the same payslip is still fine.
  - If the job after an approval failed, the application stayed approved with no payout and nothing to see. It now shows an error, and Retry finishes the payout once.
- **Missing lines.** Extraction can leave a line out entirely, such as a hidden installment. Quotes cannot catch that. Only the installments declared on the form and the analyst can.
- **Only ANGSURAN, CICILAN and KREDIT count as installment words.** Real statements also use words like PINJAMAN, PAYLATER and LEASING.
- **The memo filter checks numbers and dates, not names.**
- **Document text reaches the memo writer.** Employer names and statement line descriptions are passed to the memo writer. A sentence without numbers always passes the filter, so injected text could still sway the analyst. The decision stays human.
- **The quote check shows where a value came from, not that it is the right field.** In one run the model read the employee's name ("Nama Karyawan") as the employer. The quote was real, so only the cross-document employer check caught it.
- **The data is synthetic.** [`loan_agent/synth.py`](loan_agent/synth.py) makes two payslip templates and two bank statement templates. Real documents vary much more.
- **Scanned PDFs are not read.** There is no OCR. A PDF with too little text is treated as unreadable, and the applicant is asked to upload again.
- **The analyst page has no login.**
- **A second provider (OpenCode Go) is implemented and tested offline.** It has not been run live.

## Run it yourself

Install [uv](https://docs.astral.sh/uv/). Start the app, then open [localhost:8000](http://localhost:8000). With no key, it answers from recorded model answers, so only the built-in demo applications work.

```bash
uv run uvicorn loan_agent.web:create_app --factory
```

Data is saved in `data/`, or in the folder named by `LOAN_DATA_DIR`.

**Live mode with OpenRouter.** Put these in a local `.env` file. The key is used only when the host of the base URL is `openrouter.ai`. Live use costs API credit.

```dotenv
ANTHROPIC_AUTH_TOKEN=your-openrouter-key
ANTHROPIC_BASE_URL=https://openrouter.ai/api
```

```bash
uv run --env-file .env uvicorn loan_agent.web:create_app --factory
```

If `OPENCODE_API_KEY` is set, it takes precedence. Documents then go to opencode.ai instead of OpenRouter.

**Run the tests.** They use a scripted model and need no key.

```bash
uv run pytest -q
```

**Run the evaluation.** The first command is free and uses a model that answers from the true values. The second calls the live models and costs money. `NAME` is the report name. A report is never overwritten.

```bash
uv run python -m evals.run --fake --reps 1 --out /tmp/loan-eval
uv run --env-file .env python -m evals.run --name NAME
```

**Make the synthetic applications.** This writes the PDFs and `truth.yaml` to `evals/data`, or to the folder after `--out`.

```bash
uv run python -m loan_agent.synth
```
