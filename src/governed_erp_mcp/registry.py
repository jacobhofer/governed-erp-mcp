"""Tool registry: who may call what, who owns it, and what needs a person.

The registry is the single place that decides which tools exist for which
role. The loader refuses a registry that:

  * has a write tool whose approval rule is not "human"
  * gives a tool to a role that is not defined
  * has a workflow that uses a tool its role is not allowed to call
  * lets an MCP role double as a human approver role

A workflow is either an agent loop (one model with a prompt and the tools) or a
workflow that code runs (steps, each one model call with its own prompt and no tools).
"""

from __future__ import annotations

from datetime import date
from pathlib import Path
from typing import Any, Literal

import yaml
from pydantic import BaseModel, Field, ValidationError, model_validator


class RegistryError(ValueError):
    """The registry file is invalid. The message lists every problem found."""


class ToolSpec(BaseModel):
    name: str
    description: str
    owner: str = Field(min_length=1)
    access: Literal["read", "write"]
    roles: list[str] = Field(min_length=1)
    approval: Literal["none", "human"]


class RoleSpec(BaseModel):
    name: str
    description: str = ""


class ApproverSpec(BaseModel):
    name: str
    description: str = ""
    over_threshold: bool = False


class Controls(BaseModel):
    price_tolerance_pct: float = Field(default=2.0, gt=0)
    controller_threshold_usd: float = Field(default=5000.0, gt=0)


Effort = Literal["low", "medium", "high", "xhigh", "max"]


class StepSpec(BaseModel):
    """One model call in a workflow that code runs. The model gets no tools."""

    model: str = Field(min_length=1)
    prompt: str = Field(min_length=1)
    effort: Effort | None = None
    thinking: bool = True
    max_tokens: int = Field(default=4000, gt=0)


class WorkflowSpec(BaseModel):
    name: str
    description: str = ""
    owner: str = Field(min_length=1)
    role: str
    model: str | None = Field(default=None, min_length=1)  # an agent loop's model
    prompt: str | None = Field(default=None, min_length=1)  # an agent loop's system prompt
    steps: dict[str, StepSpec] = Field(default_factory=dict)  # a workflow that code runs
    tools: list[str] = Field(min_length=1)
    max_budget_usd: float = Field(gt=0)
    max_turns: int = Field(default=20, gt=0)
    review_by: date

    @model_validator(mode="after")
    def _agent_or_steps(self) -> WorkflowSpec:
        if self.steps and (self.model is not None or self.prompt is not None):
            raise ValueError("a workflow with steps sets the model and prompt on each step, not on the workflow")
        if not self.steps and (self.model is None or self.prompt is None):
            raise ValueError("an agent workflow needs a model and a prompt; a workflow that code runs needs steps")
        return self

    @property
    def runs_in_code(self) -> bool:
        return bool(self.steps)

    def past_review(self, today: date) -> bool:
        return today > self.review_by


class Registry(BaseModel):
    path: Path
    version: int
    controls: Controls
    roles: dict[str, RoleSpec]
    approvers: dict[str, ApproverSpec]
    tools: dict[str, ToolSpec]
    workflows: dict[str, WorkflowSpec]

    @property
    def base_dir(self) -> Path:
        return self.path.parent

    def tools_for_role(self, role: str) -> list[ToolSpec]:
        if role not in self.roles:
            known = ", ".join(sorted(self.roles))
            raise RegistryError(f"Unknown role {role!r}. Roles in the registry: {known}")
        return [tool for tool in self.tools.values() if role in tool.roles]

    def allows(self, role: str, tool: str) -> bool:
        spec = self.tools.get(tool)
        return spec is not None and role in spec.roles

    def workflow(self, name: str) -> WorkflowSpec:
        if name not in self.workflows:
            raise RegistryError(f"Unknown workflow {name!r}")
        return self.workflows[name]

    def prompt_path(self, item: WorkflowSpec | StepSpec) -> Path:
        """The prompt file of an agent workflow, or of one step of a workflow that code runs."""
        if item.prompt is None:
            raise RegistryError("This workflow runs in code, so each of its steps has its own prompt.")
        return (self.base_dir / item.prompt).resolve()


