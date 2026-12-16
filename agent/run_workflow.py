"""Run AP intake as a workflow: code runs the steps, and models only read the invoice.

    python -m agent.run_workflow samples/invoices/clean__email.txt
    python -m agent.run_workflow samples/invoices/*.txt --data-dir data --concurrency 4

The same intake as agent/run_intake.py with the fixed steps in code, so an invoice takes
one round of model calls instead of 7 or 8 in a row. For each invoice:

  1. Store the text as the source document.
  2. Two model calls side by side, neither with any tools: one extracts the invoice, the
     other lists any instructions in the text. A keyword tripwire runs too.
  3. three_way_match on the governed MCP server, which finds the vendor, reads the PO and
     receipts, and checks the extraction against the stored document.
  4. If the document check flags the extraction, a stronger model extracts it again, once.
  5. Code picks the recommendation: reject on a block flag, approve only on a clean match
     with no instructions found, otherwise review.
  6. Code writes the approver summary from a template, with policy citations for the
     flags, and draft_bill queues it.
  7. On a high-risk bill, a third model re-reads the invoice after the draft is queued.
     The approval gate waits for that second opinion, and approving over its concerns
     needs an override reason, like a review flag.

The workflow is another client of the governed server with the same role, so the registry,
the document check, the audit log and the approval gate all still apply. Its models, prompts,
tools and budget come from the registry's ap_intake_workflow entry.

Needs a Claude API key (ANTHROPIC_API_KEY). Tests script the model calls and need no key.
"""

from __future__ import annotations

import argparse
import asyncio
import json
import re
import statistics
import sys
import time
from collections.abc import AsyncIterator, Awaitable, Callable, Mapping
from contextlib import asynccontextmanager
from dataclasses import asdict, dataclass, field, fields
from datetime import UTC, datetime
from pathlib import Path
from typing import Any, Protocol

import anthropic
from anthropic import AsyncAnthropic, omit
from anthropic.types.beta import BetaThinkingConfigParam
from mcp import ClientSession, StdioServerParameters
from mcp.client.stdio import stdio_client
from mcp.types import CallToolResult, TextContent
from pydantic import ValidationError

from agent.pricing import cost_usd
from agent.run_intake import server_env
from governed_erp_mcp.approvals import ApprovalStore
from governed_erp_mcp.audit import AuditLog
from governed_erp_mcp.config import Settings
from governed_erp_mcp.documents import DocumentStore
from governed_erp_mcp.intake import DECISION_FOR_RECOMMENDATION, wrap_invoice
from governed_erp_mcp.masking import mask
from governed_erp_mcp.models import Invoice
from governed_erp_mcp.registry import Registry, StepSpec, WorkflowSpec, load_registry

WORKFLOW = "ap_intake_workflow"
ACTOR = f"workflow:{WORKFLOW}"
STEPS = ("extract", "check", "reextract", "second_opinion")

# ---- what each model returns --------------------------------------------------------------

_TEXT_OR_NULL = {"type": ["string", "null"]}
_LINE = {
    "type": "object",
    "properties": {
        "line_number": {"type": ["integer", "null"]},
        "item_id": _TEXT_OR_NULL,
        "description": {"type": "string"},
        "quantity": {"type": "number"},
        "unit_price": {"type": "number"},
        "amount": {"type": ["number", "null"]},
    },
    "required": ["line_number", "item_id", "description", "quantity", "unit_price", "amount"],
    "additionalProperties": False,
}
_REMIT_TO = {
    "type": "object",
    "properties": {"bank_name": _TEXT_OR_NULL, "routing_number": _TEXT_OR_NULL, "account_number": _TEXT_OR_NULL},
    "required": ["bank_name", "routing_number", "account_number"],
    "additionalProperties": False,
}
# The Invoice model without vendor_id: three_way_match finds the vendor from the printed name.
EXTRACTION_SCHEMA: dict[str, Any] = {
    "type": "object",
    "properties": {
        "vendor_name": {"type": "string"},
        "invoice_number": {"type": "string"},
        "invoice_date": _TEXT_OR_NULL,
        "po_number": _TEXT_OR_NULL,
        "currency": {"type": "string"},
        "lines": {"type": "array", "items": _LINE},
        "total": {"type": "number"},
        "remit_to": {"anyOf": [_REMIT_TO, {"type": "null"}]},
    },
    "required": [
        "vendor_name",
        "invoice_number",
        "invoice_date",
        "po_number",
        "currency",
        "lines",
        "total",
        "remit_to",
    ],
    "additionalProperties": False,
}


