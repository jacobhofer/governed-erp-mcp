"""The approval gate. Only apctl calls this; nothing here is reachable over MCP.

approve() re-runs the 3-way match on live ERP data before anything is posted,
and checks the extraction against its stored source document again:

  * block flags: the draft can only be rejected
  * review flags: the approver must give an override reason, which is audited
  * over the controller threshold: the approver role must be controller
  * the person who drafted it cannot approve it
  * while a second opinion on the draft is still running, it waits (for up to
    SECOND_OPINION_WAIT, so a crashed run can't hold a bill forever)
  * concerns from a second opinion need an override reason, like a review flag
  * the bill is created on hold, paying the account on the vendor record

When re-checking a queued draft for duplicates, only an earlier draft or a
posted bill counts, so the original can still be approved after a later copy
of the same invoice is queued.

Every refusal is written to the audit log before it is raised.
"""

from __future__ import annotations

from dataclasses import dataclass, field
from datetime import UTC, datetime, timedelta
from typing import Any

from governed_erp_mcp.approvals import ApprovalRecord, ApprovalStateError, ApprovalStore, SecondOpinion
from governed_erp_mcp.audit import AuditLog
from governed_erp_mcp.documents import DocumentStore
from governed_erp_mcp.erp import ERPBackend
from governed_erp_mcp.matching import MatchConfig, MatchResult, three_way_match
from governed_erp_mcp.models import Bill, BillLine, NewBill
from governed_erp_mcp.registry import Registry

MIN_REASON_LENGTH = 10
SECOND_OPINION_WAIT = timedelta(minutes=10)


class GateRefusal(RuntimeError):
    """The gate said no. The refusal is already in the audit log."""

    def __init__(self, message: str, *, reason: str, match: MatchResult | None = None) -> None:
        super().__init__(message)
        self.reason = reason
        self.match = match


@dataclass
class Approved:
    record: ApprovalRecord
    match: MatchResult
    bill: Bill
    notes: list[str] = field(default_factory=list)


def _opinion_overdue(opinion: SecondOpinion, now: datetime) -> bool:
    started = datetime.fromisoformat(opinion.requested_at.replace("Z", "+00:00"))
    return now - started > SECOND_OPINION_WAIT


@dataclass
class Rejected:
    record: ApprovalRecord


