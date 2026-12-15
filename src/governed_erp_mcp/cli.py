"""apctl: the human side of the approval gate.

This CLI is never exposed over MCP. It seeds the mock ERP; later commands
approve and reject drafts, verify the audit log and report on the registry
and policy docs.
"""

from __future__ import annotations

import argparse
import sys
from pathlib import Path

from governed_erp_mcp.approvals import ApprovalStore
from governed_erp_mcp.audit import AuditLog
from governed_erp_mcp.config import ConfigError, Settings
from governed_erp_mcp.erp.seed import seed_mock_erp


def _settings(args: argparse.Namespace) -> Settings:
    data_dir = getattr(args, "data_dir", None)
    return Settings.from_env(data_dir=data_dir.resolve() if data_dir else None)


def cmd_seed(args: argparse.Namespace) -> int:
    settings = _settings(args)
    settings.ensure_data_dir()
    audit = AuditLog(settings.audit_log)
    if settings.erp_db.exists() and not args.force:
        print(f"{settings.erp_db} already exists. Use --force to reseed (the audit log is archived, not deleted).")
        return 1
    archived = None
    if args.force:
        archived = audit.archive()
        if settings.approvals_db.exists():
            settings.approvals_db.unlink()
    seed_mock_erp(settings.erp_db, force=True)
    ApprovalStore(settings.approvals_db)
    audit.append("seed", actor=settings.human_actor(), erp_db=str(settings.erp_db), archived_audit=str(archived or ""))
    print(f"Seeded mock ERP at {settings.erp_db}")
    if archived:
        print(f"Archived the previous audit log to {archived}")
    return 0


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(prog="apctl", description="Approve, reject and inspect AP drafts. Not exposed over MCP.")
    parser.add_argument("--data-dir", type=Path, help="Data directory (or GEM_DATA_DIR)")
    sub = parser.add_subparsers(dest="command", required=True)

    seed = sub.add_parser("seed", help="Create the mock ERP with seed data")
    seed.add_argument("--force", action="store_true", help="Replace existing data; archives the audit log first")
    seed.set_defaults(func=cmd_seed)
    return parser


def main(argv: list[str] | None = None) -> None:
    parser = build_parser()
    args = parser.parse_args(argv)
    try:
        code = args.func(args)
    except ConfigError as exc:
        print(f"error: {exc}", file=sys.stderr)
        code = 2
    sys.exit(code)


if __name__ == "__main__":
    main()
