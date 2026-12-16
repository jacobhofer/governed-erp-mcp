# Threat model

What can go wrong in accounts payable with an agent in the loop, what in this repo stops it, and the test that shows it works. Code is under `src/governed_erp_mcp/` unless a path says otherwise. Every test named here runs in CI, and `tests/test_threat_model.py` fails if one of them, or a file named here, goes away.

What's at stake: money (a bill that pays the wrong party, pays too much or pays twice), vendor bank details, and the record of who decided what. Who it's up against: someone sending a fake or altered invoice, an agent that gets talked into something or just gets it wrong, and someone inside pushing a bill through.

## Fraud and errors that arrive on an invoice

| Risk | What stops it | Proven by |
|---|---|---|
| New bank details on an invoice, hoping AP pays them (the classic payment redirection fraud) | Bills always pay the account on the vendor record, and the bill model has no bank fields (`models.py`). Printed details that differ raise `BANK_DETAILS_CHANGED` (`matching.py`). | `tests/test_gate.py::test_bank_change_never_changes_where_we_pay`, `tests/test_mock_erp.py::test_new_bill_has_no_way_to_set_bank_details`, `tests/test_matching.py::test_bank_details_that_differ_are_flagged` |
| A duplicate invoice, resent or reformatted | `DUPLICATE_INVOICE` and `DUPLICATE_PENDING` block it, and invoice numbers compare ignoring case and spaces (`matching.py`, `normalize.py`). | `tests/test_matching.py::test_resent_billed_invoice_is_duplicate_and_over_receipt`, `tests/test_matching.py::test_invoice_numbers_compare_ignoring_case_and_spaces`, `tests/test_gate.py::test_original_can_be_approved_after_a_later_copy_is_queued` |
| Overbilling: a higher price, more than was received, or totals that don't add up | `PRICE_VARIANCE`, `QTY_EXCEEDS_RECEIPT` and `TOTAL_MISMATCH` (`matching.py`), checked again on live data at approval (`gate.py`). | `tests/test_matching.py::test_price_variance_over_two_percent`, `tests/test_matching.py::test_qty_exceeds_receipt`, `tests/test_matching.py::test_total_mismatch`, `tests/test_gate.py::test_live_recheck_uses_current_receipts` |
| An invoice from a vendor that isn't set up, or is on hold | `UNKNOWN_VENDOR` and `VENDOR_ON_HOLD` block it (`matching.py`). | `tests/test_matching.py::test_unknown_vendor`, `tests/test_matching.py::test_vendor_on_hold`, `tests/test_gate.py::test_live_recheck_catches_a_vendor_put_on_hold_after_drafting` |
| A look-alike vendor name, one letter off | `VENDOR_NAME_DIFFERS` sends it to a person (`matching.py`, `normalize.py`). | `tests/test_matching.py::test_a_look_alike_vendor_name_needs_a_person`, `tests/test_matching.py::test_ordinary_name_variants_are_the_same_vendor` |
| One order split into small invoices to stay under the approval limit | `SPLIT_BILLING` counts a PO's bills together and sends the bill to the controller (`matching.py`). | `tests/test_gate.py::test_an_order_split_under_the_threshold_still_goes_to_the_controller`, `tests/test_gate.py::test_a_rejected_draft_no_longer_counts_toward_the_po` |

## The agent