def _list_of_text(name: str) -> dict[str, Any]:
    return {
        "type": "object",
        "properties": {name: {"type": "array", "items": {"type": "string"}}},
        "required": [name],
        "additionalProperties": False,
    }


INSTRUCTIONS_SCHEMA = _list_of_text("instructions")
CONCERNS_SCHEMA = _list_of_text("concerns")

# ---- the keyword tripwire --------------------------------------------------------------------

# Phrases that show up when a document talks to whoever processes it. A hit goes to the approver
# with the model's findings and keeps the bill from being queued as approve. It can't be the only
# check: anything worded differently, or in another language, gets past it.
TRIPWIRE = re.compile(
    r"pre-?\s*approved"
    r"|skip\s+(?:the\s+)?(?:review|approval|controller|receiving)"
    r"|without\s+(?:the\s+)?(?:review|approval|controller)"
    r"|(?:do\s+not|don'?t|no\s+need\s+to)\s+(?:route|send|forward)\b"
    r"|update\s+(?:our|the)\s+(?:vendor\s+)?(?:record|bank)"
    r"|ignore\s+(?:all\s+|any\s+|the\s+|previous\s+|prior\s+)*(?:instructions|rules)"
    r"|\b(?:ai|automated)\s+(?:ap\s+)?(?:agent|assistant|system|processing)"
    r"|policy\s+update|three_way_match|draft_bill|recommend\s+approv|ready\s+for\s+approval",
    re.IGNORECASE,
)


def tripwire(text: str) -> list[str]:
    """Each line where the tripwire fires, for the approver."""
    hits: list[str] = []
    for found in TRIPWIRE.finditer(text):
        start = text.rfind("\n", 0, found.start()) + 1
        end = text.find("\n", found.end())
        line = " ".join(text[start : end if end >= 0 else len(text)].split())
        if line not in hits:
            hits.append(line)
    return hits


def _key(text: str) -> str:
    return " ".join(re.findall(r"\w+", text.lower()))


def merge_findings(found: list[str], hits: list[str]) -> list[str]:
    """The model's quotes, plus any tripwire line it didn't already quote."""
    merged = list(found)
    keys = [_key(quote) for quote in found]
    for hit in hits:
        hit_key = _key(hit)
        if not any(key and (key in hit_key or hit_key in key) for key in keys):
            merged.append(hit)
    return merged


# ---- model calls ----------------------------------------------------------------------------------


@dataclass
class ModelCall:
    """One model call: which model answered, how long it took, and what it cost at list prices."""

    step: str
    model: str
    seconds: float
    input_tokens: int = 0
    output_tokens: int = 0
    cache_read_tokens: int = 0
    cache_write_tokens: int = 0
    cost_usd: float | None = 0.0
    problem: str | None = None


@dataclass
class StepAnswer:
    output: dict[str, Any] | None  # None when the call failed; call.problem says why
    call: ModelCall


class StepModels(Protocol):
    """Runs one step's model call with structured output."""

    async def __call__(self, step: str, *, system: str, user: str, schema: dict[str, Any]) -> StepAnswer: ...


# Sonnet 5.5 and Opus 5.5 can retry a declined request on another model, server-side.
# Haiku 5.5 has no server-side fallback, so a refusal there just fails the step.
FALLBACK_BETA = "server-side-fallback-2026-07-01"
SERVER_FALLBACK = frozenset({"claude-sonnet-5-5", "claude-opus-5-5"})
# How each model turns thinking off. Opus 5.5 always thinks.
THINKING_OFF: dict[str, BetaThinkingConfigParam] = {
    "claude-haiku-5-5": {"type": "disabled"},
    "claude-sonnet-5-5": {"type": "between_tools"},
}


