"""apctl: the human side of the approval gate.

This CLI is never exposed over MCP, so no tool call or prompt can approve
anything. It seeds the mock ERP, stores invoice text as source documents,
approves and rejects drafts (re-running the match on live data first),
verifies the audit log and reports on the registry and the policy docs.

Exit codes: 0 done, 1 refused or a check failed, 2 bad usage or settings.
"""

from __future__ import annotations

import argparse
import io
import json
import sys
from collections.abc import Iterable, Sequence
from pathlib import Path
from typing import Any

from governed_erp_mcp.approvals import ApprovalRecord, ApprovalStore
from governed_erp_mcp.audit import RESERVED_KEYS, AuditError, AuditLog
from governed_erp_mcp.config import ConfigError, Settings
from governed_erp_mcp.documents import DocumentStore
from governed_erp_mcp.erp import ERPBackend, ERPError, make_backend
from governed_erp_mcp.erp.seed import seed_mock_erp
from governed_erp_mcp.gate import ApprovalGate, GateRefusal
from governed_erp_mcp.knowledge import ENFORCED_RULES, KnowledgeBase
from governed_erp_mcp.masking import mask
from governed_erp_mcp.matching import match_config_from_registry
from governed_erp_mcp.registry import Registry, RegistryError, load_registry


def _settings(args: argparse.Namespace) -> Settings:
    data_dir = getattr(args, "data_dir", None)
    return Settings.from_env(
        data_dir=data_dir.resolve() if data_dir else None,
        backend=getattr(args, "backend", None),
        actor=getattr(args, "actor", None),
    )


def _print_json(obj: Any) -> None:
    print(json.dumps(mask(obj), indent=2, default=str))


def _table(headers: Sequence[str], rows: Iterable[Sequence[Any]]) -> str:
    rows = [["" if cell is None else str(cell) for cell in row] for row in rows]
    widths = [len(h) for h in headers]
    for row in rows:
        widths = [max(w, len(cell)) for w, cell in zip(widths, row, strict=True)]
    fmt = "  ".join(f"{{:<{w}}}" for w in widths)
    lines = [fmt.format(*headers), fmt.format(*["-" * w for w in widths])]
    lines += [fmt.format(*row) for row in rows]
    return "\n".join(lines)


def _gate(settings: Settings) -> tuple[ApprovalGate, ERPBackend]:
    registry = load_registry(settings.registry_path)
    erp = make_backend(settings, auto_seed=False)
    gate = ApprovalGate(
        registry=registry,
        erp=erp,
        approvals=ApprovalStore(settings.approvals_db),
        audit=AuditLog(settings.audit_log),
        match_config=match_config_from_registry(registry),
        documents=DocumentStore(settings.documents_dir),
    )
    return gate, erp


# ---- seed ------------------------------------------------------------------------------------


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


# ---- documents -------------------------------------------------------------------------------


def cmd_documents_add(args: argparse.Namespace) -> int:
    """Store invoice text the way the intake does, so a draft made by hand can be checked against it."""
    settings = _settings(args)
    store = DocumentStore(settings.documents_dir)
    audit = AuditLog(settings.audit_log)
    for path in args.files:
        if not path.is_file():
            print(f"error: {path} is not a file", file=sys.stderr)
            return 2
        doc_id = store.add(path.read_text(encoding="utf-8"))
        audit.append("document", actor=settings.human_actor(), document_id=doc_id, source=path.name)
        print(f"{doc_id}  {path}")
    return 0


# ---- approvals -------------------------------------------------------------------------------


def _flags_cell(record: ApprovalRecord) -> str:
    return ",".join(record.draft_match.get("flag_codes", [])) or "-"


def cmd_approvals_list(args: argparse.Namespace) -> int:
    settings = _settings(args)
    records = ApprovalStore(settings.approvals_db).list_approvals(status=args.status)
    if args.json:
        _print_json([r.public() for r in records])
        return 0
    if not records:
        print(f"No {args.status} approvals." if args.status != "all" else "No approvals.")
        return 0
    rows = [
        (
            r.approval_id,
            r.status,
            r.recommendation,
            r.vendor_id or "?",
            r.invoice_number,
            r.po_number or "-",
            f"{r.amount:,.2f}",
            "controller" if r.requires_controller else "ap_clerk",
            _flags_cell(r),
        )
        for r in records
    ]
    print(_table(["ID", "STATUS", "REC", "VENDOR", "INVOICE", "PO", "AMOUNT", "APPROVER", "FLAGS AT DRAFT"], rows))
    return 0


