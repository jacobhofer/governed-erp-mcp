from __future__ import annotations

import pytest

from governed_erp_mcp.config import ConfigError
from governed_erp_mcp.models import BankAccount, RemitTo
from governed_erp_mcp.sealing import KEY_ENV, compare_printed_bank, load_key, seal_invoice, sealed_comparer
from tests.helpers import make_invoice

RECORD = BankAccount(bank_name="First Example Bank", routing_number="961000017", account_number="4417820093")


def test_the_key_is_made_once_and_kept(tmp_path, monkeypatch):
    monkeypatch.delenv(KEY_ENV, raising=False)
    path = tmp_path / "bank.key"
    key = load_key(path)
    assert len(key) == 32 and path.exists()
    assert load_key(path) == key
    assert [p.name for p in tmp_path.iterdir()] == ["bank.key"]  # no temp files left behind


def test_the_key_can_come_from_the_environment(tmp_path, monkeypatch):
    monkeypatch.setenv(KEY_ENV, "ab" * 32)
    assert load_key(tmp_path / "bank.key") == bytes.fromhex("ab" * 32)
    assert not (tmp_path / "bank.key").exists()


@pytest.mark.parametrize("bad", ["not hex", "ab" * 16])
def test_a_bad_key_is_a_settings_error(tmp_path, monkeypatch, bad):
    monkeypatch.setenv(KEY_ENV, bad)
    with pytest.raises(ConfigError, match=KEY_ENV):
        load_key(tmp_path / "bank.key")


def test_sealing_keeps_the_last_4_digits_and_a_keyed_hash():
    key = bytes(range(32))
    invoice = make_invoice(remit_to={"bank_name": "B", "routing_number": "961000017", "account_number": "4417820093"})
    sealed, hashes = seal_invoice(invoice, key)
    assert sealed.remit_to == RemitTo(bank_name="B", routing_number="****0017", account_number="****0093")
    assert invoice.remit_to is not None and invoice.remit_to.account_number == "4417820093"  # the input is untouched
    assert set(hashes) == {"routing_number", "account_number", "key_id"}
    assert "4417820093" not in str(hashes)


def test_nothing_to_seal_without_full_numbers():
    key = bytes(32)
    assert seal_invoice(make_invoice(), key)[1] == {}
    masked = make_invoice(remit_to={"account_number": "****0093"})
    assert seal_invoice(masked, key) == (masked, {})


def test_sealed_numbers_compare_in_full():
    key = bytes(range(32))

    def verdict(account: str, compare_key: bytes = key) -> str:
        invoice = make_invoice(remit_to={"routing_number": "961000017", "account_number": account})
        sealed, hashes = seal_invoice(invoice, key)
        assert sealed.remit_to is not None
        return sealed_comparer(hashes, compare_key)(sealed.remit_to, RECORD)

    assert verdict("4417820093") == "same"
    assert verdict("9999990093") == "different"  # same last 4 digits, different account
    assert verdict("4417820093", compare_key=bytes(32)) == "unverifiable"


def test_numbers_printed_masked_compare_on_the_tail():
    assert compare_printed_bank(RemitTo(account_number="****0093"), RECORD) == "same"
    assert compare_printed_bank(RemitTo(account_number="****7731"), RECORD) == "different"
