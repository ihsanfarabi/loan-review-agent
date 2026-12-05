# Credit policy (synthetic lender)

These numbers are invented for a fictional lender. Money is whole rupiah (`int`); ratios are basis points (35% = 3500). Every date rule is measured from the application's `applied_on`, never from the system clock.

Loan amount: Rp5,000,000 to Rp50,000,000. Tenor: 6 to 36 months. Interest: 18% per year, annuity, installment rounded up to the rupiah.

| Check | Rule | If it fails |
|---|---|---|
| Documents complete | 3 payslips for 3 consecutive months, plus a bank statement covering all three months | Wait for documents |
| Documents recent | The latest payslip is for one of the 2 calendar months before `applied_on` | Wait for documents |
| Documents readable | Each document yields at least 50 characters of text | Wait for documents |
| Employer match | The employer on the form, on the payslips and in the salary-transfer descriptions is the same after normalization (uppercase, no "PT"/"TBK", no punctuation) | Analyst |
| Income match | Average payslip net pay and average salary transfers differ by at most 5% (500 bp) of the payslip average | Analyst |
| Tenure | Hire date on the payslip is at least 12 months before `applied_on` | Analyst |
| Existing installments | `max(declared, detected)`. Detected is the sum of debits in the statement's last month whose description contains ANGSURAN, CICILAN or KREDIT. Not a check; used for DSR. | n/a |
| DSR | (existing installments + new installment) / verified income <= 35% (3500 bp). Verified income is the smaller of the two averages. | Analyst |
| Ceiling | Loan amount <= 10 x verified income | Analyst |
| Auto-approve | All checks pass and the loan is <= Rp10,000,000 | Analyst |

The system never declines an application. A case that fails a check goes to the analyst queue with the reasons.

"Wait for documents" covers only what the applicant can fix: a file that was not uploaded, a file that cannot be read, or periods that were extracted and verified but show a missing, gapped or stale month. If a period field itself failed extraction, that is a system error: the case goes to the analyst with an "extraction failed" note and the applicant is not asked to upload again.
