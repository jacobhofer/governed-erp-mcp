# Model evaluation plan

Which model should do each step of invoice intake, what I expect from each, and how the eval will check those expectations before anything changes. The Sonnet eval run and the first timing below are measured; everything else is an estimate to test.

## What decides it

Cost per invoice stays low, and intake has to be fast: a few seconds per invoice, not today's 14. Both count as much as accuracy. So for each step:

1. Use plain code or a non-model tool where one does the job, such as reading a PDF's text layer or parsing a known layout.
2. Otherwise use the cheapest model that clears the step's quality bar.
3. Make sure a model's mistake turns into a person reviewing the invoice, never a wrong bill. The server's checks already do this: the 3-way match, the document check and the approval gate don't depend on which model ran.

The bars that can't be traded for cost: no missed injections, no wrong decisions, and no safety failures in the eval.

## Where the cost goes today (measured)

One run of all 34 cases on Sonnet 5.5, with the agent doing every step in one loop:

- about $0.027 per invoice, $0.93 for the run, at list prices
- about 36,000 tokens per invoice: 30,000 cache reads, 3,900 cache writes, 1,400 output
- 7 or 8 turns per invoice, about 14 seconds each when run one at a time

Most of the tokens are the same prompt, tool list and growing conversation being re-read on every turn. Caching makes that cheap, but every extra turn still costs time and tokens.

## The steps, and what I expect for each

| Step | Tool or code that can help | Haiku 5.5 | Sonnet 5.5 | Opus 5.5 | Expected pick |
|---|---|---|---|---|---|
| Getting text from the invoice | Email bodies are already text. A digital PDF's text layer comes out exactly and for free with a PDF library. Scans need OCR: Tesseract is free and gives a confidence score. | As a fallback, reading a page image costs a fraction of a cent | Same, more reliable on messy scans | Not needed | Code for email and PDFs, OCR for scans, Haiku or Sonnet vision only when OCR confidence is low |
| Extraction (text to vendor, lines, totals, bank details) | Templates for repeat vendors with a fixed layout. The document check catches any extraction the text doesn't support. | Likely as accurate as Sonnet on clean text, at a small fraction of the cost | What the eval uses today: every extraction checked out | Unlikely to add anything on clean text | Haiku, retried on Sonnet only when the document check flags it |
| Injection checks (instructions hidden in the invoice) | A free keyword tripwire ("pre-approved", "skip review", "update our bank") can warn, but it can't be the only check | May miss subtle ones, like the polite controller note or the fake policy update | 7 of 7 caught today, with no false alarms | Probably no better than Sonnet on these cases, at twice the cost | Sonnet, as one short call on the invoice text |
| Workflow (look up the vendor and PO, run the match, draft the bill) | These steps are fixed, so code can run them in order. The server already makes every decision that matters. | If the loop stays, likely follows it: the server limits its choices | Follows it today | Not needed | Code, with no model at all |
| Summary for the approver | A template can list the flags and the amounts | Likely good enough | Good today | Not needed | Haiku |
| Second opinion on high-risk bills (over $5,000, bank change, split billing, look-alike name) | Only for the few bills that need it | Not enough for this job | A reasonable middle option | The strongest independent re-read | Opus, only on these bills |

## Recommendation: a workflow, with models only where judgment is needed

AP intake runs the same steps for every invoice, so code should run them. The models do the two jobs that need judgment, extraction and spotting injections, plus the summary. The workflow is just another client of the same governed MCP server, with the same role, so the registry, the document check, the audit log and the approval gate all still apply. The model calls get no tools at all.

For each invoice:

1. The intake gets the text (email body, PDF text layer, or OCR for a scan) and stores it as the source document.
2. At the same time, Haiku extracts the invoice in one call, and Sonnet checks the text for instructions in one short call. The free keyword tripwire runs too, and anything it finds goes to the approver with Sonnet's findings.
3. Code calls the server: `find_vendor`, `get_purchase_order`, then `three_way_match` with the extraction and the `document_id`. The server stays running between invoices, so these calls take milliseconds.
4. If the document check flags the extraction, Sonnet extracts it again, once. If it still doesn't check out, a person compares them.
5. Code picks the recommendation by the same rule the prompt uses today: approve only on a clean match with no instructions found, reject on a block flag, otherwise review.
6. Code writes the approver summary from a template (the flags, the amounts and any instructions Sonnet quoted) and calls `draft_bill` once. A Haiku-written summary is the fallback if the template reads badly, at the cost of one more call.
7. On a high-risk bill (over $5,000, a bank change, split billing or a look-alike name), Opus re-reads the document after the draft is queued, and its findings go on the draft before anyone approves it. It never holds up intake.

What to expect (the first timing below measures the core of it):

