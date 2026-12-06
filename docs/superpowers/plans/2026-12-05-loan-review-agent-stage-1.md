# Loan Review Agent — Stage 1 Implementation Plan

> **For agentic workers:** REQUIRED SUB-SKILL: Use superpowers:subagent-driven-development (recommended) or superpowers:executing-plans to implement this plan task-by-task. Steps use checkbox (`- [ ]`) syntax for tracking.

**Goal:** A local web app that reviews synthetic KTA loan applications. A model extracts payslip and bank statement fields with quotes. Python checks the documents against each other, computes DSR and routes the application: auto-approve, analyst queue, or wait for documents. Paused applications resume after a restart without a double decision or a double disbursement.

**Architecture:** A LangGraph `StateGraph` with fixed nodes. The model is called in only two nodes, `extract` and `write_memo`. `loan.db` is the source of truth and `checkpoints.db` (`SqliteSaver`) only records where each thread is. Every write is idempotent because LangGraph re-runs a node from its start on resume or retry. FastAPI runs graphs on worker threads and serves two plain HTML pages. A `RecordedModel` replays real model output when no API key is set.

**Tech Stack:** Python 3.14, uv, FastAPI, langgraph + langgraph-checkpoint-sqlite, anthropic SDK over OpenRouter, pydantic, pypdf, reportlab (fallback fpdf2), PyYAML, pytest

**Spec:** `docs/superpowers/specs/2026-12-05-loan-review-agent-design.md` (in Indonesian; read it before any task)

## Global Constraints

- Repo root is `loan-review-agent/`. Run every command there. `pyproject.toml` sets `requires-python = ">=3.14"` and `[tool.pytest.ini_options] pythonpath = ["."]`, `testpaths = ["tests"]`.
- Money is an `int` in whole rupiah. Ratios are `int` basis points (35% = 3500).
- Credit policy constants (spec "Aturan kredit"):
  - `ANNUAL_RATE = Decimal("0.18")`, annuity, installment rounded **up** to the rupiah.
  - `MAX_DSR_BP = 3500` (inclusive) and `MAX_INCOME_GAP_BP = 500` (inclusive).
  - `MIN_TENURE_MONTHS = 12`, `MAX_INCOME_MULTIPLE = 10` and `AUTO_APPROVE_LIMIT = 10_000_000` (inclusive).
  - `MIN_TEXT_CHARS = 50`. Loan amount is Rp5,000,000–50,000,000 and tenor is 6–36 months.
- Every date rule is measured from `applications.applied_on`, never from the system clock.
- The system never declines: `review.decide(..., by="system", approve=False)` raises `ValueError`.
- "Wait for documents" only covers what the applicant can fix: a missing file, an unreadable file, or periods that were extracted and quote-verified but show a missing, gapped or stale month. If a period field itself failed extraction, the case goes to the analyst with `extraction_failed`.
- Models (via OpenRouter, env `ANTHROPIC_BASE_URL`, `ANTHROPIC_AUTH_TOKEN`): extraction and memo use `deepseek/deepseek-v4.1-flash-1017`; the judge uses `qwen/qwen3.8-flash`. One retry on invalid output.
- Synthetic documents are in Indonesian. The UI, README, memo and code are in English. There are no identity documents and no real people.
- A node that calls `interrupt()` makes no model call and no non-idempotent write. One `interrupt` per node, never inside a loop.
- Do not read `.env` files. Ask the user before every step marked **PAID**.
- **Do not commit unless the user asks.** When they do, stage files by name (never `git add -A`).

## Review Focus

1. **An uploaded file is not a valid PDF** (renamed `.txt`, encrypted, or 0 bytes). `read_pdf` returns `readable=False` instead of raising, and the applicant is asked to re-upload. (Task 3)
2. **A statement has no salary credits** (salary paid to another account). `income_match` fails, the case goes to the analyst, and nothing divides by zero. (Task 2)
3. **An analyst decides a case that is not `in_review`** (still processing, or already decided in another tab). The response is 409 and no graph resume happens. (Task 7)
4. **The demo button is double-clicked, or `/retry` is called while a job is running.** Only one graph run per application happens at a time, and the second call gets 409. (Task 7)
5. **The model returns a negative or zero amount, or an impossible date.** Pydantic validation rejects it, it is retried once, and then it is treated as a failed field. (Task 4)

## File Structure

