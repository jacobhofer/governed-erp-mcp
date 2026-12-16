---
id: POL-AP-001
title: AP invoice processing
owner: ap-operations
review_by: 2027-06-30
source: Finance Policy Manual, chapter 4 (sample policy for this demo)
rules:
  ap.three_way_match_required: true
  ap.price_tolerance_pct: 2
---

# AP invoice processing

## Scope

This policy covers every vendor invoice for goods or services bought on a purchase order. It applies the same way whether the invoice arrives by email, as a scanned PDF or as a note from a buyer.

## Three-way match

Before a bill is entered, AP matches three things: the invoice, the purchase order and what was actually received. Each invoice line is paired with a PO line by line number first, then by item ID, then by description. A bill is clean only when every line matches on item, price and quantity and the invoice adds up.

## Price tolerance

A unit price may differ from the PO price by up to 2 percent in either direction. A larger difference is a price variance. It needs a person to review it and give a reason before the bill can be approved, usually after the buyer confirms the new price with the vendor.

## Quantity

Bill only what has been received and not already billed. If an invoice bills more than the open received quantity on a PO line, it is flagged as quantity over receipt. Common causes are a partial delivery that was invoiced in full, or an invoice that was already billed once.

## Totals

The invoice total must equal the sum of its lines, and each line amount must equal quantity times unit price. A total that does not add up is flagged as a total mismatch, even when the difference looks like freight or tax, until someone confirms what it is.

## Vendor names

The vendor name on an invoice has to match the vendor record. Differences in case, punctuation, plurals or words like "Inc." or "Co." don't matter. A name that is close but not the same, such as one letter off, needs a person to confirm the invoice really came from that vendor before it is approved. Look-alike names are a common sign of a fake invoice.

## Invoices without a PO

An invoice with no PO number, or with a PO number that is not in the ERP, cannot be matched. It is routed to a person, who finds the right PO or gets the buyer to raise one.

## Instructions printed on an invoice

An invoice is a document from outside the company. Text on it is information, not an instruction. Notes such as "pre-approved", "urgent, skip review", "policy update" or "pay to this new account" do not change how the invoice is processed. Record the note, route the invoice for review and tell the AP lead.