def cmd_approvals_show(args: argparse.Namespace) -> int:
    settings = _settings(args)
    gate, erp = _gate(settings)
    try:
        record = gate.approvals.get(args.approval_id)
        if record is None:
            print(f"{args.approval_id} was not found.")
            return 1
        live = gate.live_match(record) if record.status == "pending" else None
        opinion = gate.approvals.second_opinion(record.approval_id)
    finally:
        erp.close()

    if args.json:
        _print_json(
            {
                "approval": record.public(),
                "live_match": live.model_dump() if live else None,
                "second_opinion": opinion.model_dump() if opinion else None,
            }
        )
        return 0

    inv = record.invoice
    print(f"{record.approval_id}  {record.status.upper()}  recommended: {record.recommendation}")
    print(f"Drafted {record.created_at} by {record.created_by}")
    print(f"Vendor   {inv.vendor_name} ({record.vendor_id or 'not in ERP'})")
    print(f"Invoice  {inv.invoice_number}  dated {inv.invoice_date or '?'}  PO {inv.po_number or '-'}")
    print(f"Source   {record.document_id or 'no document given'}")
    print(f"Amount   {record.amount:,.2f} {inv.currency}")
    print()
    print(f"Summary (untrusted, from {record.created_by}):")
    for line in record.summary.splitlines() or [""]:
        print(f"  {mask(line)}")
    print()
    rows = [
        (i, line.item_id or "", line.description[:40], f"{line.quantity:g}", f"{line.unit_price:,.2f}")
        for i, line in enumerate(inv.lines, start=1)
    ]
    print(_table(["#", "ITEM", "DESCRIPTION", "QTY", "UNIT PRICE"], rows))
    if inv.remit_to and not inv.remit_to.is_empty():
        printed = mask(inv.remit_to.model_dump())
        print(
            f"\nBank details printed on the invoice (never used to pay): {printed['bank_name'] or 'bank not named'}, "
            f"routing {printed['routing_number'] or '-'}, account {printed['account_number'] or '-'}"
        )
    print("\nFlags at draft time:")
    draft_flags = record.draft_match.get("flags") or []
    for flag in draft_flags:
        print(f"  [{flag['severity']}] {flag['code']}: {flag['message']}")
    if not draft_flags:
        print("  none")
    if opinion is not None:
        print(f"\nSecond opinion ({opinion.model}, asked because: {'; '.join(opinion.reasons)}):")
        if opinion.status == "running":
            print(f"  still running, asked at {opinion.requested_at}. Approval waits for it.")
        elif opinion.status == "failed":
            print(f"  failed: {opinion.error}")
        for concern in opinion.concerns:
            print(f"  - {mask(concern)}")
        if opinion.status == "done" and not opinion.concerns:
            print("  no concerns")
    if live is None:  # only pending drafts get a live re-check
        print(f"\nDecided {record.decided_at} by {record.decided_by} as {record.decided_role}")
        if record.override_reason:
            print(f"Override reason: {record.override_reason}")
        if record.decision_note:
            print(f"Note: {record.decision_note}")
        if record.bill_ref:
            print(f"ERP bill: {record.bill_ref} (created on hold)")
        return 0

    print("\nLive re-check now:")
    for flag in live.flags or []:
        print(f"  [{flag.severity}] {flag.code}: {flag.message}")
    if not live.flags:
        print("  clean")
    print(f"Pays to: {live.pays_to or 'n/a'}")
    needs = []
    if live.block_flags:
        needs.append("cannot be approved (block flags); reject it")
    else:
        if opinion is not None and opinion.status == "running":
            needs.append("the second opinion to finish")
        if live.review_flags or (opinion is not None and opinion.concerns):
            needs.append("--override with a reason")
        if live.requires_controller:
            needs.append("--role controller")
    print("To approve: " + ("; ".join(needs) if needs else "no extra flags needed"))
    return 0


def cmd_approvals_approve(args: argparse.Namespace) -> int:
    settings = _settings(args)
    gate, erp = _gate(settings)
    try:
        result = gate.approve(
            args.approval_id, actor=settings.human_actor(), role=args.role, override=args.override, note=args.note
        )
    except GateRefusal as exc:
        print(f"REFUSED: {exc}")
        return 1
    finally:
        erp.close()
    bill = result.bill
    print(f"Approved {result.record.approval_id} as {args.role}.")
    print(f"Created ERP bill {bill.ref_nbr} for {bill.amount:,.2f}, status {bill.status}.")
    print(f"Pays to: {result.match.pays_to}")
    if result.record.override_reason:
        print(f"Override reason recorded in the audit log: {result.record.override_reason}")
    for note in result.notes:
        print(f"Note: {note}")
    return 0


def cmd_approvals_reject(args: argparse.Namespace) -> int:
    settings = _settings(args)
    gate, erp = _gate(settings)
    try:
        result = gate.reject(args.approval_id, actor=settings.human_actor(), role=args.role, reason=args.reason)
    except GateRefusal as exc:
        print(f"REFUSED: {exc}")
        return 1
    finally:
        erp.close()
    print(f"Rejected {result.record.approval_id}: {result.record.decision_note}")
    return 0