def _named(section: Any, label: str, problems: list[str]) -> dict[str, dict[str, Any]]:
    if section is None:
        return {}
    if not isinstance(section, dict):
        problems.append(f"'{label}' must be a mapping")
        return {}
    out: dict[str, dict[str, Any]] = {}
    for name, body in section.items():
        if body is None:
            body = {}
        if not isinstance(body, dict):
            problems.append(f"{label}.{name} must be a mapping")
            continue
        out[str(name)] = {**body, "name": str(name)}
    return out


def _parse(model: type[BaseModel], data: dict[str, Any], where: str, problems: list[str]) -> Any:
    try:
        return model.model_validate(data)
    except ValidationError as exc:
        for err in exc.errors():
            loc = ".".join(str(part) for part in err["loc"])
            problems.append(f"{where}.{loc}: {err['msg']}" if loc else f"{where}: {err['msg']}")
        return None


def parse_registry(raw: Any, path: Path) -> Registry:
    problems: list[str] = []
    if not isinstance(raw, dict):
        raise RegistryError(f"{path}: expected a mapping at the top level")

    version = raw.get("version")
    if version != 1:
        problems.append(f"version must be 1, got {version!r}")

    controls = _parse(Controls, raw.get("controls") or {}, "controls", problems)

    roles = {
        n: _parse(RoleSpec, b, f"roles.{n}", problems) for n, b in _named(raw.get("roles"), "roles", problems).items()
    }
    approvers = {
        n: _parse(ApproverSpec, b, f"approvers.{n}", problems)
        for n, b in _named(raw.get("approvers"), "approvers", problems).items()
    }
    tools = {
        n: _parse(ToolSpec, b, f"tools.{n}", problems) for n, b in _named(raw.get("tools"), "tools", problems).items()
    }
    workflows = {
        n: _parse(WorkflowSpec, b, f"workflows.{n}", problems)
        for n, b in _named(raw.get("workflows"), "workflows", problems).items()
    }

    if not roles:
        problems.append("no roles defined")
    if not tools:
        problems.append("no tools defined")

    for name in sorted(set(roles) & set(approvers)):
        problems.append(f"{name!r} is both an MCP role and a human approver role; keep them separate")

    for name, tool in tools.items():
        if tool is None:
            continue
        for role in tool.roles:
            if role not in roles:
                problems.append(f"tools.{name}: role {role!r} is not defined under roles")
        if tool.access == "write" and tool.approval != "human":
            problems.append(
                f"tools.{name}: write tools must require human approval (approval: human), got {tool.approval!r}"
            )

    for name, wf in workflows.items():
        if wf is None:
            continue
        if wf.role not in roles:
            problems.append(f"workflows.{name}: role {wf.role!r} is not defined under roles")
            continue
        for tool_name in wf.tools:
            tool = tools.get(tool_name)
            if tool_name not in tools:
                problems.append(f"workflows.{name}: tool {tool_name!r} is not in the registry")
            elif tool is not None and wf.role not in tool.roles:
                problems.append(f"workflows.{name}: role {wf.role!r} is not allowed to call {tool_name!r}")

    if problems:
        raise RegistryError(f"{path} is invalid:\n  - " + "\n  - ".join(problems))

    return Registry(
        path=path,
        version=1,
        controls=controls,
        roles=roles,
        approvers=approvers,
        tools=tools,
        workflows=workflows,
    )


def load_registry(path: Path | str) -> Registry:
    path = Path(path).resolve()
    if not path.is_file():
        raise RegistryError(f"Registry file not found: {path}")
    with path.open(encoding="utf-8") as handle:
        raw = yaml.safe_load(handle)
    return parse_registry(raw, path)