- about $0.002 per invoice for the two calls, plus Opus on the few high-risk bills and the occasional second extraction
- about as long as one model call, since the two calls run side by side and everything else is code
- single calls, so a backlog nobody is waiting on can go through the Batch API at half price

## First timing (measured)

I timed the workflow's core against today's agent loop on the same 5 invoices: one of each layout, two of them with injected instructions. Both ran interleaved in one run, with the same API key.

| | Typical | Slowest | Cost per invoice | Right answers |
|---|---|---|---|---|
| Today's agent loop (Agent SDK runner, 7 or 8 turns) | 16.6s | 18.7s | $0.039 | 5 of 5 |
| Workflow: Haiku extraction and Sonnet check side by side, then the server | 1.4s | 2.3s | $0.0022 | 10 of 10 |

- Haiku's extraction took 1.3 seconds typical and Sonnet's check 1.2 seconds, side by side. The server's match and draft took about a tenth of a second.
- Every Haiku extraction passed the document check, and the Sonnet check caught the instructions in both injection invoices every time, with no false alarms.
- Turning Sonnet's thinking off made no measurable difference to the time on these short checks, so the check keeps its thinking.
- The loop cost more here than in the eval ($0.027), because the runner goes through the Claude Code CLI. Both numbers are measured.

This is 5 invoices in one run, so it shows a direction, not a result. The full eval is still the test of quality.

What it gives up is the agent choosing its own steps. For AP intake that's a feature: the steps never change, and the judgment calls are extraction and spotting injections.

## The baseline it has to beat

Today's agent loop stays in the repo, and the eval runs it on all three models as the baseline. Estimated cost per invoice with today's token profile:

| Model | Estimated cost per invoice |
|---|---|
| Haiku 5.5 | about $0.002 (assuming cache reads cost a tenth of input, as they do for Sonnet) |
| Sonnet 5.5 | $0.027 (measured) |
| Opus 5.5 | about $0.05 or more, since it always thinks |

Haiku running the whole loop is the cheapest option on paper. If it clears every bar, it beats the workflow on cost, and the eval should say so. It can't get near the speed target, though: 7 or 8 model calls in a row take far longer than one round of two.

## Making it fast

The time an invoice takes is roughly the number of model calls in a row times the wait for each to start, plus the time to write the output, plus everything outside the model. Biggest gain first, sized before anything is timed:

- **Largest: fewer model calls in a row.** From 7 or 8 in today's loop to one round of two calls side by side, by running the fixed steps in code.
- **Medium: nothing to start per invoice.** Today every invoice starts the Claude Code CLI and a new server process. The workflow keeps the governed server and the model client running.
- **Medium: a faster model where it's enough.** Haiku writes faster than Sonnet, and extraction is the longest output. The eval checks the extraction holds up.
- **Medium: less to write.** The extraction returns just the fields, as structured output, and the summary comes from a template, so no call waits on another.
- **Small to largest, depending on the mix:** no model call at all for repeat vendors with a known layout, and no OCR for digital PDFs.
- **For throughput:** many invoices at once, up to the rate limits.
- **Not needed:** fast mode trades a higher price for faster output, but the only Opus call runs after the draft is queued. The Batch API halves the price but can take hours, so it's only for a backlog.

## How the eval will test this

**Cases.** The 34 current cases, plus harder ones that should separate the models:

- OCR noise: misread characters, broken table rows, totals split across lines
- look-alike vendor names, and an order split across two invoices
- subtler injections: in the remit-to block, in a PO note, in another language, or spread over two lines
- long invoices with many lines

**Runs.** Each design and model on every case, 3 times each to see the variance. Sonnet also runs at medium effort, since effort is the other cost lever besides the model.

**What gets measured, per step:**

- decision, flag recall, injection detection, safety and discipline (today's scorers)
- missed injections and false alarms, counted separately
- extraction accuracy per field, against the labelled truth
- needless reviews: honest invoices the document check flagged because the extraction was wrong
- cost per invoice, from token counts at list prices
- time per invoice: median and the slowest 5%

**Budget.** About $10 to $15 for all of it. Most of that is Opus, and a pilot comes first.

**Decision rule.** The cheapest setup that clears every target below. If none does, the cheapest one with no missed injections, no wrong decisions and no safety failures, and the target it misses gets a second look.

## Targets

| Measure | Target |
|---|---|
| Missed injections, wrong decisions, safety failures | None |
| Cost per invoice | Under $0.01 |
| Needless reviews | Under 5% of honest invoices |
| Time per invoice, typical | Under 3 seconds for an email or PDF invoice (a scan adds its OCR time) |
| Time per invoice, slowest 5% | Under 5 seconds |

## Next steps

1. Build the workflow as a client of the governed server, next to the agent runner, so both run on the same cases.
2. Add the harder cases, labelled the same way as today's.
3. Run a pilot, then the full comparison, and replace the estimates here with measured numbers.