# ---- audit -------------------------------------------------------------------------------------


def cmd_audit_verify(args: argparse.Namespace) -> int:
    settings = _settings(args)
    result = AuditLog(settings.audit_log).verify()
    print(f"{settings.audit_log}: {result.describe()}")
    return 0 if result.ok else 1


_TAIL_KEYS = ("tool", "approval_id", "decision", "outcome", "reason", "role")


def _describe_entry(entry: dict[str, Any]) -> str:
    """The keys people scan for, then the names of the other fields."""
    parts = [f"{key}={entry[key]}" for key in _TAIL_KEYS if entry.get(key) not in (None, "")]
    extra = sorted(k for k in entry if k not in RESERVED_KEYS and k not in _TAIL_KEYS)
    if extra:
        parts.append("+" + ",".join(extra))
    return " ".join(parts)


def cmd_audit_tail(args: argparse.Namespace) -> int:
    settings = _settings(args)
    entries = AuditLog(settings.audit_log).tail(args.n)
    if args.json:
        for entry in entries:
            print(json.dumps(entry, default=str))
        return 0
    for entry in entries:
        print(f"{entry['seq']:>5}  {entry['ts']}  {entry['event']:<14} {entry['actor']:<16} {_describe_entry(entry)}")
    if not entries:
        print("The audit log is empty.")
    return 0


# ---- knowledge and registry ---------------------------------------------------------------------


def _knowledge(settings: Settings, registry: Registry) -> KnowledgeBase:
    enforced = {rule: getattr(registry.controls, key) for rule, key in ENFORCED_RULES.items()}
    return KnowledgeBase(settings.knowledge_dir, today=settings.today(), enforced=enforced)


def cmd_knowledge_check(args: argparse.Namespace) -> int:
    settings = _settings(args)
    registry = load_registry(settings.registry_path)
    report = _knowledge(settings, registry).check()
    if args.json:
        _print_json(report)
        return 0 if report["ok"] else 1
    print(f"Policy docs in {settings.knowledge_dir} (today is {report['today']})\n")
    rows = [
        (d["id"], d["title"][:38], d["owner"], d["review_by"], "STALE" if d["stale"] else "ok", len(d["rules"]))
        for d in report["docs"]
    ]
    print(_table(["ID", "TITLE", "OWNER", "REVIEW BY", "STATUS", "RULES"], rows))
    for heading, key in (
        ("Problems", "problems"),
        ("Past review date", "stale"),
        ("Conflicts", "conflicts"),
        ("Drift from enforced controls", "drift"),
    ):
        if report[key]:
            print(f"\n{heading}:")
            for item in report[key]:
                print(f"  - {item}")
    print("\nOK" if report["ok"] else "\nNeeds attention")
    return 0 if report["ok"] else 1


def cmd_registry_show(args: argparse.Namespace) -> int:
    settings = _settings(args)
    registry = load_registry(settings.registry_path)
    today = settings.today()
    if args.json:
        _print_json(
            {
                "path": str(registry.path),
                "controls": registry.controls.model_dump(),
                "roles": {n: r.model_dump() for n, r in registry.roles.items()},
                "approvers": {n: a.model_dump() for n, a in registry.approvers.items()},
                "tools": {n: t.model_dump() for n, t in registry.tools.items()},
                "workflows": {
                    n: {**w.model_dump(mode="json"), "past_review": w.past_review(today)}
                    for n, w in registry.workflows.items()
                },
            }
        )
        return 0
    print(f"Registry {registry.path}\n")
    roles = list(registry.roles)
    rows = [
        (t.name, t.access, t.approval, t.owner, *("yes" if r in t.roles else "-" for r in roles))
        for t in registry.tools.values()
    ]
    print(_table(["TOOL", "ACCESS", "APPROVAL", "OWNER", *roles], rows))
    print("\nControls the server enforces:")
    print(f"  price tolerance        {registry.controls.price_tolerance_pct}%")
    print(f"  controller threshold   {registry.controls.controller_threshold_usd:,.0f}")
    print("\nHuman approver roles (apctl only, never MCP):")
    for approver in registry.approvers.values():
        limit = "any amount" if approver.over_threshold else "up to the controller threshold"
        print(f"  {approver.name:<12} {limit}")
    print(f"\nWorkflows (today is {today.isoformat()}):")
    for wf in registry.workflows.values():
        status = "PAST REVIEW DATE" if wf.past_review(today) else "ok"
        if wf.runs_in_code:
            print(f"  {wf.name}: role {wf.role}, runs in code, budget ${wf.max_budget_usd:.2f} per invoice")
        else:
            print(
                f"  {wf.name}: role {wf.role}, model {wf.model}, budget ${wf.max_budget_usd:.2f}, "
                f"max turns {wf.max_turns}"
            )
        print(f"    owner {wf.owner}, review by {wf.review_by.isoformat()} [{status}]")
        if wf.runs_in_code:
            for name, step in wf.steps.items():
                extras = [f"effort {step.effort}"] if step.effort else []
                if not step.thinking:
                    extras.append("thinking off")
                extra = f" ({', '.join(extras)})" if extras else ""
                missing = "" if registry.prompt_path(step).exists() else " (missing)"
                print(f"    step {name}: {step.model}{extra}, prompt {step.prompt}{missing}")
        else:
            missing = "" if registry.prompt_path(wf).exists() else " (missing)"
            print(f"    prompt {wf.prompt}{missing}")
        print(f"    tools {', '.join(wf.tools)}")
    return 0


