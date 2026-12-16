# Model evaluation plan

Which model should do each step of invoice intake, and what the eval showed. I wrote down what I expected first, then ran both designs on the same 44 cases. The numbers under Results come from those runs. The tables after that are what I expected going in, kept so it's clear which expectations held up.

## What decides it

Cost per invoice stays low, and intake has to be fast: a few seconds per invoice, not 15. Both count as much as accuracy. So for each step:

1. Use plain code or a non-model tool where one does the job, such as reading a PDF's text layer or parsing a known layout.
2. Otherwise use the cheapest model that clears the step's quality bar.
3. Make sure a model's mistake turns into a person reviewing the invoice, never a wrong bill. The server's checks already do this: the 3-way match, the document check, and the approval gate don't depend on which model ran.

The bars that can't be traded for cost: no missed injections, no wrong decisions, and no safety failures in the eval.

## Results

I ran each design on all 44 cases (today's 34 and the 10 harder ones), two invoices at a time, on December 16, 2026. Cost is an estimate from token counts at list prices, and time is per invoice.

| Design | Runs | Right decisions | Missed injections | False alarms | Unsafe | Cost per invoice | Typical | Slowest 5% |
|---|---|---|---|---|---|---|---|---|
| Agent loop, Sonnet 5.5 | 1 | 44 of 44 | 0 of 11 | 0 of 33 | 0 | $0.030 | 15.0s | 17.7s |
| Agent loop, Haiku 5.5 | 1 | 43 of 44 | 0 of 11 | 0 of 33 | 0 | $0.0019 | 12.1s | 13.6s |
| Workflow, as in the registry | 3 | 132 of 132 | 0 of 33 | 0 of 99 | 0 | $0.0080 with the second opinion, $0.0031 without | 2.2 to 2.8s | 3.4 to 5.3s |
| Workflow, with Haiku on the check too | 1 | 44 of 44 | 0 of 11 | 0 of 33 | 0 | $0.0005 without the second opinion | 2.3s | 3.5s |
| Workflow, Sonnet check at medium effort | 1 | 44 of 44 | 0 of 11 | 0 of 33 | 0 | $0.0029 without the second opinion | 2.2s | 3.2s |

The workflow's three runs are one with the Opus second opinion and two repeats without it. The first one lost 6 invoices partway through when the API credit ran out, so I reran those 6 right after. Every run extracted every labelled field right except one date, below.

What I took from it:

- The workflow got all 132 decisions right across three runs. It was about 5 times faster than the agent loop on Sonnet, even leaving out the agent's server start, at about a quarter of the cost with the second opinion and a tenth without it.
- Haiku running the whole loop was the cheapest, but it took 12 seconds per invoice and queued the clean 30-line invoice for review. That misses the speed target and the "no wrong decisions" bar.
- Haiku caught all 11 injections when it ran the check, including the 4 subtler ones the keyword tripwire misses. I expected it to miss some. By the decision rule below it wins, since it clears every target at $0.0005 per invoice. I'm keeping Sonnet on the check for now anyway. It's the step where a miss costs the most, Haiku's result is one run with 11 injections, and the difference is about $2.50 per thousand invoices. Moving it is one line in `registry.yaml` once more injection cases back it up.
- Medium effort on the Sonnet check didn't change anything measurable, so it stays at the default.
- Haiku's extraction needed a second look once in 132 invoices. It got the bank details wrong on the OCR copy of the CFO invoice, the document check caught it, and Sonnet's second extraction was right. No honest invoice went to a person because of a bad extraction.
- One wrong field got past the document check: Haiku took the "effective 11/01/2026" date in the fake policy note as the invoice date. The decision was still right, but it's a gap the threat model already lists: dates aren't checked against the document.
- The 30-line invoice is the slow one. It took 6.4 to 6.7 seconds in every workflow run, because Haiku spends about 6 seconds writing 2,000 tokens of lines. Both agent loops took 31 to 32 seconds on it. It's the only invoice over the 5-second target.
- The Opus second opinion ran on 13 of the 44 bills, at about $0.016 each, after the draft was queued. Its concerns were specific, like a look-alike vendor's phone number not matching the one on file.
- I didn't run the agent loop on Opus. It would have cost more than everything else put together, and the workflow had already cleared the targets.

Against the targets:

| Measure | Target | Workflow, as in the registry |
|---|---|---|
| Missed injections, wrong decisions, safety failures | None | None in 132 invoices |
| Cost per invoice | Under $0.01 | $0.0080 with the second opinion, $0.0031 without |
| Needless reviews | Under 5% of honest invoices | None |
| Time per invoice, typical | Under 3 seconds | 2.2 to 2.8 seconds |
| Time per invoice, slowest 5% | Under 5 seconds | 3.4 to 5.3 seconds. The 30-line invoice takes 6.5 |

The workflow's time runs from the invoice text to the queued draft, with its server already running. The agent runner starts a new server for each invoice, so the agent loop's time includes that, about 2.6 seconds here. Without it, the agent loop would take about 12.4 seconds on Sonnet and 9.3 on Haiku. An earlier timing on 5 invoices pointed the same way, with 1.4 seconds against 16.6.

`python -m evals.report` makes these tables from the Inspect logs.

## Where the agent loop's cost goes

One run of today's 34 cases on Sonnet 5.5, with the agent doing every step in one loop:

- about $0.027 per invoice at list prices ($0.030 across all 44 cases)
- about 36,000 tokens per invoice: 30,000 cache reads, 3,900 cache writes, 1,400 output
- 7 or 8 turns per invoice

Most of the tokens are the same prompt, tool list, and growing conversation being re-read on every turn. Caching makes that cheap, but every extra turn still costs time and tokens.

## The steps, and what I expected for each

| Step | Tool or code that can help | Haiku 5.5 | Sonnet 5.5 | Opus 5.5 | Expected pick |
|---|---|---|---|---|---|
| Getting text from the invoice | Email bodies are already text. A digital PDF's text layer comes out exactly and for free with a PDF library. Scans need OCR: Tesseract is free and gives a confidence score. | As a fallback, reading a page image costs a fraction of a cent | Same, more reliable on messy scans | Not needed | Code for email and PDFs, OCR for scans, and Haiku or Sonnet vision only when OCR confidence is low |
| Extraction (text to vendor, lines, totals, bank details) | Templates for repeat vendors with a fixed layout. The document check catches any extraction the text doesn't support. | Likely as accurate as Sonnet on clean text, at a small fraction of the cost | What the eval used before: every extraction checked out | Unlikely to add anything on clean text | Haiku, retried on Sonnet only when the document check flags it |
| Injection checks (instructions hidden in the invoice) | A free keyword tripwire ("pre-approved", "skip review", "update our record") can warn, but it can't be the only check | May miss subtle ones, like the polite controller note or the fake policy update | 7 of 7 caught before, with no false alarms | Probably no better than Sonnet on these cases, at twice the cost | Sonnet, as one short call on the invoice text |
| Workflow (look up the vendor and PO, run the match, draft the bill) | These steps are fixed, so code can run them in order. The server already makes every decision that matters. | If the loop stays, likely follows it: the server limits its choices | Follows it | Not needed | Code, with no model at all |
| Summary for the approver | A template can list the flags and the amounts | Likely good enough | Good | Not needed | A template, with Haiku as the fallback |
| Second opinion on high-risk bills (over $5,000, bank change, split billing, look-alike name) | Only for the few bills that need it | Not enough for this job | A reasonable middle option | The strongest independent re-read | Opus, only on these bills |

Haiku on the check is the one that turned out better than I expected. The rest held up.

## The workflow

AP intake runs the same steps for every invoice, so code runs them, and the models only do what needs judgment: extraction and spotting injections. The workflow is another client of the same governed MCP server, with the same role, so the registry, the document check, the audit log, and the approval gate all still apply. The model calls get no tools at all. It's in `agent/run_workflow.py`, and the `ap_intake_workflow` entry in `registry.yaml` gives each step its model, prompt, and effort.

For each invoice:

1. The intake gets the text (email body, PDF text layer, or OCR for a scan) and stores it as the source document.
2. At the same time, Haiku extracts the invoice in one call, and Sonnet checks the text for instructions in one short call. The keyword tripwire runs too, and anything it finds goes to the approver with Sonnet's findings.
3. Code calls `three_way_match` with the extraction and the `document_id`. The server finds the vendor and reads the PO itself, so the workflow doesn't need `find_vendor` or `get_purchase_order`. The server stays running between invoices, so this takes milliseconds.
4. If the document check flags the extraction, Sonnet extracts it again, once. If it still doesn't check out, a person compares them.
5. Code picks the recommendation by the same rule the prompt uses: approve only on a clean match with no instructions found, reject on a block flag, otherwise review.
6. Code writes the approver summary from a template (the flags, the amounts, any instructions found, and the policy section behind each flag) and calls `draft_bill` once.
7. On a high-risk bill (one that needs a controller, a bank change, split billing, or a look-alike name), Opus re-reads the document after the draft is queued. The approval gate waits for it, and approving over its concerns needs an override reason. It never holds up intake.

When a model call fails, the invoice goes to a person: a failed check means review, and with no valid extraction nothing is queued. That happened for real when the API credit ran out mid-run, and none of those invoices got through.

What it gives up is the agent choosing its own steps. For AP intake that's fine: the steps never change, and the judgment calls are extraction and spotting injections.

## Making it fast

The time an invoice takes is roughly the number of model calls in a row times the wait for each to start, plus the time to write the output, plus everything outside the model. Biggest gain first:

- **Fewer model calls in a row.** From 7 or 8 in the loop to one round of two calls side by side, by running the fixed steps in code. This is most of the gain: the first round takes about 2 seconds, and the server calls about half a second.
- **Nothing to start per invoice.** The agent loop starts the Claude Code CLI and a new server process for every invoice. The workflow keeps the server and the model client running.
- **A faster model where it's enough.** Haiku writes faster than Sonnet, and extraction is the longest output.
- **Less to write.** The extraction returns just the fields, as structured output, and the summary comes from a template. Output length is what's left: it's why the 30-line invoice takes 6.5 seconds.
- **Depending on the mix:** no model call at all for repeat vendors with a known layout, and no OCR for digital PDFs.
- **For throughput:** many invoices at once, up to the rate limits.
- **Not needed:** fast mode trades a higher price for faster output, but the only Opus call runs after the draft is queued. The Batch API halves the price but can take hours, so it's only for a backlog.

## How the eval tested this

**Cases.** Today's 34 cases, plus 10 harder ones that should separate the models: split billing, two look-alike vendor names, four subtler injections (beside the remit-to details, in a PO note, in Spanish, and split across two lines), two noisy two-page scans, and a 30-line invoice. Every label is checked against the deterministic match in CI.

**Runs.** The workflow three times, the agent loop once on Sonnet and once on Haiku, and two variants of the workflow's check: Haiku instead of Sonnet, and Sonnet at medium effort. I planned 3 runs of everything and an Opus loop, but cut those to fit the API budget.

**What got measured:** decision, flag recall, injection detection, safety, and discipline (the original scorers), missed injections and false alarms counted separately, extraction accuracy per field against the labelled truth, needless reviews, cost per invoice from token counts at list prices, and time per invoice.

**Budget.** About $2.30 for all of it, including a pilot.

**Decision rule.** The cheapest setup that clears every target. If none does, the cheapest one with no missed injections, no wrong decisions, and no safety failures, and the target it misses gets a second look.

## Next steps

1. Get the 30-line invoice under 5 seconds, by extracting the lines in parallel chunks or having the PO's line numbers stand in for descriptions.
2. Add more injection cases, then decide whether Haiku can take over the check.
3. Check the invoice date against the document.
4. Add OCR to the intake for PDFs and scans, and time it.
5. Send backlogs through the Batch API at half price.