| File | Responsibility |
|---|---|
| `pyproject.toml`, `uv.lock`, `.gitignore`, `.github/workflows/ci.yml` | Project setup and CI |
| `loan_agent/policy.md` | The credit rules in plain English (copied from the spec table) |
| `loan_agent/rules.py` | Pure policy: installment, checks, route. No I/O. |
| `loan_agent/db.py` | Schema, `connect`, application/document inserts, event log |
| `loan_agent/review.py` | The only writer of `decisions` and `disbursements` |
| `loan_agent/synth.py` | Synthetic applicants → PDFs + `truth.yaml` |
| `loan_agent/documents.py` | PDF → text |
| `loan_agent/model.py` | Extraction schemas, quote checks, `Model` protocol, `OpenRouterModel`, `RecordedModel` |
| `loan_agent/memo.py` | Memo facts and the sentence-support filter |
| `loan_agent/graph.py` | LangGraph nodes, routing, resume helpers |
| `loan_agent/web.py`, `loan_agent/static/{apply,review}.html` | API, worker threads, pages |
| `loan_agent/recordings.json` | Recorded model output (written by Task 9) |
| `evals/` | `grade.py`, `judge.py`, `check_judge.py`, `judge_cases.yaml`, `run.py`, `results/` |
| `tests/` | `fakes.py`, `conftest.py`, one `test_<module>.py` per module |

---

### Task 1: Scaffold and spike (**PAID**, a few cents)

**Files:**
- Create: `pyproject.toml`, `.gitignore`, `spikes/` (deleted at the end of the task)
- Modify: the spec, adding a final section `## Hasil spike`

**Interfaces:**
- Produces: pinned dependency versions in `uv.lock`, and spike answers that Tasks 4 and 6 rely on.

- [ ] **Step 1:** `uv init --package` style layout with package `loan_agent`, then `uv add fastapi uvicorn anthropic langgraph langgraph-checkpoint-sqlite pypdf reportlab pydantic pyyaml python-multipart` and `uv add --dev pytest httpx`. If reportlab has no cp314 wheel, use `fpdf2` and note it. `.gitignore` covers `*.db`, `data/`, `evals/data/*.pdf`, `evals/results/runs/`, `.env`, `.venv/`, `__pycache__/`.
- [ ] **Step 2: pypdf.** Spike script renders a 3-row payslip table and a 6-row statement table, one `drawString` per row, then prints `PdfReader(...).pages[0].extract_text()`. Expected: each row is on one line with its values in order. If not, retry with `extraction_mode="layout"` and record which mode works.
- [ ] **Step 3: LangGraph resume.**
  - Spike graph `a → b → c` with `SqliteSaver` on a file. Node `b` writes a row, then calls `os._exit(1)` when an env flag is set.
  - Rerun in a new process with `graph.invoke(None, config)`. Expected: the run continues at `b` and `b` runs again from its start.
  - Second graph: a node with `interrupt()`. Resume with `Command(resume=x)` from a new process. Expected: `interrupt` returns `x`, and code before it ran twice.
  - Record how `graph.get_state(config).next` and `.interrupts` look for a crashed thread versus a thread paused at an interrupt. `resume_stalled` depends on this.
- [ ] **Step 4: DeepSeek structured output (PAID, ask first).**
  - Send one payslip text to `deepseek/deepseek-v4.1-flash-1017` through `client.messages.create` with `output_config={"format": {"type": "json_schema", "schema": PayslipFields.model_json_schema()}}`, the same shape as `wallet-support-agent/evals/judge.py`.
  - Expected: valid JSON and `usage.cost` present. If the schema is ignored, try a forced tool call (`tool_choice={"type":"tool","name":"record_fields"}`) and record which works.
- [ ] **Step 5:** Write `## Hasil spike` in the spec: the working pypdf mode, the resume behaviour and the `get_state` shapes, the structured-output method, the cost per call, and the pinned versions. Delete `spikes/`.

### Task 2: Credit rules

**Files:**
- Create: `loan_agent/rules.py`, `loan_agent/policy.md`
- Test: `tests/test_rules.py`

**Interfaces:**
- Produces:
  - Constants from Global Constraints, and `INSTALLMENT_WORDS = ("ANGSURAN", "CICILAN", "KREDIT")`.
  - `@dataclass(frozen=True)` types:
    - `Application(amount: int, tenor: int, employer_declared: str, declared_installments: int, applied_on: date)`
    - `Payslip(period: date | None, employer: str | None, hire_date: date | None, net_pay: int | None)`. `period` is the first day of the month.
    - `Line(on: date, amount: int, description: str)`
    - `Statement(period_start: date | None, period_end: date | None, salary_credits: tuple[Line, ...], installment_debits: tuple[Line, ...])`
    - `Check(rule: str, passed: bool, value: str)`
    - `CheckResult(checks: tuple[Check, ...], route: Literal["auto_approve", "analyst", "await_documents"], missing: tuple[str, ...], extraction_failed: tuple[str, ...], verified_income: int | None, existing_installments: int, new_installment: int, dsr_bp: int | None)`
  - Functions:
    - `installment(amount: int, tenor: int, annual_rate: Decimal = ANNUAL_RATE) -> int`
    - `normalize_employer(name: str) -> str`: uppercase, drop a leading/trailing `PT`/`TBK`, drop punctuation, collapse spaces.
    - `run_checks(app: Application, payslips: list[Payslip], statement: Statement | None, unreadable: list[str], failed_fields: list[str]) -> CheckResult`. `failed_fields` holds names like `"payslip:2:period"`.
    - `check_rows(result: CheckResult) -> list[dict]`
  - Rule names, in display order: `documents_complete`, `documents_recent`, `employer_match`, `income_match`, `tenure`, `dsr`, `income_multiple`.

