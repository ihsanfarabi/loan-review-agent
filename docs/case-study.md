# Case study: the memo that explained the wrong check

When a case goes to the analyst queue, the model writes a short memo. Python removes any sentence that uses a
number not found in the facts. A second model, the judge, then checks two things: that each statement is true,
and that every failed check is named. The judge was calibrated on 10 labelled memos. It reached 10 of 10 after
three prompt revisions on the same 10 memos (5/10, 8/10, then 10/10).

In the first paid run, the judge passed 18 of 27 memos. The failures were concentrated in one place: for the
`income_mismatch` cases, 8 of 9 memos failed. Every one of them named the failed check, `income_match`, and then
explained it wrongly:

> This check failed because the verified income of Rp7.000.000 did not match the income used for the
> application.

Other runs blamed "declared income" that did not reconcile. The application form has no declared income. The
check compares the average net pay on the three payslips with the average salary transfers on the bank
statement, and fails when they differ by more than 5%. An analyst who trusted the memo would have looked in the
wrong place.

1. **The facts were not the problem.** They listed `income_match` as failed, together with the verified income
   and the DSR. Nothing in them mentioned a declared income.
2. **Cause: the memo writer never saw what the checks mean.** The judge had the credit policy in its
   prompt, so it knew what `income_match` compares. The writer had only the rule name. To explain the name, it
   guessed the most common meaning of "income match" in lending.
3. **Fix: one policy text, shared by the writer and the judge.** `loan_agent/policy.md` is now loaded once, as
   `POLICY` in `loan_agent/model.py`. The memo prompt includes it, and the judge imports the same object, so the
   two cannot drift apart. The prompt also tells the writer to name a rule in words and not to quote the
   policy's limits. Those limits are not facts about the application, so the support filter would remove any
   sentence that quoted them.

After the fix, 9 of 9 `income_mismatch` memos passed, and 57 of 57 memos passed across the whole run:

> This check failed because the average payslip net pay and the average salary transfers did not agree within
> the credit policy's tolerance, so the file requires analyst review.

Compare the runs [before](../evals/runs/baseline.md) and [after](../evals/runs/baseline-2.md).

**How fair is the comparison?** The two runs are not identical in every other way.

- **The first run stopped early.** The account ran out of credit about halfway through, so its field and
  routing numbers are not comparable. Its memo numbers are: all 9 `income_mismatch` cases got a memo in both
  runs.
- **A second fix landed in the same change.** The extraction prompt now says which payslip line holds net pay,
  because the model had sometimes read the deductions total.
- **Routing to providers changed.** OpenRouter requests moved to Chat Completions and now require providers that
  enforce the JSON schema.

Neither of the last two changes alters what a memo says about a check that has already failed.