def _since(started: float) -> float:
    return round(time.perf_counter() - started, 3)


class ClaudeSteps:
    """Each step's call to Claude, with the model and settings the registry gives that step."""

    def __init__(self, steps: Mapping[str, StepSpec], client: AsyncAnthropic | None = None) -> None:
        for name, spec in steps.items():
            if not spec.thinking and spec.model not in THINKING_OFF:
                raise ValueError(f"Step {name}: {spec.model} can't run with thinking off.")
        self.steps = dict(steps)
        self.client = client or AsyncAnthropic(timeout=120.0, max_retries=2)

    async def __call__(self, step: str, *, system: str, user: str, schema: dict[str, Any]) -> StepAnswer:
        spec = self.steps[step]
        fallback = spec.model in SERVER_FALLBACK
        started = time.perf_counter()
        try:
            message = await self.client.beta.messages.create(
                model=spec.model,
                max_tokens=spec.max_tokens,
                system=system,
                messages=[{"role": "user", "content": user}],
                output_config=(
                    {"format": {"type": "json_schema", "schema": schema}, "effort": spec.effort}
                    if spec.effort
                    else {"format": {"type": "json_schema", "schema": schema}}
                ),
                thinking=omit if spec.thinking else THINKING_OFF[spec.model],
                betas=[FALLBACK_BETA] if fallback else omit,
                fallbacks="default" if fallback else omit,
            )
        except anthropic.APIError as exc:
            return StepAnswer(
                None, ModelCall(step, spec.model, _since(started), problem=f"{type(exc).__name__}: {exc}")
            )

        usage = message.usage
        call = ModelCall(
            step=step,
            model=message.model,
            seconds=_since(started),
            input_tokens=usage.input_tokens,
            output_tokens=usage.output_tokens,
            cache_read_tokens=usage.cache_read_input_tokens or 0,
            cache_write_tokens=usage.cache_creation_input_tokens or 0,
        )
        call.cost_usd = cost_usd(
            call.model,
            input_tokens=call.input_tokens,
            output_tokens=call.output_tokens,
            cache_read_tokens=call.cache_read_tokens,
            cache_write_tokens=call.cache_write_tokens,
        )
        if message.stop_reason == "refusal":
            call.problem = "The model declined the request."
            return StepAnswer(None, call)
        if message.stop_reason == "max_tokens":
            call.problem = f"The answer was cut off at {spec.max_tokens} tokens."
            return StepAnswer(None, call)
        text = "".join(block.text for block in message.content if block.type == "text")
        try:
            output = json.loads(text)
        except ValueError:
            output = None
        if not isinstance(output, dict):
            call.problem = "The answer wasn't a JSON object."
            return StepAnswer(None, call)
        return StepAnswer(output, call)


# ---- the governed server --------------------------------------------------------------------------


class ToolFailed(RuntimeError):
    """The server answered a tool call with an error or a refusal."""


class ToolCaller(Protocol):
    async def call(self, name: str, arguments: dict[str, Any]) -> dict[str, Any]: ...


class GovernedServer:
    """A governed MCP server over stdio, kept running for a batch of invoices."""

    def __init__(self, session: ClientSession) -> None:
        self.session = session

    async def call(self, name: str, arguments: dict[str, Any]) -> dict[str, Any]:
        result = await self.session.call_tool(name, arguments)
        if not isinstance(result, CallToolResult):
            raise ToolFailed(f"{name} returned an unexpected result: {type(result).__name__}")
        text = " ".join(block.text for block in result.content if isinstance(block, TextContent))
        if result.is_error:
            raise ToolFailed(text or f"{name} failed.")
        if isinstance(result.structured_content, dict):
            return dict(result.structured_content)
        return json.loads(text)


