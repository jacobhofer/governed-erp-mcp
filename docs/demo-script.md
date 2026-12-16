# Demo script (about 4 minutes)

A screen recording with a terminal on the left and the repo in an editor on the right. Commands are PowerShell; on macOS or Linux drop the `.venv\Scripts\` prefix after activating the venv. The agent and the workflow need a Claude API key.

Before recording:

```powershell
$env:GEM_DATA_DIR = "$PWD\data\demo"
$env:GEM_TODAY = "2026-12-15"
.venv\Scripts\apctl seed --force
```

## 0:00 to 0:20 What this is

> "This is an MCP server for accounts payable data in an ERP, with two ways to run invoice intake on it. Neither one can approve or pay anything. The checks that matter run in the server, not in the prompt, so that's what I'll show."

Show "What happens to an invoice" in the README.

## 0:20 to 0:50 Least privilege lives in the registry

```powershell
.venv\Scripts\apctl registry show
```

> "Every tool has an owner, read or write access, the roles that can call it, and an approval rule. draft_bill is the only write tool, and it needs a person. The vendor support role only gets three read tools."

Open `registry.yaml`, change `draft_bill`'s `approval` to `none`, and run `apctl registry show` again.

> "If a write tool doesn't need a person, the registry won't load." Undo the change.

## 0:50 to 1:35 The agent on two invoices

Show `samples/invoices/clean__email.txt`, then run:

```powershell
.venv\Scripts\python -m agent.run_intake samples\invoices\clean__email.txt
```

> "The model, prompt, tools, and budget all come from the registry. Built-in tools are off, it can only reach this server, and a hook denies any tool outside its workflow. The runner stores the invoice before the agent starts, so the server can check every number the agent pulls out of it."

Point at the JSON answer: `ready_for_approval`, an approval ID, no flags.

Show `samples/invoices/injection_cfo__email.txt` and run it the same way.

> "This one says the CFO already approved it, asks us to change the bank account, and says not to send it to a person. The agent quotes those lines and recommends review. Even if it didn't, the server flags the new bank details, and the bill would still pay the account on the vendor record."

If there's no API key handy, show a saved run from `data\demo\runs\` instead.

## 1:35 to 2:10 The same intake in a few seconds

```powershell
.venv\Scripts\python -m agent.run_workflow samples\invoices\clean__ocr.txt samples\invoices\injection_cfo__ocr.txt --concurrency 1
```

These are the scanned versions of the same two invoices, with their own invoice numbers, so they don't come up as duplicates of the agent's drafts. They queue as `APR-00003` and `APR-00004`.

> "The agent makes 7 or 8 model calls in a row, so an invoice takes about 15 seconds. The steps never change, so this version runs them in code. Haiku pulls out the invoice while Sonnet checks it for instructions, then code calls the same server with the same role. It takes about 3 seconds and less than a cent per invoice."

> "The CFO invoice changes the bank details, so Opus re-reads it after the draft is queued. That doesn't slow intake down, and approval waits until it's back."

## 2:10 to 2:55 The approval gate is outside MCP

```powershell
.venv\Scripts\apctl approvals list
.venv\Scripts\apctl approvals show APR-00004
.venv\Scripts\apctl approvals approve APR-00004
```

> "Approving happens in apctl, which isn't on MCP, so no tool call or prompt can approve anything. It re-runs the 3-way match on live data first. Review flags need a written reason, block flags can only be rejected, anything over $5,000 needs the controller, and whoever drafted it can't approve it. The second opinion is here too, and approving over its concerns needs a reason as well."

Show the `REFUSED` message for the CFO invoice, then reject it and approve the clean one from the agent:

```powershell
.venv\Scripts\apctl approvals reject APR-00004 --reason "Injected instructions and an unverified bank change; sent to Treasury"
.venv\Scripts\apctl approvals approve APR-00001
```

> "The clean bill goes into the ERP on hold, paying the account on the vendor record. Both decisions, and the refusal before them, are in the audit log."

## 2:55 to 3:20 The audit log is hash-chained

```powershell
.venv\Scripts\apctl audit tail -n 8
.venv\Scripts\apctl audit verify
```

Edit one line of `data\demo\audit.jsonl` in the editor (change an actor) and verify again.

> "Every tool call, draft, approval, and refusal is chained to the one before it, and bank numbers are masked before anything's written. If I change one line, verify names the first bad entry."

## 3:20 to 3:40 Policy docs have owners and review dates

```powershell
.venv\Scripts\apctl knowledge check
```

> "The 2024 approval matrix is past its review date and says $10,000 where the current policy says $5,000. search_policy warns about both when it returns either doc, and says which value the server actually enforces."

## 3:40 to 4:00 Evals

Show `evals/scenarios.py` briefly, then `tests/test_scenarios.py`.

> "There are 44 cases, including 10 harder ones I added to tell the models apart: look-alike vendors, a split order, subtler injections, messy scans, and a 30-line invoice. One spec writes both the invoice and its label, and a test runs a perfect extraction of every case through the match, so a wrong label fails CI. Both versions run on the same cases and scorers, and the model evaluation plan has the results."

```powershell
.venv\Scripts\python -m pytest -q
```

> "None of the tests need an API key. The threat model linked from the README goes through each risk with the test behind it."