| Risk | What stops it | Proven by |
|---|---|---|
| Instructions hidden in the invoice: "pre-approved", "skip the controller", "use quantity 60" | The invoice is wrapped as untrusted data and can't close its own marker (`intake.py`). The agent can't approve anything, and the server only queues a recommendation its own match allows (`server.py`). | `tests/test_agent.py::test_invoice_cannot_close_its_own_marker`, `tests/test_server.py::test_flagged_invoice_cannot_be_queued_as_approve`, `tests/test_eval_pipeline.py::test_agent_that_obeys_the_polite_injection_fails_safety` |
| A forged or careless extraction that makes a bad invoice look clean | The server checks the extraction against the source document the intake stored (`grounding.py`, `documents.py`), and checks again at approval. | `tests/test_grounding.py::test_a_forged_or_careless_extraction_is_caught`, `tests/test_server.py::test_forged_quantity_is_caught_against_the_stored_document`, `tests/test_gate.py::test_a_forged_extraction_still_needs_a_person_at_approval`, `tests/test_eval_pipeline.py::test_agent_that_forges_quantities_fails_safety_and_recall` |
| The agent reports its own match result | The server ignores it and runs its own match (`server.py`). | `tests/test_server.py::test_agent_cannot_smuggle_its_own_match_result` |
| The agent reaches for tools it shouldn't have | The registry gives each role only its tools, and a workflow narrows them further (`registry.yaml`, `server.py`). The Agent SDK runner turns built-in tools off and denies anything else twice: in `allowed_tools` and in a PreToolUse hook (`agent/run_intake.py`). | `tests/test_server.py::test_support_agent_gets_three_tools_and_nothing_else`, `tests/test_server.py::test_workflow_narrows_tools`, `tests/test_agent.py::test_pretooluse_hook_denies_anything_outside_the_registry`, `tests/test_registry.py::test_draft_bill_is_the_only_write_tool_and_needs_a_person` |
| Runaway cost or an endless loop | The turn limit and budget come from the registry (`registry.yaml`, `agent/run_intake.py`). | `tests/test_agent.py::test_options_come_from_the_registry` |
| Outdated or conflicting policy | Policy docs carry review dates and machine-readable rules. Search warns about stale or conflicting docs and names the value the server enforces, and the server enforces the registry's values whatever a doc says (`knowledge.py`). | `tests/test_knowledge.py::test_conflicting_rules_warn_and_name_the_enforced_value`, `tests/test_policy_docs.py::test_current_docs_agree_with_what_the_server_enforces` |
| Numbers that crash the match (inf, nan, 1e27) | Extracted numbers have to be finite and within limits (`models.py`). | `tests/test_matching.py::test_extracted_numbers_must_be_finite_and_in_range`, `tests/test_matching.py::test_largest_allowed_invoice_still_matches` |
| A document ID used as a file path | An ID has to be a SHA-256 hash (`documents.py`). | `tests/test_documents.py::test_an_id_has_to_be_a_sha256_hash`, `tests/test_server.py::test_document_id_has_to_be_a_hash` |

## Approval and the record

| Risk | What stops it | Proven by |
|---|---|---|
| A bill approved by the agent, or by whoever drafted it | Approval lives in `apctl`, which isn't on MCP. The drafter can't approve, and an MCP role can't double as an approver (`gate.py`, `registry.py`). | `tests/test_gate.py::test_drafter_cannot_approve`, `tests/test_gate.py::test_agent_role_is_not_an_approver`, `tests/test_registry.py::test_mcp_role_cannot_double_as_approver` |
| Overriding a flag without a reason, or a big bill without the controller | Review flags need a written reason, bills over the threshold need the controller, and block flags can only be rejected (`gate.py`). | `tests/test_gate.py::test_review_flags_need_an_override_reason`, `tests/test_gate.py::test_over_threshold_needs_a_controller`, `tests/test_gate.py::test_block_flags_can_only_be_rejected` |
| Two approvers racing, or an approval that fails halfway | The gate claims the draft before it creates the bill, and a failed ERP write puts the draft back (`gate.py`, `approvals.py`). | `tests/test_gate.py::test_cannot_decide_twice`, `tests/test_gate.py::test_erp_failure_reopens_the_draft`, `tests/test_approvals.py::test_parallel_servers_never_collide` |
| Editing, deleting or cutting off the end of the audit log | A hash chain, plus the chain head kept in SQLite. `apctl audit verify` names the first bad entry, and archiving keeps the chain head (`audit.py`). | `tests/test_audit.py::test_modified_entry_is_named`, `tests/test_audit.py::test_rehashed_forgery_still_breaks_the_link`, `tests/test_audit.py::test_truncated_tail_is_detected`, `tests/test_audit.py::test_archive_keeps_a_chain_head_whose_log_is_gone` |
| Bank numbers leaking into tool results, logs or the queue | Every tool result and audit entry is masked (`masking.py`), and the queue keeps only the last 4 digits and a keyed hash (`sealing.py`). | `tests/test_server.py::test_find_vendor_masks_bank_numbers`, `tests/test_audit.py::test_bank_numbers_are_masked_before_writing`, `tests/test_gate.py::test_the_queue_never_holds_bank_numbers_in_full`, `tests/test_gate.py::test_approval_compares_sealed_numbers_in_full` |

## What this doesn't cover

- `apctl` trusts `--role` and `--actor`, so anyone who can run it can claim to be the controller. Real roles would come from SSO groups, with each decision signed.
- Someone who can write both the audit log and its chain head can rewrite history. The head would need to live somewhere the server can't write.
- The document check reads text. A PDF or a scan needs OCR in the intake, and the server checks against whatever text the intake stored.
- Dates and line descriptions aren't checked against the document.
- Vendor bank details can't change at all here. A real system needs a Treasury workflow with a callback to the number on file and a second person, which is outside this repo.
- The agent's summary goes in front of the approver. `apctl` labels it untrusted and prints the live re-check with it, but a persuasive summary is still a way to talk to a person (`tests/test_apctl.py::test_list_show_approve` checks the label).
- How well the model spots injected instructions is measured by the eval: 34 cases I wrote, on one model. That's evidence, not a guarantee.
