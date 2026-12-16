from __future__ import annotations

import os
from datetime import date
from pathlib import Path

import pytest

from governed_erp_mcp.approvals import ApprovalStore
from governed_erp_mcp.audit import AuditLog
from governed_erp_mcp.config import PROJECT_ROOT, Settings
from governed_erp_mcp.erp.mock import MockERP
from governed_erp_mcp.erp.seed import seed_mock_erp
from governed_erp_mcp.matching import MatchConfig
from governed_erp_mcp.models import Invoice
from governed_erp_mcp.registry import load_registry
from governed_erp_mcp.server import Services
from tests.helpers import make_invoice

TODAY = date(2026, 12, 15)


@pytest.fixture(autouse=True)
def _clean_env(monkeypatch: pytest.MonkeyPatch) -> None:
    """Tests never read the developer's own GEM_* or Acumatica settings."""
    for key in list(os.environ):
        if key.startswith("GEM_"):
            monkeypatch.delenv(key, raising=False)


@pytest.fixture
def anyio_backend() -> str:
    return "asyncio"


@pytest.fixture
def settings(tmp_path: Path) -> Settings:
    return Settings(
        data_dir=tmp_path / "data",
        backend="mock",
        role="ap_agent",
        actor=None,
        today_override=TODAY,
        registry_path=PROJECT_ROOT / "registry.yaml",
        knowledge_dir=PROJECT_ROOT / "knowledge",
    )


@pytest.fixture
def registry(settings: Settings):
    return load_registry(settings.registry_path)


@pytest.fixture
def erp(settings: Settings) -> MockERP:
    settings.ensure_data_dir()
    seed_mock_erp(settings.erp_db)
    return MockERP(settings.erp_db)


@pytest.fixture
def approvals(settings: Settings) -> ApprovalStore:
    return ApprovalStore(settings.approvals_db)


@pytest.fixture
def audit(settings: Settings) -> AuditLog:
    return AuditLog(settings.audit_log)


@pytest.fixture
def match_config() -> MatchConfig:
    return MatchConfig(price_tolerance_pct=2.0, controller_threshold_usd=5000.0)


@pytest.fixture
def services(settings: Settings, registry, erp, approvals, audit, match_config) -> Services:
    return Services(
        settings=settings,
        registry=registry,
        erp=erp,
        approvals=approvals,
        audit=audit,
        match_config=match_config,
        role="ap_agent",
        actor="mcp:ap_agent",
    )


@pytest.fixture
def clean_invoice() -> Invoice:
    return make_invoice()