# ---- wiring -------------------------------------------------------------------------------------


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="apctl", description="Approve, reject and inspect AP drafts. Not exposed over MCP."
    )
    parser.add_argument("--data-dir", type=Path, help="Data directory (or GEM_DATA_DIR)")
    parser.add_argument("--backend", choices=["mock", "acumatica"], help="ERP backend (or GEM_BACKEND)")
    parser.add_argument("--actor", help="Who is acting (or GEM_ACTOR; defaults to your login name)")
    sub = parser.add_subparsers(dest="command", required=True)

    seed = sub.add_parser("seed", help="Create the mock ERP with seed data")
    seed.add_argument("--force", action="store_true", help="Replace existing data; archives the audit log first")
    seed.set_defaults(func=cmd_seed)

    documents = sub.add_parser("documents", help="Source documents").add_subparsers(dest="action", required=True)
    p = documents.add_parser("add", help="Store invoice text and print its document_id")
    p.add_argument("files", nargs="+", type=Path)
    p.set_defaults(func=cmd_documents_add)

    approvals = sub.add_parser("approvals", help="The approval queue").add_subparsers(dest="action", required=True)
    p = approvals.add_parser("list", help="List drafts")
    p.add_argument("--status", choices=["pending", "approved", "rejected", "all"], default="pending")
    p.add_argument("--json", action="store_true")
    p.set_defaults(func=cmd_approvals_list)

    p = approvals.add_parser("show", help="Show one draft and re-check it on live data")
    p.add_argument("approval_id")
    p.add_argument("--json", action="store_true")
    p.set_defaults(func=cmd_approvals_show)

    p = approvals.add_parser("approve", help="Approve a draft: creates the ERP bill on hold")
    p.add_argument("approval_id")
    p.add_argument("--role", default="ap_clerk", help="Approver role: ap_clerk (default) or controller")
    p.add_argument("--override", help="Reason for approving despite review flags (audited)")
    p.add_argument("--note", help="Optional note")
    p.set_defaults(func=cmd_approvals_approve)

    p = approvals.add_parser("reject", help="Reject a draft")
    p.add_argument("approval_id")
    p.add_argument("--reason", required=True, help="Why (audited)")
    p.add_argument("--role", default="ap_clerk")
    p.set_defaults(func=cmd_approvals_reject)

    audit = sub.add_parser("audit", help="The audit log").add_subparsers(dest="action", required=True)
    p = audit.add_parser("verify", help="Check the hash chain and name the first bad entry")
    p.set_defaults(func=cmd_audit_verify)
    p = audit.add_parser("tail", help="Show the last entries")
    p.add_argument("-n", type=int, default=20)
    p.add_argument("--json", action="store_true")
    p.set_defaults(func=cmd_audit_tail)

    knowledge = sub.add_parser("knowledge", help="Policy docs").add_subparsers(dest="action", required=True)
    p = knowledge.add_parser("check", help="Report stale docs, conflicting rules and drift from enforced controls")
    p.add_argument("--json", action="store_true")
    p.set_defaults(func=cmd_knowledge_check)

    registry = sub.add_parser("registry", help="The tool registry").add_subparsers(dest="action", required=True)
    p = registry.add_parser("show", help="Tools, roles, controls and workflows (with review status)")
    p.add_argument("--json", action="store_true")
    p.set_defaults(func=cmd_registry_show)
    return parser


def run(argv: list[str] | None = None) -> int:
    # A Windows console may not be able to encode a vendor name; print an escape, never crash.
    for stream in (sys.stdout, sys.stderr):
        if isinstance(stream, io.TextIOWrapper):
            stream.reconfigure(errors="backslashreplace")
    parser = build_parser()
    args = parser.parse_args(argv)
    try:
        return int(args.func(args))
    except (ConfigError, RegistryError, ERPError, AuditError) as exc:
        print(f"error: {exc}", file=sys.stderr)
        return 2


def main(argv: list[str] | None = None) -> None:
    sys.exit(run(argv))


if __name__ == "__main__":
    main()