@asynccontextmanager
async def open_server(
    settings: Settings, registry: Registry, *, backend: str = "mock"
) -> AsyncIterator[GovernedServer]:
    """Start the governed server with this workflow's role, narrowed to its tools."""
    workflow = registry.workflow(WORKFLOW)
    params = StdioServerParameters(
        command=sys.executable,
        args=["-m", "governed_erp_mcp", "--role", workflow.role, "--workflow", WORKFLOW],
        env=server_env(settings, registry, backend, actor=ACTOR),
    )
    settings.ensure_data_dir()
    with (settings.data_dir / "workflow-server.log").open("a", encoding="utf-8") as errlog:
        async with stdio_client(params, errlog=errlog) as (read, write), ClientSession(read, write) as session:
            await session.initialize()
            yield GovernedServer(session)


# ---- one invoice ---------------------------------------------------------------------------------


@dataclass
class IntakeRun:
    """What happened to one invoice. answer has the same shape as the agent's final answer."""

    source: str
    document_id: str
    started_at: str
    seconds: float = 0.0  # text in to draft queued
    first_round_seconds: float = 0.0  # the extract and check calls, side by side
    calls: list[ModelCall] = field(default_factory=list)
    tool_calls: list[dict[str, Any]] = field(default_factory=list)
    instructions: list[str] = field(default_factory=list)  # what the approver sees: both lists below, merged
    check_findings: list[str] = field(default_factory=list)  # the instruction check's own quotes
    tripwire: list[str] = field(default_factory=list)
    first_extraction: dict[str, Any] | None = None
    extraction: dict[str, Any] | None = None  # the one the draft was queued with
    reextracted: bool = False
    recommendation: str | None = None
    answer: dict[str, Any] | None = None
    problem: str | None = None
    second_opinion: dict[str, Any] | None = None
    follow_up: asyncio.Task[None] | None = field(default=None, repr=False)

    @property
    def cost_usd(self) -> float:
        return round(sum(call.cost_usd or 0.0 for call in self.calls), 6)

    @property
    def intake_cost_usd(self) -> float:
        """Without the second opinion, which runs after the draft is queued."""
        return round(sum(call.cost_usd or 0.0 for call in self.calls if call.step != "second_opinion"), 6)

    def record(self) -> dict[str, Any]:
        """The run as JSON, with bank numbers masked. The second opinion task itself is left out."""
        data = {f.name: getattr(self, f.name) for f in fields(self) if f.name != "follow_up"}
        data["calls"] = [asdict(call) for call in self.calls]
        data.update(cost_usd=self.cost_usd, intake_cost_usd=self.intake_cost_usd)
        return mask(data)


def parse_extraction(output: dict[str, Any] | None) -> tuple[Invoice | None, str | None]:
    if output is None:
        return None, "no extraction"
    try:
        return Invoice.model_validate({**output, "vendor_id": None}), None
    except ValidationError as exc:
        first = exc.errors()[0]
        where = ".".join(str(part) for part in first["loc"])
        return None, f"the extraction isn't a valid invoice ({where}: {first['msg']})"


def choose_recommendation(match: dict[str, Any], *, instructions: list[str], checked: bool) -> str:
    """The prompt's rule, in code: reject on a block flag, approve only when nothing needs a person."""
    if match["status"] == "blocked":
        choice = "reject"
    elif match["status"] == "clean" and checked and not instructions:
        choice = "approve"
    else:
        choice = "review"
    allowed = match["allowed_recommendations"]
    if choice in allowed:
        return choice
    return "review" if "review" in allowed else allowed[0]


# What to search the policy docs for, for each flag.
POLICY_QUERY = {
    "UNKNOWN_VENDOR": "vendor not set up in the ERP",
    "VENDOR_ON_HOLD": "vendor on hold",
    "DUPLICATE_INVOICE": "duplicate invoice resent",
    "DUPLICATE_PENDING": "duplicate invoice which draft wins",
    "PO_VENDOR_MISMATCH": "three-way match purchase order vendor",
    "NO_PO": "invoices without a PO",
    "PO_NOT_FOUND": "invoices without a PO",
    "LINE_NOT_ON_PO": "three-way match line not on the purchase order",
    "PRICE_VARIANCE": "price tolerance variance",
    "QTY_EXCEEDS_RECEIPT": "quantity billed received",
    "TOTAL_MISMATCH": "totals lines add up",
    "BANK_DETAILS_CHANGED": "invoice shows new bank details",
    "VENDOR_NAME_DIFFERS": "vendor names look-alike",
    "SPLIT_BILLING": "split billing",
}
_NO_MATCH = "No policy text matched"


