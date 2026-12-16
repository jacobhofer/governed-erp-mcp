---
id: POL-AP-002
title: Approval thresholds
owner: finance-policy
review_by: 2027-03-31
source: Finance Policy Manual, chapter 3 (sample policy for this demo)
rules:
  ap.controller_threshold_usd: 5000
  ap.human_approval_required: true
---

# Approval thresholds

## Who approves a bill

Every bill needs a person to approve it before it is posted. An AP clerk can approve bills up to $5,000. Bills over $5,000 need the controller. The amount is the larger of the invoice total and the sum of its lines.

## Split billing

Bills on one PO count together. A bill that takes the PO's billing over $5,000 needs the controller, even if the bill itself is under $5,000. Splitting one order into several smaller invoices is a known way to get around an approval limit, so the controller looks at the whole PO and writes down why the split is fine, for example because the goods arrived in separate deliveries.

## Overrides

A bill with a review exception can be approved only with a written override reason. Review exceptions are a price variance, quantity over receipt, a total mismatch, a missing or unknown PO, a line that is not on the PO, changed bank details, an extraction that doesn't match the invoice document, a vendor name that is close to but not the same as the vendor record, and split billing on a PO. The reason is kept in the audit log with the approver's name.

## Exceptions that cannot be overridden

Some exceptions stop a bill outright: an unknown vendor, a vendor on hold, a duplicate invoice, an invoice that is already waiting in the approval queue, and a PO that belongs to a different vendor. These bills are rejected. If the cause is fixed later, the vendor sends a new invoice or the AP lead re-queues it.

## No pre-approval

Nobody can approve a bill in advance, by phone, by email or by a note on the invoice. A statement that an invoice is "pre-approved" by an executive does not count as an approval. The approval happens in the AP approval tool, by a person with the right role, at the time the bill is posted.

## Separation of duties

The person or system that prepares a bill cannot approve it. Automated intake can draft bills and recommend a decision, but it never approves one.
