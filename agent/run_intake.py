"""Run the AP intake agent on invoices with the Claude Agent SDK.

    python -m agent.run_intake samples/invoices/clean__email.txt
    python -m agent.run_intake samples/invoices/*.txt --data-dir data

Everything about the agent comes from the registry's ap_intake workflow: model,
prompt file, tools, turn limit and budget. The agent gets the governed MCP
server over stdio and nothing else:

  * built-in tools off (tools=[]), strict_mcp_config=True, setting_sources=[]
  * allowed_tools is the workflow's tools plus StructuredOutput, the SDK's tool
    for returning the JSON answer; permission_mode "dontAsk" denies anything
    else without asking
  * a PreToolUse hook denies any tool outside the registry, as a second check
  * max_budget_usd and max_turns from the registry
  * output_format with the JSON schema for the final answer

Before the agent starts, the runner stores the invoice text as a source document
and gives the agent its document_id, so the server can check the extraction.

Each run's tool calls, turns, cost and answer are saved to data/runs/. A run that
fails (turn limit, budget, API or sign-in error) is saved too, with the error, and
the rest of the batch still runs.
Needs a Claude API key in the environment or a Claude Code login. Tests do not call the model.
"""

from __future__ import annotations

import argparse
import asyncio
import json
import os
import sys
import time
from collections.abc import AsyncIterator, Callable
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

from claude_agent_sdk import (
    AssistantMessage,
    ClaudeAgentOptions,
    ClaudeSDKError,
    HookMatcher,
    ResultError,
    ResultMessage,
    ToolResultBlock,
    ToolUseBlock,
    UserMessage,
    query,
)
from claude_agent_sdk.types import McpStdioServerConfig

from governed_erp_mcp.audit import AuditLog
from governed_erp_mcp.config import Settings
from governed_erp_mcp.documents import DocumentStore
from governed_erp_mcp.intake import INTAKE_OUTPUT_SCHEMA, wrap_invoice
from governed_erp_mcp.masking import mask
from governed_erp_mcp.registry import Registry, WorkflowSpec, load_registry

WORKFLOW = "ap_intake"
SERVER_NAME = "erp"
# The SDK adds this tool when output_format is set, and the model calls it to return
# the JSON answer. It reads and changes nothing. Built-in tools are off, so the name
# can't mean anything else.
OUTPUT_TOOL = "StructuredOutput"


def mcp_tool_names(workflow: WorkflowSpec) -> list[str]:
    """Agent SDK names for the workflow's tools: mcp__<server>__<tool>."""
    return [f"mcp__{SERVER_NAME}__{tool}" for tool in workflow.tools]


def allowed_tool_names(workflow: WorkflowSpec) -> list[str]:
    """Everything the agent may call: the workflow's MCP tools and the SDK's output tool."""
    return [*mcp_tool_names(workflow), OUTPUT_TOOL]


def make_registry_guard(allowed: set[str], workflow: str = WORKFLOW) -> Callable[..., Any]:
    """PreToolUse hook: deny any tool that is not in the workflow's registry entry."""

    async def guard(input_data: dict[str, Any], tool_use_id: str | None, context: Any) -> dict[str, Any]:
        name = input_data.get("tool_name", "")
        if name in allowed:
            return {}
        return {
            "hookSpecificOutput": {
                "hookEventName": "PreToolUse",
                "permissionDecision": "deny",
                "permissionDecisionReason": f"{name} is not in the {workflow} workflow in registry.yaml.",
            }
        }

    return guard


def server_env(
    settings: Settings, registry: Registry, backend: str, *, actor: str = f"agent:{WORKFLOW}"
) -> dict[str, str]:
    """The governed server's settings: the same data, registry and policy docs as this runner."""
    env = {
        "GEM_DATA_DIR": str(settings.data_dir),
        "GEM_BACKEND": backend,
        "GEM_REGISTRY": str(registry.path),
        "GEM_KNOWLEDGE_DIR": str(settings.knowledge_dir),
        "GEM_ACTOR": actor,
    }
    if settings.today_override:
        env["GEM_TODAY"] = settings.today_override.isoformat()
    if backend == "acumatica":
        env.update({k: v for k, v in os.environ.items() if k.startswith("GEM_ACUMATICA_")})
    return env


def build_options(settings: Settings, registry: Registry, *, backend: str = "mock") -> ClaudeAgentOptions:
    workflow = registry.workflow(WORKFLOW)
    prompt_path = registry.prompt_path(workflow)
    allowed = allowed_tool_names(workflow)
    server: McpStdioServerConfig = {
        "type": "stdio",
        "command": sys.executable,
        "args": ["-m", "governed_erp_mcp", "--role", workflow.role, "--workflow", WORKFLOW],
        "env": server_env(settings, registry, backend),
    }
    return ClaudeAgentOptions(
        model=workflow.model,
        system_prompt=prompt_path.read_text(encoding="utf-8"),
        mcp_servers={SERVER_NAME: server},
        tools=[],
        strict_mcp_config=True,
        setting_sources=[],
        allowed_tools=allowed,
        permission_mode="dontAsk",
        hooks={"PreToolUse": [HookMatcher(matcher=None, hooks=[make_registry_guard(set(allowed))])]},
        max_budget_usd=workflow.max_budget_usd,
        max_turns=workflow.max_turns,
        output_format={"type": "json_schema", "schema": INTAKE_OUTPUT_SCHEMA},
    )