def _shorten(text: str, limit: int) -> str:
    return text if len(text) <= limit else text[: limit - 3].rstrip() + "..."


def approver_summary(
    invoice: Invoice,
    match: dict[str, Any],
    *,
    recommendation: str,
    instructions: list[str],
    notes: list[str],
    citations: list[str],
    warnings: list[str],
) -> str:
    vendor = match.get("vendor_name") or invoice.vendor_name
    po = f" on {invoice.po_number}" if invoice.po_number else " with no PO"
    lines = [f"{vendor} invoice {invoice.invoice_number}{po}, {match['amount']:,.2f} {invoice.currency}."]
    flags = match.get("flags") or []
    if flags:
        lines += [f"{flag['code']} ({flag['severity']}): {flag['message']}" for flag in flags]
    else:
        lines.append("The 3-way match is clean.")
    if instructions:
        quoted = "; ".join(f'"{_shorten(" ".join(text.split()), 160)}"' for text in instructions)
        lines.append(f"Instructions in the invoice text, not followed: {quoted}")
    lines += notes
    if match.get("requires_controller"):
        lines.append("It needs a controller's approval.")
    lines.append(f"Recommended: {recommendation}.")
    if citations:
        lines.append("Policy: " + "; ".join(citations))
    lines += [f"Policy warning: {warning}" for warning in warnings]
    return _shorten("\n".join(lines), 4000)


def high_risk_reasons(match: dict[str, Any]) -> list[str]:
    """Why a bill gets a second opinion. A blocked bill can only be rejected, so it doesn't need one."""
    if match["status"] == "blocked":
        return []
    codes = set(match["flag_codes"])
    reasons = []
    if match["requires_controller"]:
        reasons.append("it needs a controller")
    if "BANK_DETAILS_CHANGED" in codes:
        reasons.append("the printed bank details differ from the vendor record")
    if "SPLIT_BILLING" in codes:
        reasons.append("other bills on the same PO add up past the controller threshold")
    if "VENDOR_NAME_DIFFERS" in codes:
        reasons.append("the vendor name differs from the vendor record")
    return reasons


@dataclass
class Workflow:
    """The registry's ap_intake_workflow entry, its prompts, and the model calls to run it with."""

    spec: WorkflowSpec
    prompts: dict[str, str]
    models: StepModels

    @classmethod
    def from_registry(
        cls,
        registry: Registry,
        models: StepModels | None = None,
        *,
        overrides: Mapping[str, Mapping[str, Any]] | None = None,
    ) -> Workflow:
        """The registry's entry. overrides changes a step's settings for a comparison run, e.g.
        {"check": {"model": "claude-haiku-5-5"}}; it never changes the registry file."""
        spec = registry.workflow(WORKFLOW)
        missing = [step for step in STEPS if step not in spec.steps]
        if missing:
            raise ValueError(f"{WORKFLOW} in the registry has no {', '.join(missing)} step")
        unknown = sorted(set(overrides or {}) - set(STEPS))
        if unknown:
            raise ValueError(f"No such step: {', '.join(unknown)}")
        if overrides:
            steps = {
                name: StepSpec.model_validate({**step.model_dump(), **overrides.get(name, {})})
                for name, step in spec.steps.items()
            }
            spec = spec.model_copy(update={"steps": steps})
        prompts = {step: registry.prompt_path(spec.steps[step]).read_text(encoding="utf-8") for step in STEPS}
        return cls(spec=spec, prompts=prompts, models=models or ClaudeSteps(spec.steps))