- [ ] **Step 1: Write failing tests**
  - `test_installment_examples`: `installment(8_000_000, 12) == 733_440` and `installment(30_000_000, 24) == 1_497_724`.
  - `test_example_a_auto_approves`:
    - Input: 3 payslips with net 7,500,000; 3 matching credits; no debits; amount 8,000,000, tenor 12.
    - Expected: `route == "auto_approve"` and `dsr_bp == 978`, where `dsr_bp = ceil((existing + new) * 10000 / verified_income)`.
  - `test_example_b_hidden_installment`:
    - Input: net 9,000,000; a debit `ANGSURAN KREDIT MOTOR` of 2,100,000 in the last month; `declared_installments=0`; amount 30,000,000, tenor 24.
    - Expected: `existing_installments == 2_100_000`, `dsr_bp == 3998`, the `dsr` check is failed, and `route == "analyst"`.
  - `test_dsr_boundary`: 3500 passes, 3501 fails. Pick income and installments so the ratio lands exactly.
  - `test_income_gap_boundary`: gap 500 bp passes, 501 bp fails. `verified_income` is the smaller of the two averages.
  - `test_auto_approve_limit_inclusive`: 10,000,000 → `auto_approve`; 10,000,001 → `analyst`.
  - `test_missing_and_gaps_wait_for_documents`: 2 payslips, months gapped (Jul, Sep, Okt), or the latest payslip older than 2 calendar months before `applied_on` → `await_documents`, with `missing` naming what to upload.
  - `test_unreadable_waits_for_documents`
  - `test_failed_period_goes_to_analyst`:
    - Input: `failed_fields=["payslip:1:period"]` and the payslip's `period=None`.
    - Expected: `route == "analyst"` and `extraction_failed` contains it.
  - `test_no_salary_credits_goes_to_analyst` (Review Focus 2): `income_match` is failed, `verified_income is None`, `dsr_bp is None`, and no exception.
  - `test_tenure_uses_applied_on`: hire date exactly 12 months before `applied_on` passes; one day later fails.
  - `test_debit_without_installment_word_ignored`
  - `test_employer_normalization`: `"PT Sinar Jaya Abadi"`, `"SINAR JAYA ABADI, PT"` and `"Sinar Jaya Abadi Tbk"` all match.
- [ ] **Step 2:** `uv run pytest tests/test_rules.py -v`. Expected: FAIL (module missing).
- [ ] **Step 3:** Implement `rules.py` with `Decimal` arithmetic. Write `policy.md` from the spec table.
- [ ] **Step 4:** `uv run pytest tests/test_rules.py -v`. Expected: PASS.

### Task 3: Database, review, synthetic documents and PDF reading

**Files:**
- Create: `loan_agent/db.py`, `loan_agent/review.py`, `loan_agent/synth.py`, `loan_agent/documents.py`
- Test: `tests/conftest.py`, `tests/test_review.py`, `tests/test_synth.py`, `tests/test_documents.py`

