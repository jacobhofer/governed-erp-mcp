from __future__ import annotations

import copy
from pathlib import Path

import pytest
import yaml

from governed_erp_mcp.registry import RegistryError, load_registry, parse_registry
from governed_erp_mcp.server import make_tools

REGISTRY = Path(__file__).resolve().parents[1] / "registry.yaml"


@pytest.fixture
def raw() -> dict:
    return yaml.safe_load(REGISTRY.read_text(encoding="utf-8"))


def test_registry_loads(registry):
    assert registry.version == 1
    assert set(registry.roles) == {"ap_agent", "support_agent"}
    assert set(registry.approvers) == {"ap_clerk", "controller"}
    assert registry.controls.price_tolerance_pct == 2.0
    assert registry.controls.controller_threshold_usd == 5000


def test_every_tool_has_owner_access_roles_and_approval(registry):
    for tool in registry.tools.values():
        assert tool.owner
        assert tool.access in {"read", "write"}
        assert tool.roles
        assert tool.approval in {"none", "human"}


def test_draft_bill_is_the_only_write_tool_and_needs_a_person(registry):
    writes = [t for t in registry.tools.values() if t.access == "write"]
    assert [t.name for t in writes] == ["draft_bill"]
    assert writes[0].approval == "human"


def test_role_tool_sets(registry):
    ap = {t.name for t in registry.tools_for_role("ap_agent")}
    support = {t.name for t in registry.tools_for_role("support_agent")}
    assert ap == {
        "find_vendor",
        "get_purchase_order",
        "find_bills",
        "three_way_match",
        "search_policy",
        "get_approval_status",
        "draft_bill",
    }
    assert support == {"find_vendor", "get_purchase_order", "search_policy"}


def test_unknown_role_is_refused(registry):
    with pytest.raises(RegistryError, match="Unknown role"):
        registry.tools_for_role("admin")


def test_write_tool_without_human_approval_is_refused(raw):
    bad = copy.deepcopy(raw)
    bad["tools"]["draft_bill"]["approval"] = "none"
    with pytest.raises(RegistryError, match="write tools must require human approval"):
        parse_registry(bad, REGISTRY)


def test_new_write_tool_without_approval_is_refused(raw):
    bad = copy.deepcopy(raw)
    bad["tools"]["post_bill"] = {
        "description": "Post a bill",
        "owner": "ap-operations",
        "access": "write",
        "roles": ["ap_agent"],
        "approval": "none",
    }
    with pytest.raises(RegistryError, match="post_bill: write tools must require human approval"):
        parse_registry(bad, REGISTRY)


def test_workflow_using_a_tool_its_role_cannot_call_is_refused(raw):
    bad = copy.deepcopy(raw)
    bad["workflows"]["ap_intake"]["role"] = "support_agent"
    with pytest.raises(RegistryError, match="role 'support_agent' is not allowed to call 'draft_bill'"):
        parse_registry(bad, REGISTRY)


def test_workflow_with_unknown_tool_is_refused(raw):
    bad = copy.deepcopy(raw)
    bad["workflows"]["ap_intake"]["tools"].append("post_bill")
    with pytest.raises(RegistryError, match="tool 'post_bill' is not in the registry"):
        parse_registry(bad, REGISTRY)


def test_tool_with_undefined_role_is_refused(raw):
    bad = copy.deepcopy(raw)
    bad["tools"]["find_vendor"]["roles"].append("intern")
    with pytest.raises(RegistryError, match="role 'intern' is not defined"):
        parse_registry(bad, REGISTRY)


def test_mcp_role_cannot_double_as_approver(raw):
    bad = copy.deepcopy(raw)
    bad["approvers"]["ap_agent"] = {"description": "sneaky"}
    with pytest.raises(RegistryError, match="both an MCP role and a human approver"):
        parse_registry(bad, REGISTRY)


def test_missing_owner_is_refused(raw):
    bad = copy.deepcopy(raw)
    del bad["tools"]["find_bills"]["owner"]
    with pytest.raises(RegistryError, match=r"tools\.find_bills\.owner"):
        parse_registry(bad, REGISTRY)


def test_all_problems_are_reported_together(raw):
    bad = copy.deepcopy(raw)
    bad["tools"]["draft_bill"]["approval"] = "none"
    bad["workflows"]["ap_intake"]["tools"].append("post_bill")
    with pytest.raises(RegistryError) as info:
        parse_registry(bad, REGISTRY)
    assert "draft_bill" in str(info.value) and "post_bill" in str(info.value)


def test_ap_intake_workflow(registry):
    wf = registry.workflow("ap_intake")
    assert wf.role == "ap_agent"
    assert wf.model == "claude-sonnet-5-5"
    assert "draft_bill" in wf.tools
    assert "get_approval_status" not in wf.tools  # narrower than the role
    assert wf.max_budget_usd > 0


def test_registry_and_implementations_agree(services):
    assert set(make_tools(services)) == set(services.registry.tools)


def test_missing_file(tmp_path):
    with pytest.raises(RegistryError, match="not found"):
        load_registry(tmp_path / "nope.yaml")


def test_workflow_is_an_agent_or_steps_not_both(raw):
    both = copy.deepcopy(raw)
    both["workflows"]["ap_intake_workflow"]["model"] = "claude-sonnet-5-5"
    with pytest.raises(RegistryError, match="sets the model and prompt on each step"):
        parse_registry(both, REGISTRY)
    neither = copy.deepcopy(raw)
    del neither["workflows"]["ap_intake"]["model"]
    with pytest.raises(RegistryError, match="an agent workflow needs a model and a prompt"):
        parse_registry(neither, REGISTRY)


def test_step_effort_must_be_a_real_level(raw):
    bad = copy.deepcopy(raw)
    bad["workflows"]["ap_intake_workflow"]["steps"]["check"]["effort"] = "turbo"
    with pytest.raises(RegistryError, match=r"steps\.check\.effort"):
        parse_registry(bad, REGISTRY)


def test_a_workflow_that_runs_in_code_has_no_single_prompt(registry):
    with pytest.raises(RegistryError, match="each of its steps has its own prompt"):
        registry.prompt_path(registry.workflow("ap_intake_workflow"))