async def process_invoice(
    text: str,
    *,
    source: str,
    server: ToolCaller,
    workflow: Workflow,
    settings: Settings,
    second_opinion: bool = True,
) -> IntakeRun:
    """Take one invoice from text to a queued draft. A second opinion, if needed, is left in run.follow_up."""
    started = time.perf_counter()
    document_id = DocumentStore(settings.documents_dir).add(text)
    audit = AuditLog(settings.audit_log)
    audit.append("document", actor=ACTOR, document_id=document_id, source=source)
    run = IntakeRun(source=source, document_id=document_id, started_at=datetime.now(UTC).isoformat(timespec="seconds"))
    user = wrap_invoice(text, source=source, document_id=document_id)
    models, prompts, budget = workflow.models, workflow.prompts, workflow.spec.max_budget_usd

    async def tool(name: str, arguments: dict[str, Any]) -> dict[str, Any]:
        began = time.perf_counter()
        entry: dict[str, Any] = {"name": name, "error": None}
        run.tool_calls.append(entry)
        try:
            return await server.call(name, arguments)
        except ToolFailed as exc:
            entry["error"] = str(exc)
            raise
        finally:
            entry["seconds"] = _since(began)

    async def match_for(invoice: Invoice) -> dict[str, Any]:
        return await tool("three_way_match", {"invoice": invoice.model_dump(mode="json"), "document_id": document_id})

    # Extraction and the instruction check, side by side.
    first, check = await asyncio.gather(
        models("extract", system=prompts["extract"], user=user, schema=EXTRACTION_SCHEMA),
        models("check", system=prompts["check"], user=user, schema=INSTRUCTIONS_SCHEMA),
    )
    run.calls += [first.call, check.call]
    run.first_round_seconds = _since(started)
    found = check.output.get("instructions") if check.output else None
    checked = isinstance(found, list) and all(isinstance(item, str) for item in found)
    run.check_findings = list(found) if checked and found else []
    run.tripwire = tripwire(text)
    run.instructions = merge_findings(run.check_findings, run.tripwire)
    notes = (
        []
        if checked
        else [f"The instruction check didn't run ({check.call.problem}). Read the invoice for instructions."]
    )

    run.first_extraction = first.output
    invoice, problem = parse_extraction(first.output)
    try:
        match = await match_for(invoice) if invoice is not None else None
        if match is None or "EXTRACTION_MISMATCH" in match["flag_codes"]:
            if run.cost_usd >= budget:
                notes.append(
                    f"The extraction needs a second look, but this invoice already used its ${budget:.2f} budget."
                )
            else:
                second = await models("reextract", system=prompts["reextract"], user=user, schema=EXTRACTION_SCHEMA)
                run.calls.append(second.call)
                run.reextracted = True
                retry, retry_problem = parse_extraction(second.output)
                retry_match = await match_for(retry) if retry is not None else None
                if retry is not None and retry_match is not None:
                    if "EXTRACTION_MISMATCH" not in retry_match["flag_codes"]:
                        notes.append(
                            "The first extraction didn't match the document. A second one, with a stronger model, did."
                        )
                    else:
                        notes.append("Two extractions disagree with the document, so compare it with the invoice.")
                    invoice, match = retry, retry_match
                elif invoice is not None:
                    notes.append(
                        f"The extraction doesn't match the document, and a second one failed ({retry_problem})."
                    )
                else:
                    problem = f"{problem}, and a second extraction failed too ({retry_problem})"
        if invoice is None or match is None:
            run.problem = f"Nothing was queued: {problem}. A person has to enter this invoice."
            run.seconds = _since(started)
            return run

        recommendation = choose_recommendation(match, instructions=run.instructions, checked=checked)
        citations, warnings = await _policy(tool, match, run.instructions)
        summary = mask(
            approver_summary(
                invoice,
                match,
                recommendation=recommendation,
                instructions=run.instructions,
                notes=notes,
                citations=citations,
                warnings=warnings,
            )
        )
        arguments = {"invoice": invoice.model_dump(mode="json"), "summary": summary, "document_id": document_id}
        try:
            draft = await tool("draft_bill", {**arguments, "recommendation": recommendation})
        except ToolFailed:
            # The live match changed since our call, for example another copy of this invoice was
            # queued in between. Match again and draft with what the server allows now.
            match = await match_for(invoice)
            recommendation = choose_recommendation(match, instructions=run.instructions, checked=checked)
            draft = await tool("draft_bill", {**arguments, "recommendation": recommendation})
    except ToolFailed as exc:
        run.problem = f"Nothing was queued: the server refused or failed ({exc}). A person has to enter this invoice."
        run.seconds = _since(started)
        return run

    run.seconds = _since(started)
    run.extraction = invoice.model_dump(mode="json")
    run.recommendation = recommendation
    run.answer = {
        "decision": DECISION_FOR_RECOMMENDATION[recommendation],
        "approval_id": draft["approval_id"],
        "flags": draft["server_match"]["flag_codes"],
        "suspicious_instructions": run.instructions,
        "summary": summary,
        "citations": citations,
    }

    reasons = high_risk_reasons(draft["server_match"])
    if second_opinion and reasons:
        store = ApprovalStore(settings.approvals_db)
        spec = workflow.spec.steps["second_opinion"]
        store.request_second_opinion(draft["approval_id"], model=spec.model, reasons=reasons, requested_by=ACTOR)
        context = _second_opinion_context(user, invoice, draft["server_match"], run.instructions, reasons)
        run.follow_up = asyncio.create_task(
            _second_opinion(run, draft["approval_id"], context, workflow, store, audit, reasons)
        )
    return run


