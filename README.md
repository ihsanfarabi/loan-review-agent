# Loan Review Agent

A loan-review workflow for synthetic Indonesian KTA applications. A KTA is an unsecured loan for employees. Loans are Rp5–50 million over 6–36 months, from a fictional lender. An applicant uploads three payslips and a bank statement. The workflow reads them, checks them against a credit policy, and either approves a clean small loan or sends the case to an analyst.

This is a workflow, not a free agent. The model is used at two points only: reading the documents, and writing the memo for the analyst. Python does every calculation, every check and every routing decision. The system never declines an application. Only an analyst can.

![A clean small application is approved and paid out automatically. A second application, with an installment hidden in the bank statement, goes to the analyst queue with the installment line quoted. The server is restarted, the analyst approves, and the loan is disbursed.](docs/demo.gif)

[Try the live demo](https://loan-review-agent.whitecoast-2986f0bb.southeastasia.azurecontainerapps.io/). Choose **Hidden installment** to send a synthetic case to an analyst, or **Clean, up to Rp10 million** to see an automatic payout. See the [demo limits](#demo-limits).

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

## Case study: where the 60 seconds went

The first full run took 60.2 seconds at p95 against a 30 second goal. Before changing anything, every step was traced with OpenTelemetry: one span per graph node, per model task and per HTTP call to the model, with token counts and cost but never document text or names. The evaluation now keeps those spans and writes a "Where the time goes" table into each report.

The traced run of the old code ([traced-before](evals/runs/traced-before.md)) showed where the time went:

| Stage | p50 | p95 | Output tokens per call |
| --- | --- | --- | --- |
| extract (4 documents, one after another) | 28.5 s | 65.4 s | |
| one extract call | 4.6 s | 27.0 s | 1454 |
| write_memo | 4.0 s | 12.2 s | 718 |
| everything else | under 0.1 s | under 0.1 s | |
| total | 32.1 s | 69.2 s | |

Extraction was nearly all of it, and it called the model for each document in turn. The documents do not depend on each other, so they are now read at the same time, up to four at once ([`loan_agent/graph.py`](loan_agent/graph.py)). The worker threads only call the model. Every answer is then saved in one transaction, in document order, so a crash and resume still never pays twice for an answer it already stored. If one document fails, the answers for the others are kept, and Retry reads only the one that is missing.

The same evaluation on the new code ([traced-after](evals/runs/traced-after.md)):

| Stage | Before p50 | After p50 | Before p95 | After p95 |
| --- | --- | --- | --- | --- |
| extract | 28.5 s | 13.3 s | 65.4 s | 53.4 s |
| one extract call | 4.6 s | 4.3 s | 27.0 s | 26.7 s |
| write_memo | 4.0 s | 4.3 s | 12.2 s | 11.2 s |
| total | 32.1 s | **16.4 s** | 69.2 s | **53.4 s** |

The typical application is now twice as fast. The p95 is still well above 30 seconds, and the trace shows why: extraction now takes as long as its slowest call, and 1 call in 20 takes more than 27 seconds. Those calls spend about 1,400 output tokens, mostly the model's reasoning. Running in parallel cannot remove that. Cutting it means a shorter reasoning budget, a second request when one runs long, or a faster model. Each changes cost or answers, so each needs its own evaluation run. Accuracy did not drop: every measure in the table below is the same or better.

## Evaluation

The workflow was run on 32 synthetic applications, 3 times each (96 runs).

| Measure | Result | Target |
| --- | --- | --- |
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

- **Models.** `deepseek/deepseek-v4.1-flash-1017` reads the documents and writes the memo. `qwen/qwen3.8-flash` is the judge. Both are called through OpenRouter Chat Completions with a strict JSON schema.
- **Who graded what.** Python grades the fields, the routes, the checks, the final database state and whether each memo sentence is supported by the facts. The judge grades only whether a memo is faithful and names every failed check. The judge was first tested on 10 memos labelled by hand ([`evals/check_judge.py`](evals/check_judge.py)). It reached 10 of 10 after three prompt revisions on the same 10 memos (5/10, 8/10, then 10/10).
- **Cost.** Cost per application includes the judge's cost.
- **The demo hides the model's mistakes.** The recorded answers come from passed runs, so the demo does not show the model's mistakes.
- **Reports.** [traced-after](evals/runs/traced-after.md) is the run in the table, on the current code. [traced-before](evals/runs/traced-before.md) is the same code before parallel extraction. [baseline-2](evals/runs/baseline-2.md) is the earlier run, before the fixes listed under Known limits. [baseline](evals/runs/baseline.md) is the first run. It stopped halfway when the account ran out of credit. [Saved results](evals/results/latest.json).

## Known limits

- **Two targets are still missed in traced-after.** Quote check: 99.9% against 100%. p95 latency: 53.4 seconds against a 30 second goal (see [where the 60 seconds went](#case-study-where-the-60-seconds-went)). Two runs left a field empty and went to the analyst; none was auto-approved. Two memos were not graded because the judge stopped early, so the memo measure counts 54. The plan was to record misses and not tune on the test set, so they are left as they are. They are listed in [traced-after](evals/runs/traced-after.md).
- **Latency differs between runs of the same code.** baseline-2 measured 60.2 seconds at p95 and traced-before 69.2 seconds, with only small changes between them. Most of the time is spent waiting for the model provider, so compare runs by stage, not by one number.
- **A crash while documents are being read can pay for up to four answers again.** Answers are stored only after all four calls return. Before, at most one answer in flight was lost.
- **Fixes made after baseline-2.** baseline-2 failed four targets: route 97.9%, false flags 5.6%, quote check 99.8% and p95 latency 60.2 seconds. The fixes below came after it, and the table above was measured with all of them.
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

## Run it yourself

Install [uv](https://docs.astral.sh/uv/). Start the app, then open [localhost:8000](http://localhost:8000). With no key, it answers from recorded model answers, so only the built-in demo applications work.

```bash
uv run uvicorn loan_agent.web:create_app --factory
```

Data is saved in `data/`, or in the folder named by `LOAN_DATA_DIR`.

**Live mode with OpenRouter.** Put this in a local `.env` file. Live use costs API credit.

```dotenv
OPENROUTER_API_KEY=your-openrouter-key
```

```bash
uv run --env-file .env uvicorn loan_agent.web:create_app --factory
```

**Run it in Docker and see the traces.** This starts the app with recorded answers and a [Jaeger](https://www.jaegertracing.io/) UI. Open [localhost:8000](http://localhost:8000), run a demo application, then open [localhost:16686](http://localhost:16686) and pick the service `loan-review-agent`.

```bash
docker compose up --build
```

One trace covers one request: the API call, the job it starts, each graph node, and each model task with its token counts and cost. Spans carry ids, document kinds, token counts, costs and timings, never document text or names. Outside Docker, set `OTEL_EXPORTER_OTLP_ENDPOINT` to send spans to any OpenTelemetry collector. Without it, no spans are sent.

**Deploy the demo to Azure.** The same image runs on Azure Container Apps, with 0.25 CPU and 0.5 GiB, and it scales to zero when no one uses it. Set `LOAN_PUBLIC_DEMO=1` to serve only built-in synthetic applicants with recorded answers. This mode uses its own data directory and omits both document upload endpoints.

```bash
az containerapp up --name loan-review-agent --resource-group loan-review-demo --location southeastasia --environment loan-review-env --source . --ingress external --target-port 8000 --env-vars LOAN_PUBLIC_DEMO=1
az containerapp update --name loan-review-agent --resource-group loan-review-demo --cpu 0.25 --memory 0.5Gi --min-replicas 0 --max-replicas 1
```

`--source .` builds the image in Azure Container Registry. Only the files that `.dockerignore` lets through are sent.

<a id="demo-limits"></a>

Limits of such a demo:

- The SQLite database lives on the container's disk. It is wiped whenever the app scales to zero or is redeployed.
- The analyst page has no login, so anyone with the link can approve or decline demo applications.
- Only built-in synthetic cases can be submitted. A case with missing documents shows what the applicant would need to supply.
- Traces are not exported on Azure.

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
