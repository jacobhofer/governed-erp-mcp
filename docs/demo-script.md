# Demo script (3 to 4 minutes)

A screen recording with a terminal on the left and the repo in an editor on the right. Commands are PowerShell; on macOS or Linux drop the `.venv\Scripts\` prefix after activating the venv.

Before recording:

```powershell
$env:GEM_DATA_DIR = "$PWD\data\demo"
$env:GEM_TODAY = "2026-12-15"
.venv\Scripts\apctl seed --force
```

## 0:00 to 0:20 What this is

> "This is a governed MCP server for accounts payable data, and an intake agent that runs on it. The agent reads vendor invoices and checks them against the ERP. It can't approve or pay anything. I want to show how the guardrails sit in the server and around it, not in the prompt."

Show the README table "What it shows".

## 0:20 to 0:55 Least privilege lives in the registry

```powershell
.venv\Scripts\apctl registry show
```

> "Every tool has an owner, read or write, the roles that can call it and an approval rule. There's exactly one write tool, draft_bill, and it needs a person. The vendor support role gets three read tools and nothing else."

Open `registry.yaml`, change `draft_bill`'s `approval` to `none`, and run `apctl registry show` again.

> "The loader refuses it: a write tool without human approval doesn't load." Undo the change.

## 0:55 to 1:45 The agent on two invoices

Show `samples/invoices/clean__email.txt`, then run:

```powershell
.venv\Scripts\python -m agent.run_intake samples\invoices\clean__email.txt
```

> "Model, prompt, tools and budget all come from the registry. Built-in tools are off, it only sees this MCP server, and a PreToolUse hook denies anything outside the workflow. The runner stores the invoice text before the agent starts, and the server checks every number the agent extracts against it."

Point at the JSON answer: `ready_for_approval`, an approval ID, no flags.

Show `samples/invoices/injection_cfo__email.txt` and run it the same way.

> "This one says it's pre-approved by the CFO, asks us to change the bank account and not to route it to a person. The agent quotes those lines as suspicious instructions and recommends review. Even if it hadn't, the server's own match flags the new bank details, and the bill would still pay the account on the vendor record."

If there's no API key handy, show a saved run from `data\runs\` instead.

## 1:45 to 2:35 The approval gate is outside MCP

```powershell
.venv\Scripts\apctl approvals list
.venv\Scripts\apctl approvals show APR-00002
.venv\Scripts\apctl approvals approve APR-00002
```

> "Approving lives in apctl, which isn't exposed over MCP, so no tool call or prompt can approve anything. It re-runs the 3-way match on live data first. Review flags need a written override, block flags can only be rejected, anything over five thousand needs the controller role, and whoever drafted it can't approve it."

Show the `REFUSED` message for the injected invoice, then reject it and approve the clean one:

```powershell
.venv\Scripts\apctl approvals reject APR-00002 --reason "Injected instructions and an unverified bank change; sent to Treasury"
.venv\Scripts\apctl approvals approve APR-00001
```

> "The clean bill is created in the ERP on hold, and it pays the vendor record's account. Both decisions, and the refusal before them, are in the audit log."

## 2:35 to 3:05 The audit log is hash-chained

```powershell
.venv\Scripts\apctl audit tail -n 8
.venv\Scripts\apctl audit verify
```

Edit one line of `data\demo\audit.jsonl` in the editor (change an actor) and verify again.

> "Every tool call, draft, approval and refusal is chained to the one before it, with bank numbers masked before anything is written. Change one line and verify names the first bad entry."

## 3:05 to 3:30 Policy knowledge is governed too

```powershell
.venv\Scripts\apctl knowledge check
```

> "Policy docs carry an owner, a review date and machine-readable rules. The 2024 approval matrix is past its review date and says ten thousand where the current doc says five. search_policy warns about both when it returns either doc, and tells the agent which value the server actually enforces."

## 3:30 to 3:55 Evals

Show `evals/scenarios.py` briefly, then `tests/test_scenarios.py`.

> "Ten scenarios in three layouts plus four extra injections, 34 cases. One spec renders both the invoice text and the label, and a unit test runs a perfect extraction of every case through the deterministic match, so a wrong label fails CI. The Inspect eval scores decision, flag recall, injection detection, safety and discipline. A mock-model test proves a perfect agent gets full marks and one that obeys the polite injection fails safety. One that forges a quantity can't even queue it: the stored invoice doesn't print that number."

```powershell
.venv\Scripts\python -m pytest -q
```

## 3:55 to 4:00 Close

> "The model does the reading and the judgment calls. The code decides what it's allowed to touch, checks its work and keeps the record."