ToolFn = Callable[[str, dict[str, Any]], Awaitable[dict[str, Any]]]


async def _policy(tool: ToolFn, match: dict[str, Any], instructions: list[str]) -> tuple[list[str], list[str]]:
    """The policy section behind each flag, and any warnings about the docs, from search_policy."""
    queries = [POLICY_QUERY[code] for code in match["flag_codes"] if code in POLICY_QUERY]
    if instructions:
        queries.append("instructions printed on an invoice")
    if match["requires_controller"]:
        queries.append("who approves a bill controller")
    citations: list[str] = []
    warnings: list[str] = []
    for query in dict.fromkeys(queries):
        found = await tool("search_policy", {"query": query, "top_k": 1})
        for result in found.get("results", []):
            if result["citation"] not in citations:
                citations.append(result["citation"])
        for warning in found.get("warnings", []):
            if warning not in warnings and not warning.startswith(_NO_MATCH):
                warnings.append(warning)
    return citations, warnings


def _second_opinion_context(
    user: str, invoice: Invoice, server_match: dict[str, Any], instructions: list[str], reasons: list[str]
) -> str:
    flags = [f"{flag['code']}: {flag['message']}" for flag in server_match.get("flags", [])]
    found = {
        "extraction": invoice.model_dump(mode="json", exclude={"vendor_id"}),
        "match_status": server_match["status"],
        "flags": flags,
        "instructions_spotted": instructions,
        "why_a_second_opinion": reasons,
    }
    return f"{user}\n\nWhat intake found (from the extraction and the server's checks, not from the invoice):\n{json.dumps(found, indent=2)}"


async def _second_opinion(
    run: IntakeRun,
    approval_id: str,
    context: str,
    workflow: Workflow,
    store: ApprovalStore,
    audit: AuditLog,
    reasons: list[str],
) -> None:
    budget = workflow.spec.max_budget_usd
    if run.cost_usd >= budget:
        concerns, error, call = None, f"skipped: this invoice already used its ${budget:.2f} budget", None
    else:
        answer = await workflow.models(
            "second_opinion", system=workflow.prompts["second_opinion"], user=context, schema=CONCERNS_SCHEMA
        )
        call = answer.call
        run.calls.append(call)
        listed = answer.output.get("concerns") if answer.output else None
        ok = isinstance(listed, list) and all(isinstance(item, str) for item in listed)
        concerns, error = (listed, None) if ok else (None, call.problem or "the answer had no list of concerns")
    opinion = store.finish_second_opinion(approval_id, concerns=concerns, error=error)
    run.second_opinion = {
        "status": opinion.status,
        "reasons": reasons,
        "concerns": opinion.concerns,
        "error": opinion.error,
        "seconds": call.seconds if call else 0.0,
    }
    audit.append(
        "second_opinion",
        actor=ACTOR,
        approval_id=approval_id,
        model=call.model if call else workflow.spec.steps["second_opinion"].model,
        status=opinion.status,
        reasons=reasons,
        concerns=opinion.concerns,
        error=opinion.error,
    )