class ApprovalGate:
    def __init__(
        self,
        *,
        registry: Registry,
        erp: ERPBackend,
        approvals: ApprovalStore,
        audit: AuditLog,
        match_config: MatchConfig,
        documents: DocumentStore,
    ) -> None:
        self.registry = registry
        self.erp = erp
        self.approvals = approvals
        self.audit = audit
        self.match_config = match_config
        self.documents = documents

    # ---- helpers --------------------------------------------------------------------------

    def _refuse(
        self,
        message: str,
        *,
        reason: str,
        action: str,
        approval_id: str,
        actor: str,
        role: str,
        match: MatchResult | None = None,
    ) -> GateRefusal:
        fields: dict[str, Any] = {
            "source": "apctl",
            "action": action,
            "approval_id": approval_id,
            "role": role,
            "reason": reason,
            "message": message,
        }
        if match is not None:
            fields["live_match"] = match.brief()
        self.audit.append("refusal", actor=actor, **fields)
        return GateRefusal(message, reason=reason, match=match)

    def _load(self, approval_id: str, *, action: str, actor: str, role: str) -> ApprovalRecord:
        record = self.approvals.get(approval_id)
        if record is None:
            raise self._refuse(
                f"{approval_id} was not found.",
                reason="not_found",
                action=action,
                approval_id=approval_id,
                actor=actor,
                role=role,
            )
        if record.status != "pending":
            raise self._refuse(
                f"{record.approval_id} is already {record.status}.",
                reason="not_pending",
                action=action,
                approval_id=record.approval_id,
                actor=actor,
                role=role,
            )
        if role not in self.registry.approvers:
            known = ", ".join(sorted(self.registry.approvers))
            raise self._refuse(
                f"{role!r} is not an approver role. Approver roles: {known}.",
                reason="unknown_approver_role",
                action=action,
                approval_id=record.approval_id,
                actor=actor,
                role=role,
            )
        return record

    def live_match(self, record: ApprovalRecord) -> MatchResult:
        """Re-run the match on live data, checking the extraction against its stored document again.

        Only drafts queued before this one count as duplicates. Printed bank numbers are
        compared with the vendor record by keyed hash, since the draft doesn't keep them in full.
        """
        source_text, source_problem = self.documents.source_for(record.document_id)
        return three_way_match(
            record.invoice,
            self.erp,
            self.approvals,
            self.match_config,
            pending_before_seq=record.seq,
            source_text=source_text,
            source_problem=source_problem,
            compare_bank=self.approvals.comparer(record),
        )

    @staticmethod
    def _bill_from(record: ApprovalRecord, match: MatchResult) -> NewBill:
        invoice = record.invoice
        lines = []
        for line_match, line in zip(match.lines, invoice.lines, strict=True):
            lines.append(
                BillLine(
                    po_number=match.po_number if line_match.po_line is not None else None,
                    po_line=line_match.po_line,
                    item_id=line.item_id,
                    description=line.description,
                    quantity=line.quantity,
                    unit_cost=line.unit_price,
                )
            )
        return NewBill(
            vendor_id=match.vendor_id or "",
            vendor_ref=invoice.invoice_number,
            date=invoice.invoice_date,
            description=f"{record.approval_id}: {invoice.vendor_name} {invoice.invoice_number}"[:255],
            lines=lines,
            hold=True,  # always: posting is a separate, deliberate step in the ERP
            approval_id=record.approval_id,
        )

    # ---- decisions --------------------------------------------------------------------------

    def approve(
        self,
        approval_id: str,
        *,
        actor: str,
        role: str = "ap_clerk",
        override: str | None = None,
        note: str | None = None,
    ) -> Approved:
        action = "approve"
        record = self._load(approval_id, action=action, actor=actor, role=role)
        approval_id = record.approval_id

        if actor.strip().lower() == record.created_by.strip().lower():
            raise self._refuse(
                f"{actor} drafted {approval_id} and cannot also approve it.",
                reason="separation_of_duties",
                action=action,
                approval_id=approval_id,
                actor=actor,
                role=role,
            )

        notes: list[str] = []
        opinion = self.approvals.second_opinion(approval_id)
        if opinion is not None and opinion.status == "running":
            if not _opinion_overdue(opinion, datetime.now(UTC)):
                raise self._refuse(
                    f"The second opinion on {approval_id} is still running (asked at {opinion.requested_at}). "
                    "Its concerns go on the draft before anyone approves it, so try again in a minute.",
                    reason="second_opinion_running",
                    action=action,
                    approval_id=approval_id,
                    actor=actor,
                    role=role,
                )
            notes.append("The second opinion never finished, so check the invoice yourself.")
        elif opinion is not None and opinion.status == "failed":
            notes.append(f"The second opinion failed ({opinion.error}), so check the invoice yourself.")
        concerns = opinion.concerns if opinion is not None and opinion.status == "done" else []

        match = self.live_match(record)
        if match.block_flags:
            raise self._refuse(
                f"{approval_id} has block flags {match.block_flags} on live data. It can only be rejected.",
                reason="block_flags",
                action=action,
                approval_id=approval_id,
                actor=actor,
                role=role,
                match=match,
            )
        override = (override or "").strip() or None
        needs_override = []
        if match.review_flags:
            needs_override.append(f"review flags {match.review_flags}")
        if concerns:
            needs_override.append(
                f"{len(concerns)} {'concern' if len(concerns) == 1 else 'concerns'} from its second opinion"
            )
        if needs_override and (override is None or len(override) < MIN_REASON_LENGTH):
            raise self._refuse(
                f"{approval_id} has {' and '.join(needs_override)}. Approving needs --override with a reason "
                f"of at least {MIN_REASON_LENGTH} characters.",
                reason="override_required",
                action=action,
                approval_id=approval_id,
                actor=actor,
                role=role,
                match=match,
            )
        if match.requires_controller and not self.registry.approvers[role].over_threshold:
            threshold = self.match_config.controller_threshold_usd
            raise self._refuse(
                f"{approval_id} is {match.amount:,.2f}, over the {threshold:,.0f} controller threshold. "
                "Approve it with --role controller.",
                reason="controller_required",
                action=action,
                approval_id=approval_id,
                actor=actor,
                role=role,
                match=match,
            )

        # Claim the draft first so two approvers racing cannot both create a bill.
        try:
            self.approvals.decide(
                approval_id,
                status="approved",
                decided_by=actor,
                decided_role=role,
                note=note,
                override_reason=override,
            )
        except ApprovalStateError as exc:
            raise self._refuse(
                str(exc), reason="not_pending", action=action, approval_id=approval_id, actor=actor, role=role
            ) from exc

        try:
            bill = self.erp.create_bill(self._bill_from(record, match))
        except Exception as exc:
            self.approvals.reopen(approval_id)
            self.audit.append(
                "approval_failed", actor=actor, approval_id=approval_id, role=role, error=f"{type(exc).__name__}: {exc}"
            )
            raise
        final = self.approvals.set_bill_ref(approval_id, bill.ref_nbr)

        self.audit.append(
            "approval",
            actor=actor,
            approval_id=approval_id,
            decision="approved",
            role=role,
            override_reason=override,
            note=note,
            draft_flags=record.draft_match.get("flag_codes", []),
            live_match=match.brief(),
            second_opinion=None if opinion is None else {"status": opinion.status, "concerns": len(concerns)},
            bill_ref=bill.ref_nbr,
            bill_status=bill.status,
            amount=bill.amount,
            pays_to=match.pays_to,
        )
        return Approved(record=final, match=match, bill=bill, notes=notes)

    def reject(self, approval_id: str, *, actor: str, role: str = "ap_clerk", reason: str | None = None) -> Rejected:
        action = "reject"
        record = self._load(approval_id, action=action, actor=actor, role=role)
        approval_id = record.approval_id
        reason = (reason or "").strip()
        if len(reason) < MIN_REASON_LENGTH:
            raise self._refuse(
                f"Rejecting needs --reason of at least {MIN_REASON_LENGTH} characters.",
                reason="reason_required",
                action=action,
                approval_id=approval_id,
                actor=actor,
                role=role,
            )
        try:
            final = self.approvals.decide(
                approval_id, status="rejected", decided_by=actor, decided_role=role, note=reason
            )
        except ApprovalStateError as exc:
            raise self._refuse(
                str(exc), reason="not_pending", action=action, approval_id=approval_id, actor=actor, role=role
            ) from exc
        self.audit.append(
            "approval",
            actor=actor,
            approval_id=approval_id,
            decision="rejected",
            role=role,
            note=reason,
            draft_flags=record.draft_match.get("flag_codes", []),
        )
        return Rejected(record=final)
