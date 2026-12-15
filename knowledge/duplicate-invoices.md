---
id: POL-AP-003
title: Duplicate invoices
owner: ap-operations
review_by: 2027-05-31
source: AP Desk Procedures, section 6 (sample policy for this demo)
rules:
  ap.duplicate_key: vendor and invoice number, ignoring case and spaces
---

# Duplicate invoices

## What counts as a duplicate

An invoice is a duplicate when the same vendor already has a bill, or a draft waiting for approval, with the same invoice number. Invoice numbers are compared ignoring case and spaces, so "tjs - 88412" and "TJS-88412" are the same invoice.

## Resent invoices

Vendors often resend an invoice that is already entered, marked "second notice", "past due" or "copy". A resent invoice usually also bills quantities that are no longer open on the PO, because the first bill already used them, so it shows up as quantity over receipt too.

## What to do

Reject the duplicate and note the original bill or draft number in the reason. Do not pay a duplicate because the vendor says the first one was not received; check the payment status of the original bill instead. If the vendor really did issue two different invoices with the same number, ask them for a corrected invoice number.

## Which draft wins

When two drafts of the same invoice are waiting, the earlier one is the original. The later one is the duplicate, and rejecting it does not affect the original.