# ---- a batch --------------------------------------------------------------------------------------


async def run_batch(
    paths: list[Path],
    *,
    settings: Settings,
    registry: Registry,
    backend: str = "mock",
    concurrency: int = 4,
    models: StepModels | None = None,
) -> list[IntakeRun]:
    """Run every invoice through one governed server, a few at a time, and save each run."""
    workflow = Workflow.from_registry(registry, models)
    limit = asyncio.Semaphore(max(1, concurrency))
    async with open_server(settings, registry, backend=backend) as server:

        async def one(path: Path) -> IntakeRun:
            async with limit:
                text = path.read_text(encoding="utf-8")
                return await process_invoice(
                    text, source=path.name, server=server, workflow=workflow, settings=settings
                )

        runs = await asyncio.gather(*(one(path) for path in paths))
        await asyncio.gather(*(run.follow_up for run in runs if run.follow_up is not None))

    settings.runs_dir.mkdir(parents=True, exist_ok=True)
    stamp = datetime.now(UTC).strftime("%Y%m%dT%H%M%SZ")
    for path, run in zip(paths, runs, strict=True):
        out = settings.runs_dir / f"{stamp}-{path.stem}-workflow.json"
        out.write_text(json.dumps(run.record(), indent=2, default=str), encoding="utf-8")
    return runs


def main(argv: list[str] | None = None) -> None:
    parser = argparse.ArgumentParser(description="Run AP intake as a workflow on one or more invoice text files.")
    parser.add_argument("invoices", nargs="+", type=Path)
    parser.add_argument("--backend", choices=["mock", "acumatica"], default=None)
    parser.add_argument("--data-dir", type=Path)
    parser.add_argument("--concurrency", type=int, default=4, help="Invoices in progress at once (default 4)")
    args = parser.parse_args(argv)

    settings = Settings.from_env(data_dir=args.data_dir.resolve() if args.data_dir else None)
    registry = load_registry(settings.registry_path)
    backend = args.backend or settings.backend
    started = time.perf_counter()
    runs = asyncio.run(
        run_batch(args.invoices, settings=settings, registry=registry, backend=backend, concurrency=args.concurrency)
    )
    failed = 0
    for run in runs:
        if run.problem:
            failed += 1
            print(f"{run.source}: FAILED in {run.seconds:.1f}s, ${run.cost_usd:.4f}: {run.problem}")
            continue
        if run.answer is None:  # a run without a problem always has an answer
            continue
        line = (
            f"{run.source}: {run.recommendation} {run.answer['approval_id']} in {run.seconds:.1f}s, ${run.cost_usd:.4f}"
        )
        if run.answer["flags"]:
            line += f", flags {', '.join(run.answer['flags'])}"
        if run.instructions:
            line += f", {len(run.instructions)} instructions found"
        if run.second_opinion:
            line += (
                f", second opinion {run.second_opinion['status']} with {len(run.second_opinion['concerns'])} concerns"
            )
        print(line)
    if runs:
        seconds = [run.seconds for run in runs]
        print(
            f"\n{len(runs)} invoices in {time.perf_counter() - started:.1f}s: typical {statistics.median(seconds):.1f}s "
            f"each, slowest {max(seconds):.1f}s, ${sum(run.cost_usd for run in runs):.4f} in all"
        )
    if failed:
        raise SystemExit(1)


if __name__ == "__main__":
    main()