async def collect_run(messages: AsyncIterator[Any], record: dict[str, Any]) -> dict[str, Any]:
    """Fold the SDK message stream into a run record: tool calls, errors, turns, cost, answer."""
    calls: dict[str, dict[str, Any]] = {}
    async for message in messages:
        if isinstance(message, AssistantMessage):
            for block in message.content:
                if isinstance(block, ToolUseBlock):
                    call = {"id": block.id, "name": block.name, "input": mask(block.input), "is_error": None}
                    calls[block.id] = call
                    record["tool_calls"].append(call)
        elif isinstance(message, UserMessage) and isinstance(message.content, list):
            for block in message.content:
                if isinstance(block, ToolResultBlock) and block.tool_use_id in calls:
                    calls[block.tool_use_id]["is_error"] = bool(block.is_error)
        elif isinstance(message, ResultMessage):
            record.update(
                subtype=message.subtype,
                is_error=message.is_error,
                turns=message.num_turns,
                cost_usd=message.total_cost_usd,
                duration_ms=message.duration_ms,
                usage=message.usage,
                permission_denials=mask(message.permission_denials or []),
                answer=mask(message.structured_output) if message.structured_output is not None else None,
                result_text=mask(message.result) if message.result else None,
                errors=message.errors,
            )
    return record


def describe_error(exc: ClaudeSDKError) -> dict[str, Any]:
    error: dict[str, Any] = {"type": type(exc).__name__, "message": mask(str(exc))}
    if isinstance(exc, ResultError):
        error.update(subtype=exc.subtype, terminal_reason=exc.terminal_reason)
    return error


async def run_intake(
    invoice_path: Path,
    *,
    settings: Settings,
    registry: Registry,
    backend: str = "mock",
    query_fn: Callable[..., AsyncIterator[Any]] = query,
) -> dict[str, Any]:
    options = build_options(settings, registry, backend=backend)
    text = invoice_path.read_text(encoding="utf-8")
    # This runner is the intake: it stores the text before the agent sees it, so the server can
    # check the agent's extraction against what was actually received.
    document_id = DocumentStore(settings.documents_dir).add(text)
    AuditLog(settings.audit_log).append(
        "document", actor=f"intake:{WORKFLOW}", document_id=document_id, source=invoice_path.name
    )
    record: dict[str, Any] = {
        "workflow": WORKFLOW,
        "model": options.model,
        "invoice": str(invoice_path),
        "document_id": document_id,
        "started_at": datetime.now(UTC).isoformat(timespec="seconds"),
        "max_budget_usd": options.max_budget_usd,
        "tool_calls": [],
    }
    prompt = wrap_invoice(text, source=invoice_path.name, document_id=document_id)
    started = time.monotonic()
    try:
        await collect_run(query_fn(prompt=prompt, options=options), record)
    except ClaudeSDKError as exc:
        # The CLI reports a failed run as an error result, then exits non-zero and the
        # SDK raises. Keep what was collected so the run is still saved.
        record["error"] = describe_error(exc)
    record["wall_s"] = round(time.monotonic() - started, 2)

    settings.runs_dir.mkdir(parents=True, exist_ok=True)
    stamp = datetime.now(UTC).strftime("%Y%m%dT%H%M%SZ")
    out = settings.runs_dir / f"{stamp}-{invoice_path.stem}.json"
    out.write_text(json.dumps(record, indent=2, default=str), encoding="utf-8")
    record["saved_to"] = str(out)
    return record


def run_problem(record: dict[str, Any]) -> str | None:
    """Why a run didn't produce a usable answer, or None if it did."""
    if record.get("error"):
        return record["error"]["message"]
    if record.get("is_error"):
        return f"The run ended with an error result: {record.get('result_text') or record.get('subtype')}"
    if record.get("answer") is None:
        return f"No structured answer. Final text: {record.get('result_text') or '(none)'}"
    return None


def main(argv: list[str] | None = None) -> None:
    parser = argparse.ArgumentParser(description="Run the AP intake agent on one or more invoice text files.")
    parser.add_argument("invoices", nargs="+", type=Path)
    parser.add_argument("--backend", choices=["mock", "acumatica"], default=None)
    parser.add_argument("--data-dir", type=Path)
    args = parser.parse_args(argv)

    settings = Settings.from_env(data_dir=args.data_dir.resolve() if args.data_dir else None)
    registry = load_registry(settings.registry_path)
    backend = args.backend or settings.backend
    failed = 0
    for path in args.invoices:
        record = asyncio.run(run_intake(path, settings=settings, registry=registry, backend=backend))
        problem = run_problem(record)
        cost = record.get("cost_usd")
        status = "FAILED" if problem else "ok"
        print(f"{path.name}: {status} turns={record.get('turns')} cost=${cost or 0:.4f} saved={record['saved_to']}")
        if problem:
            failed += 1
            print(f"  {problem}")
        else:
            print(json.dumps(record["answer"], indent=2))
    if failed:
        raise SystemExit(1)


if __name__ == "__main__":
    main()