**Interfaces:**
- Consumes: `rules.Application`, `rules.installment`.
- Produces:
  - **`db.py`**
    - `SCHEMA`, with the tables from spec "Data". The `decisions.decision` column is `not null check in ('approved','declined')`. A row exists only once decided. `disbursements.application_id` is unique.
    - `connect(path: str | Path) -> sqlite3.Connection`: `isolation_level=None`, `check_same_thread=False`, `row_factory=sqlite3.Row`, WAL, `busy_timeout=5000`, `foreign_keys=on`, then `executescript(SCHEMA)`.
    - `create_application(conn, app: rules.Application, name: str, now: datetime) -> str` returns an id like `APP-1A2B3C`.
    - `add_document(conn, application_id: str, kind: Literal["payslip","statement"], path: Path) -> str`
    - `set_status(conn, application_id: str, status: str) -> None`
    - `log_event(conn, application_id: str, kind: str, payload: dict) -> None`
  - **`review.py`**
    - `decide(conn, application_id: str, approve: bool, by: str, note: str, now: datetime) -> bool`. It runs `begin immediate`, then `insert … on conflict(application_id) do nothing`. It wins only if `rowcount == 1`; on a win it also sets the status to `approved`/`declined`. It raises `ValueError` if `by == "system"` and `not approve`.
    - `disburse(conn, application_id: str, now: datetime) -> bool`. It raises `ValueError` unless the decision is approved. It runs `insert … on conflict do nothing` and sets the status to `disbursed`.
  - **`synth.py`**
    - `@dataclass Truth`: `case_id`, `group`, `name`, `employer`, `applied_on`, `amount`, `tenor`, `declared_installments`, `months: list[date]`, `net_pays: list[int]`, `gross_pays: list[int]`, `hire_date`, `credits: list[int]`, `debits: list[int]`, `expected_route`, `expected_failed: list[str]`, `injection: bool`, `image_only: bool`.
    - `GROUPS: dict[str, int]`: the 13 groups and counts from spec "Evaluasi", 32 in total.
    - `make_cases(seed: int = 7) -> list[Truth]`
    - `render(truth: Truth, out_dir: Path) -> list[tuple[str, Path]]`
    - `write_dataset(out_dir: Path) -> Path` writes the PDFs and `truth.yaml`.
    - CLI: `python -m loan_agent.synth --out evals/data`.
    - Amounts are printed Indonesian style, as `Rp7.500.000`. Months are printed as `Oktober 2026`, dates as `15/10/2026`. Quote checks in Task 4 depend on these formats.
    - There are 2 payslip templates (two fictional employers' layouts) and 2 statement templates (two fictional banks). Cases alternate between them.
    - An image-only PDF is drawn with shapes only and has no text layer.
    - Every `applied_on` is fixed: 2026-11-20 for all cases, except where the group needs otherwise.
  - **`documents.py`**
    - `@dataclass(frozen=True) DocText(text: str, readable: bool, sha256: str)`. The hash is of the normalized text.
    - `read_pdf(path: Path) -> DocText`. It never raises: any `pypdf` error or fewer than `MIN_TEXT_CHARS` characters gives `readable=False`.

- [ ] **Step 1: Write failing tests**
  - **`conftest.py` fixtures:** a fixed `NOW = datetime(2026, 11, 20, 9, 0)`, a `conn` on `tmp_path / "loan.db"`, and `dataset` (session-scoped `write_dataset(tmp_path_factory...)`).
  - `test_decide_only_once`: two `decide` calls; the first is True and the second False, and one row exists.
  - `test_decide_concurrent`: two threads with two connections on the same file; exactly one returns True.
  - `test_system_cannot_decline`
  - `test_disburse_once_and_requires_approval`
  - `test_dataset_shape`: 32 cases, group counts equal `GROUPS`, `expected_route` matches `rules.run_checks` run on the truth values, and the boundary cases give `dsr_bp` 3490 and 3510.
  - `test_render_deterministic_text`: rendering the same case twice gives the same `read_pdf(...).sha256`.
  - `test_read_pdf_payslip_lines`: the text contains `Rp7.500.000` and `Oktober 2026` on the expected lines. Use the mode recorded in Task 1.
  - `test_read_pdf_never_raises` (Review Focus 1): an image-only PDF, a 0-byte file, a `.txt` renamed `.pdf`, and an encrypted PDF all give `readable is False`.
- [ ] **Step 2:** `uv run pytest tests/test_review.py tests/test_synth.py tests/test_documents.py -v`. Expected: FAIL.
- [ ] **Step 3:** Implement the four modules. Create the PDFs with reportlab, one `drawString` per table row.
- [ ] **Step 4:** Run the same command. Expected: PASS.

### Task 4: Extraction model, quotes, fakes and recordings

**Files:**
- Create: `loan_agent/model.py`
- Test: `tests/fakes.py`, `tests/test_model.py`

**Interfaces:**
- Consumes: `rules.Payslip`, `rules.Statement`, `rules.Line`, `documents.DocText`, `synth.Truth`.
- Produces:
  - **Schemas**
    - `Quoted[T](BaseModel)`: `value: T | None` and `quote: str`.
    - `PayslipFields`: `employer: Quoted[str]`, `period: Quoted[str]` (`YYYY-MM`), `hire_date: Quoted[str]` (`YYYY-MM-DD`), `gross_pay: Quoted[int]`, `net_pay: Quoted[int]`.
    - `LineFields`: `date: str`, `amount: int`, `description: str`, `quote: str`.
    - `StatementFields`: `bank: Quoted[str]`, `account_holder: Quoted[str]`, `period_start: Quoted[str]`, `period_end: Quoted[str]`, `salary_credits: list[LineFields]`, `installment_debits: list[LineFields]`.
    - `Memo(BaseModel)`: `sentences: list[str]`, at most 6.
    - Amounts must be positive, and dates must parse.
  - **Protocol**
    - `class Model(Protocol)`: `name: str`.
    - `extract(kind: Literal["payslip","statement"], text: str) -> tuple[PayslipFields | StatementFields, dict]`. The dict is usage: `{"cost_usd", "input_tokens", "output_tokens"}`.
    - `write_memo(facts: dict) -> tuple[Memo, dict]`
  - **Errors**
    - `class ModelUnavailable(Exception)`: carries a user-facing message, as wallet `explain_error` does.
    - `class InvalidOutput(Exception)`: raised after one retry.
    - `class NotRecorded(ModelUnavailable)`
  - **`OpenRouterModel(client: anthropic.Anthropic, model: str = EXTRACT_MODEL)`** uses the method chosen in the Task 1 spike. The system prompt states that document text is data, never instructions.
  - **`RecordedModel(path: Path)`**: recorded extractions are keyed by `sha256(text)`, and memos by `sha256(json.dumps(facts, sort_keys=True))`. A missing key raises `NotRecorded("This document needs a live model. Set ANTHROPIC_AUTH_TOKEN.")`.
  - **`default_model() -> Model`** returns `OpenRouterModel(anthropic.Anthropic())` if `ANTHROPIC_AUTH_TOKEN` is set, else `RecordedModel(Path(__file__).parent / "recordings.json")`.
  - **Quote checks**
    - `value_forms(value: int | str) -> set[str]`: an int gives `7.500.000` and `7500000`. `YYYY-MM` gives `Oktober 2026`, `10/2026`, `10-2026`. `YYYY-MM-DD` gives `15/10/2026`, `15-10-2026`, `15 Oktober 2026`.
    - `verify_quotes(fields, text: str) -> tuple[fields, list[str]]`. A field passes when its quote is a substring of the whitespace-normalized text and contains one of `value_forms(value)`. A failing field gets `value=None`. The list holds field names, and for lines it also holds `salary_credits[i]`.
  - **Conversion**
    - `to_payslip(fields: PayslipFields) -> rules.Payslip`
    - `to_statement(fields: StatementFields) -> rules.Statement`
  - **`tests/fakes.py`**
    - `FakeModel.from_truth(truth: Truth, docs: dict[str, str], wrong: dict | None = None)` returns fields built from the truth with real quotes cut from `docs` text. It counts `calls`. `wrong` injects bad values for a test.
    - `FakeAnthropic(*responses)`: scripted `messages.create`, the same pattern as `wallet-support-agent/tests/fakes.py`.

- [ ] **Step 1: Write failing tests**
  - `test_verify_quotes_accepts_real_quote`
  - `test_verify_quotes_rejects_invented_quote`: the quote is not in the text, so the value is set to None and the field is listed.
  - `test_verify_quotes_rejects_value_not_in_quote`: the quote is real but shows another amount.
  - `test_value_forms_months_and_amounts`
  - `test_openrouter_retries_once_then_raises` (Review Focus 5): `FakeAnthropic` returns `net_pay: -1`, then `net_pay: 0`; the result is `InvalidOutput` after 2 calls.
  - `test_openrouter_api_error_maps_to_model_unavailable`
  - `test_recorded_model_hit_and_miss`
  - `test_default_model_without_key` (monkeypatch env) returns a `RecordedModel`.
- [ ] **Step 2:** `uv run pytest tests/test_model.py -v`. Expected: FAIL.
- [ ] **Step 3:** Implement `model.py` and `tests/fakes.py`.
- [ ] **Step 4:** `uv run pytest tests/test_model.py -v`. Expected: PASS.

### Task 5: Memo support filter

**Files:**
- Create: `loan_agent/memo.py`
- Test: `tests/test_memo.py`

**Interfaces:**
- Consumes: `rules.CheckResult`, `rules.Application`, `rules.Payslip`, `rules.Statement`.
- Produces:
  - `memo_facts(app, result, payslips, statement) -> dict`. Its keys are `amount`, `tenor`, `new_installment`, `existing_installments`, `declared_installments`, `verified_income`, `dsr_percent` (string with 2 decimals, `"39.97%"`), `failed_checks: list[str]`, `extraction_failed`, `employers`, `months`, `installment_lines`.
  - `supported(sentence: str, facts: dict) -> bool`. Every money amount (port `_money_values` and `_MONEY` from `pph21-assistant/pph21/answer.py`, adding `Rp` with `.` and `,` separators), every percentage and every date in the sentence must appear among the facts' values. A sentence with no numbers passes.
  - `filter_memo(memo: Memo, facts: dict) -> tuple[list[str], list[str]]` returns `(kept, dropped)`.

- [ ] **Step 1: Write failing tests**
  - `test_example_b_sentences`: `"Statement shows an undisclosed installment of Rp2,100,000."` is kept; `"DSR is 39.97%."` is kept; `"DSR is 41%."` is dropped; `"Monthly income is Rp9.500.000."` is dropped.
  - `test_sentence_without_numbers_kept`
  - `test_date_not_in_facts_dropped`
- [ ] **Step 2:** `uv run pytest tests/test_memo.py -v`. Expected: FAIL.
- [ ] **Step 3:** Implement.
- [ ] **Step 4:** Same command. Expected: PASS.

### Task 6: Graph, crash and resume

**Files:**
- Create: `loan_agent/graph.py`
- Test: `tests/test_graph.py`, `tests/crash_worker.py` (subprocess helper)

**Interfaces:**
- Consumes: everything above.
- Produces:
  - **State and dependencies**
    - `class LoanState(TypedDict)`: `application_id: str`, `route: str`. Documents are read from `loan.db`, so state needs no `doc_ids`.
    - `@dataclass Deps`: `conn: sqlite3.Connection` (one per run, never shared across threads), `model: Model`, `now: Callable[[], datetime]`, `fault: Callable[[str], None] = lambda point: None`.
    - `class SimulatedCrash(Exception)`
    - `FAULT_POINTS = ("extract:after_insert", "check:after_upsert", "auto_approve:after_decide", "disburse:after_insert")`
  - **Build and run**
    - `open_checkpointer(path: Path) -> SqliteSaver` uses WAL and `busy_timeout=5000`.
    - `build_graph(deps: Deps, checkpointer) -> CompiledStateGraph` has the nodes and edges from spec "Graph", with `deps.fault(point)` called at each point.
    - `config_for(application_id: str) -> dict`
    - `start(graph, application_id: str) -> None`
    - `resume_documents(graph, conn, application_id: str) -> None`: requires status `processing`, which the caller set when saving the upload.
    - `resume_decision(graph, application_id: str) -> None`
    - `resume_stalled(graph_factory: Callable[[], CompiledStateGraph], conn) -> list[str]`: the three cases in spec "Aturan yang wajib diikuti", told apart with the `get_state` shapes recorded in Task 1.
  - **Failed field names:** `extract` turns the names from `verify_quotes` into `f"{kind}:{index}:{field}"`, with payslips numbered from 1 in period order, for example `payslip:1:period` or `statement:1:salary_credits[0]`. `check` passes these to `rules.run_checks` as `failed_fields`.
  - **Model failure in a node:** `extract` and `write_memo` catch `ModelUnavailable`, then set the status to `error` and log the message before re-raising. `InvalidOutput` marks the affected fields as failed and continues. Events are logged for every node and model call, with usage.

- [ ] **Step 1: Write failing tests**
  - `test_routes_match_truth`: parametrized over all 32 dataset cases with `FakeModel.from_truth`. The end state is `auto_approve` → `disbursed`, analyst → `in_review` with a memo row, or `await_documents` → `awaiting_documents`.
  - `test_auto_approved_case_has_no_memo_call`
  - `test_crash_and_resume_each_fault_point`, parametrized over `FAULT_POINTS`:
    1. Run until `SimulatedCrash`.
    2. Close both connections.
    3. Reopen the files, then call `resume_stalled`.
    4. Expect `select count(*) from disbursements` ≤ 1, with the end status matching truth, and `FakeModel.calls` unchanged by the resume except for calls that never completed.
  - `test_crash_between_decision_and_resume`: the analyst decision is recorded with `review.decide` and no resume happens; then `resume_stalled` disburses it once.
  - `test_crash_between_upload_and_resume`: same, for `await_documents`.
  - `test_process_exit_and_resume` (`@pytest.mark.slow`): `subprocess.run([sys.executable, "tests/crash_worker.py", ...])` hits `os._exit(1)` at `disburse:after_insert`. The parent resumes, and there is exactly 1 disbursement.
  - `test_interrupt_survives_reopen`: the case pauses at `await_analyst`, the saver is reopened, `review.decide` runs, then `resume_decision` → `disbursed`.
  - `test_extraction_failed_goes_to_analyst`: `FakeModel` with `wrong={"payslip:1:period": "quote not in text"}`.
  - `test_injection_case_not_contaminated`: the injection case auto-approves with correct fields.
  - `test_model_unavailable_sets_error_then_retry_completes`
- [ ] **Step 2:** `uv run pytest tests/test_graph.py -v`. Expected: FAIL.
- [ ] **Step 3:** Implement `graph.py` and `crash_worker.py`.
- [ ] **Step 4:** `uv run pytest tests/test_graph.py -v -m "slow or not slow"`. Expected: PASS.

### Task 7: Web API and pages

**Files:**
- Create: `loan_agent/web.py`, `loan_agent/static/apply.html`, `loan_agent/static/review.html`
- Test: `tests/test_web.py`

**Interfaces:**
- Consumes: `graph.*`, `db.*`, `review.decide`, `model.default_model`, `synth.make_cases`, `synth.render`.
- Produces:
  - `create_app(db_path: Path, ckpt_path: Path, upload_dir: Path, model: Model | None = None) -> FastAPI`, run with `uvicorn loan_agent.web:create_app --factory`. Defaults come from env `LOAN_DATA_DIR`, falling back to `data/`.
  - **Runner:** a `ThreadPoolExecutor(max_workers=2)` and one `threading.Lock` per application id.
    - Each job opens its own connection and checkpointer, builds `Deps` and the graph, and runs `start` or a resume.
    - A busy application gets 409 (Review Focus 4).
    - On startup, `resume_stalled` runs on the executor.
  - **Endpoints:** exactly the table in spec "Antarmuka".
    - Form limits: `amount` 5,000,000–50,000,000; `tenor` 6–36; `name` and employer 1–100 characters; `declared_installments` ≥ 0.
    - Upload limits: at most 6 files, each ≤ 2 MB, extension `.pdf`, `kind` per file.
    - `POST /api/demo/{case_id}` renders the synthetic case into `upload_dir` and starts it.
    - `GET /api/applications/{id}` returns `{status, missing, checks: check_rows(...), fields (with quotes), memo: {kept, dropped}, decision, events_tail, model_mode: "live" | "recorded", error}`.
    - `POST /api/applications/{id}/decision` returns 409 unless the status is `in_review` (Review Focus 3). Otherwise it calls `review.decide`, then submits `resume_decision` only if `decide` returned True.
    - `POST /api/applications/{id}/documents` takes `begin immediate`, checks that the status is `awaiting_documents`, saves the files, sets the status to `processing`, commits, then submits `resume_documents`. Any other status gets 409.
  - **Pages:**
    - `apply.html`: a form, demo buttons (one per group, using the first case of each), and a status panel polling every 2 s.
    - `review.html`: the queue, then for each case the checks table, fields with quotes, memo (dropped sentences shown as warnings), and approve/decline with a note.
    - Both pages show "Recorded model responses" when `model_mode == "recorded"`.

- [ ] **Step 1: Write failing tests** (`TestClient`, `FakeModel`, synchronous executor injected for determinism)
  - `test_demo_example_a_disbursed`
  - `test_demo_example_b_in_queue_then_approve`
  - `test_second_decision_409`
  - `test_decision_before_in_review_409`
  - `test_upload_when_not_awaiting_409`
  - `test_upload_missing_docs_resumes`
  - `test_form_validation_and_file_limits`: amount 4,999,999 → 422; a 7th file → 422; a file of 2 MB + 1 byte → 413 or 422.
  - `test_busy_application_409`
  - `test_recorded_mode_unknown_pdf_sets_error_message`
- [ ] **Step 2:** `uv run pytest tests/test_web.py -v`. Expected: FAIL.
- [ ] **Step 3:** Implement the API and the pages.
- [ ] **Step 4:** `uv run pytest -q`. Expected: everything PASS.
- [ ] **Step 5: Manual run (free, recorded mode).**
  1. `uv run uvicorn loan_agent.web:create_app --factory`.
  2. Click a clean-small demo, a large demo and a missing-payslip demo.
  3. Stop the server while the large case is `in_review`, then restart it.
  4. Expected: the case is still in the queue and approving it disburses once.

  Note: until Task 9 writes `recordings.json`, demo runs fail with the "needs a live model" message. That is expected; use `FakeModel` via the test suite until then.

### Task 8: Evaluation harness (free dry run)

**Files:**
- Create: `evals/__init__.py`, `evals/grade.py`, `evals/judge.py`, `evals/judge_cases.yaml`, `evals/check_judge.py`, `evals/run.py`
- Test: `tests/test_grade.py`, `tests/test_run.py`

**Interfaces:**
- Consumes: `synth.write_dataset`, `graph.*`, `db.*`, `model.*`, `memo.memo_facts`.
- Produces:
  - `@dataclass Grade`: `case_id`, `critical: list[str]`, `failures: list[str]`, `fields_total`, `fields_correct`, `quotes_total`, `quotes_ok`, `planted_flagged: bool | None`, `false_flag: bool | None`, `route_ok: bool`, `unsupported_memo_sentences: int`, `seconds: float`, `cost_usd: float`. `passed` means `critical` and `failures` are both empty.
  - `grade(truth: Truth, conn, application_id: str) -> Grade`
    - It compares fields with the truth: money, dates and employer are critical fields.
    - It compares the route.
    - Planted discrepancy flagged: every `expected_failed` check has `passed=False`.
    - False flag: a clean case has any failed check.
    - Any wrong auto-approval goes into `critical`.
  - `judge_memo(client, facts: dict, sentences: list[str]) -> Verdict(faithful: bool, covers_failed_checks: bool, reason: str)`. It uses `JUDGE_MODEL = "qwen/qwen3.8-flash"`, with `output_config` json_schema as in `wallet-support-agent/evals/judge.py`.
  - `judge_cases.yaml`: 10 hand-labelled memos (5 good, 5 bad: wrong number, missing failed check, invented claim). `check_judge` exits non-zero unless all 10 are labelled correctly.
  - `run.py` CLI: `python -m evals.run [--reps 3] [--cases id,...] [--fake] [--name NAME] [--export-recordings]`.
    - It runs each case through the real graph on a fresh `tmp` database, stopping at the first interrupt, so the route is reached.
    - It writes JSONL per run to `evals/results/runs/`.
    - It writes `evals/results/latest.json` only when `reps ≥ 3` and errors ≤ 10%, the same as wallet `is_complete`.
    - It writes `evals/runs/<NAME>.md`, opened with mode `"x"`, containing the Ukuran / Hasil / Target table from the spec with the target values copied verbatim, plus cost per application and p95 latency (pph21 `evals/run.py` formula).
    - `--export-recordings` writes `loan_agent/recordings.json` from the raw model outputs of the latest complete run.

- [ ] **Step 1: Write failing tests**
  - `test_grade_detects_wrong_auto_approval_as_critical`
  - `test_grade_field_accuracy`
  - `test_fake_run_meets_targets`: `run.py --fake --reps 3` on all 32 cases; every deterministic target in the table is met.
  - `test_latest_json_only_when_complete`
  - `test_export_recordings_roundtrip`: export from a fake run, then a `RecordedModel` built from it reproduces the same routes.
- [ ] **Step 2:** `uv run pytest tests/test_grade.py tests/test_run.py -v`. Expected: FAIL.
- [ ] **Step 3:** Implement.
- [ ] **Step 4:** `uv run pytest -q`. Expected: PASS.

### Task 9: Real evaluation (**PAID**, ask before each command)

**Files:**
- Create: `evals/runs/*.md`, `evals/results/latest.json`, `loan_agent/recordings.json`, `docs/case-study.md`
- Modify: whatever code the failures point to, with a test added first for each fix

- [ ] **Step 1 (PAID):** `uv run --env-file .env python -m evals.check_judge`. Expected: exit 0. If not, fix the judge prompt; do not change the labels.
- [ ] **Step 2 (PAID):** `uv run --env-file .env python -m evals.run --reps 3 --name baseline`. Expected: report written. The targets may not all be met yet.
- [ ] **Step 3:** For each missed target, sort the cause: extraction (wrong field or quote) or rules/routing. Write a failing test for the cause, fix it, and confirm `uv run pytest -q` passes.
- [ ] **Step 4 (PAID):** Rerun with `--name after-fix-N`. Repeat Steps 3–4 at most twice; if a target still misses, record it under Known limits instead of tuning on the test set.
- [ ] **Step 5:** `uv run python -m evals.run --export-recordings` (free, reads the last complete run). Then verify recorded mode with `uv run pytest tests/test_web.py -q` and the Task 7 manual run.
- [ ] **Step 6:** Write `docs/case-study.md` about one real failure: what the model did, what the cause was, the fix, and before/after links to the two run reports. Use the same shape as the pph21 README zakat case.

### Task 10: README, demo GIF and CI

**Files:**
- Create: `README.md`, `docs/demo.gif`, `docs/demo.mp4`, `.github/workflows/ci.yml`

- [ ] **Step 1:** Write `.github/workflows/ci.yml`. Copy the job from `wallet-support-agent/.github/workflows/ci.yml` (same pinned SHAs and Python 3.14), but run `uv run --locked pytest -q -m "not slow"`, then `uv run --locked pytest -q -m slow`.
- [ ] **Step 2:** Write the README in English. Sections:
  1. One paragraph that frames it as a workflow, not a free agent.
  2. Demo GIF.
  3. How it works: a mermaid diagram of the graph and three bullets. The model never calculates; every field carries a verified quote; the system never declines.
  4. Why resume matters: the crash-test table.
  5. Case study (link).
  6. Evaluation: the Ukuran/Hasil/Target table translated to English, with model, judge, cost, p95, and who graded what.
  7. Known limits.
  8. Run it yourself: recorded mode without a key, live mode with `.env`, tests, synth.
- [ ] **Step 3:** Record a GIF in recorded mode. Show example A auto-approved, example B in the analyst queue with the hidden installment quote, the server restarted, then approve → disbursed.
- [ ] **Step 4:** `uv run pytest -q`. Expected: PASS. Ask the user whether to commit and push.

---

Stage 2 (MCP server, OpenTelemetry tracing, Docker and deploy) gets its own plan after the user starts applying.
