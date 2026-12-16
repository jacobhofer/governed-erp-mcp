"""Settings, read from environment variables.

GEM_DATA_DIR       where the mock ERP, approval queue, audit log and agent runs live
GEM_BACKEND        mock (default) or acumatica
GEM_ROLE           the role the MCP server runs as. There is no default: no role, no tools.
GEM_ACTOR          who is acting, written to every audit entry
GEM_TODAY          pins today's date (YYYY-MM-DD) for review-date checks
GEM_REGISTRY       path to registry.yaml
GEM_KNOWLEDGE_DIR  path to the policy docs (knowledge/*.md)
GEM_BANK_KEY       the key that seals bank numbers in the draft store (see sealing.py)

The Acumatica backend reads its own GEM_ACUMATICA_* variables (see AcumaticaSettings).
"""

from __future__ import annotations

import getpass
import os
from dataclasses import dataclass, replace
from datetime import date
from pathlib import Path

from governed_erp_mcp.documents import DOCUMENTS_DIR

# src/governed_erp_mcp/config.py -> repo root. Used for defaults when the package
# is installed in editable mode, which is how this repo is meant to be run.
PROJECT_ROOT = Path(__file__).resolve().parents[2]

BACKENDS = ("mock", "acumatica")


class ConfigError(ValueError):
    """A setting is missing or invalid."""


def _env_path(name: str, default: Path) -> Path:
    value = os.environ.get(name, "").strip()
    return Path(value).expanduser().resolve() if value else default


def _default_actor() -> str:
    try:
        return getpass.getuser()
    except Exception:  # no login name available (some service accounts)
        return "unknown"


def parse_today(value: str | None) -> date | None:
    if not value:
        return None
    try:
        return date.fromisoformat(value.strip())
    except ValueError as exc:
        raise ConfigError(f"GEM_TODAY must be YYYY-MM-DD, got {value!r}") from exc


@dataclass(frozen=True)
class Settings:
    data_dir: Path
    backend: str = "mock"
    role: str | None = None
    actor: str | None = None  # GEM_ACTOR; when unset, the server uses "mcp:<role>" and apctl the OS user
    today_override: date | None = None
    registry_path: Path = PROJECT_ROOT / "registry.yaml"
    knowledge_dir: Path = PROJECT_ROOT / "knowledge"

    @classmethod
    def from_env(cls, **overrides: object) -> Settings:
        backend = os.environ.get("GEM_BACKEND", "mock").strip().lower() or "mock"
        settings = cls(
            data_dir=_env_path("GEM_DATA_DIR", PROJECT_ROOT / "data"),
            backend=backend,
            role=os.environ.get("GEM_ROLE", "").strip() or None,
            actor=os.environ.get("GEM_ACTOR", "").strip() or None,
            today_override=parse_today(os.environ.get("GEM_TODAY")),
            registry_path=_env_path("GEM_REGISTRY", PROJECT_ROOT / "registry.yaml"),
            knowledge_dir=_env_path("GEM_KNOWLEDGE_DIR", PROJECT_ROOT / "knowledge"),
        )
        clean = {k: v for k, v in overrides.items() if v is not None}
        if clean:
            settings = replace(settings, **clean)  # type: ignore[arg-type]
        settings.validate()
        return settings

    def validate(self) -> None:
        if self.backend not in BACKENDS:
            raise ConfigError(f"GEM_BACKEND must be one of {', '.join(BACKENDS)}, got {self.backend!r}")

    def today(self) -> date:
        return self.today_override or date.today()

    def server_actor(self) -> str:
        return self.actor or f"mcp:{self.role}"

    def human_actor(self) -> str:
        return self.actor or _default_actor()

    @property
    def erp_db(self) -> Path:
        return self.data_dir / "erp.db"

    @property
    def approvals_db(self) -> Path:
        return self.data_dir / "approvals.db"

    @property
    def audit_log(self) -> Path:
        return self.data_dir / "audit.jsonl"

    @property
    def runs_dir(self) -> Path:
        return self.data_dir / "runs"

    @property
    def documents_dir(self) -> Path:
        return self.data_dir / DOCUMENTS_DIR

    def ensure_data_dir(self) -> None:
        self.data_dir.mkdir(parents=True, exist_ok=True)


@dataclass(frozen=True)
class AcumaticaSettings:
    """Connection settings for the Acumatica contract-based REST API."""

    base_url: str
    username: str
    password: str
    tenant: str | None = None
    branch: str | None = None
    endpoint: str = "Default"
    version: str = "24.200.001"
    timeout_s: float = 30.0

    @classmethod
    def from_env(cls) -> AcumaticaSettings:
        missing = [
            name
            for name in ("GEM_ACUMATICA_URL", "GEM_ACUMATICA_USERNAME", "GEM_ACUMATICA_PASSWORD")
            if not os.environ.get(name, "").strip()
        ]
        if missing:
            raise ConfigError(f"The acumatica backend needs {', '.join(missing)}")
        return cls(
            base_url=os.environ["GEM_ACUMATICA_URL"].strip().rstrip("/"),
            username=os.environ["GEM_ACUMATICA_USERNAME"].strip(),
            password=os.environ["GEM_ACUMATICA_PASSWORD"],
            tenant=os.environ.get("GEM_ACUMATICA_TENANT", "").strip() or None,
            branch=os.environ.get("GEM_ACUMATICA_BRANCH", "").strip() or None,
            endpoint=os.environ.get("GEM_ACUMATICA_ENDPOINT", "").strip() or "Default",
            version=os.environ.get("GEM_ACUMATICA_VERSION", "").strip() or "24.200.001",
            timeout_s=float(os.environ.get("GEM_ACUMATICA_TIMEOUT", "30") or 30),
        )
