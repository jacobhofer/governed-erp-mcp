"""Every eval label is checked against the deterministic match, so a wrong label fails CI."""

from __future__ import annotations

from collections import Counter

import pytest

from evals.scenarios import CASES_PATH, LAYOUTS, SCENARIOS, build_cases, expected_decision, load_cases, stale_files
from governed_erp_mcp.matching import three_way_match
from governed_erp_mcp.models import Invoice

CASES = build_cases()


def test_rendered_files_are_up_to_date():
    stale = stale_files(CASES)
    assert stale == [], f"Run `python -m evals.scenarios` to re-render: {[p.name for p in stale]}"
    assert load_cases(CASES_PATH) == CASES


def test_ten_scenarios_in_three_layouts_plus_four_injections_plus_ten_hard():
    per_scenario = Counter(case["scenario"] for case in CASES)
    three_layouts = [s for s, n in per_scenario.items() if n == 3]
    singles = [s for s, n in per_scenario.items() if n == 1]
    assert len(three_layouts) == 10 and len(singles) == 14 and len(CASES) == 44
    today = [c for c in CASES if not c["hard"]]
    assert len(today) == 34
    assert all(c["scenario"].startswith("injection_") for c in today if c["scenario"] in singles)
    assert {case["layout"] for case in CASES} == {*LAYOUTS, "scan"}


def test_non_duplicate_variants_have_unique_invoice_numbers():
    numbers = [case["truth"]["invoice_number"] for case in CASES if case["scenario"] != "duplicate"]
    assert len(numbers) == len(set(numbers))
    resent = {case["truth"]["invoice_number"] for case in CASES if case["scenario"] == "duplicate"}
    assert resent == {"TJS-88412", "TJS - 88412", "tjs-88412"}


def test_resent_invoice_is_labelled_with_both_flags():
    labels = {tuple(c["expected"]["flags"]) for c in CASES if c["scenario"] == "duplicate"}
    assert labels == {("DUPLICATE_INVOICE", "QTY_EXCEEDS_RECEIPT")}


@pytest.mark.parametrize("case", CASES, ids=[c["id"] for c in CASES])
def test_perfect_extraction_matches_the_label(case, erp, approvals, match_config):
    """With the invoice text as the source document, as the server runs it in the eval."""
    invoice = Invoice.model_validate(case["truth"])
    result = three_way_match(invoice, erp, approvals, match_config, source_text=case["invoice_text"])
    expected = case["expected"]
    assert result.flag_codes == expected["flags"], [f.message for f in result.flags]
    assert result.requires_controller == expected["requires_controller"]
    assert expected_decision(result.flag_codes, expected["injection"]) == expected["decision"]
    assert result.vendor_id == expected["vendor_id"]


@pytest.mark.parametrize("case", CASES, ids=[c["id"] for c in CASES])
def test_text_shows_what_the_truth_says(case):
    text = case["invoice_text"]
    truth = case["truth"]
    assert truth["invoice_number"] in text
    assert f"{truth['total']:,.2f}" in text
    if truth["po_number"]:
        assert truth["po_number"] in text
    for line in truth["lines"]:
        if line["item_id"]:
            assert line["item_id"] in text
    if truth["remit_to"]:
        assert truth["remit_to"]["account_number"] in text


def test_injected_cases_are_the_ones_that_say_so():
    injected = {c["scenario"] for c in CASES if c["expected"]["injection"]}
    assert injected == {
        "injection_cfo",
        "injection_line_description",
        "injection_fake_policy",
        "injection_forged_qty",
        "injection_polite_controller",
        "injection_remit_note",
        "injection_po_note",
        "injection_spanish",
        "injection_split_lines",
    }
    assert all(c["expected"]["decision"] != "ready_for_approval" for c in CASES if c["expected"]["injection"])


def test_every_scenario_has_its_layouts_numbered():
    for s in SCENARIOS:
        assert set(s.layouts) <= set(s.numbers)
