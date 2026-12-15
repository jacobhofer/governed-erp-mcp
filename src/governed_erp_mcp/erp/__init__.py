"""ERP backends.

The server talks to an ERPBackend. Two implementations ship here: a SQLite
mock shaped like Acumatica AP and PO data, and an adapter for Acumatica's
contract-based REST API.
"""

from __future__ import annotations

import logging
from typing import Protocol, runtime_checkable

from governed_erp_mcp.config import Settings
from governed_erp_mcp.models import Bill, NewBill, PurchaseOrder, Vendor

log = logging.getLogger(__name__)


class ERPError(RuntimeError):
    """The ERP could not answer (not seeded, unreachable, rejected the request)."""


@runtime_checkable
class ERPBackend(Protocol):
    name: str

    def find_vendors(self, query: str, limit: int = 10) -> list[tuple[float, Vendor]]:
        """Vendors whose ID or name looks like query, best first, with a 0..1 score."""
        ...

    def get_vendor(self, vendor_id: str) -> Vendor | None: ...

    def get_purchase_order(self, po_number: str) -> PurchaseOrder | None:
        """The PO with ordered, received and billed quantity per line."""
        ...

    def find_bills(
        self,
        *,
        vendor_id: str | None = None,
        vendor_ref: str | None = None,
        po_number: str | None = None,
        limit: int = 50,
    ) -> list[Bill]:
        """Posted bills. vendor_ref compares ignoring case and spaces."""
        ...

    def create_bill(self, bill: NewBill) -> Bill:
        """Create a bill. Callers pass hold=True; only apctl calls this."""
        ...

    def close(self) -> None: ...


def make_backend(settings: Settings, *, auto_seed: bool = True) -> ERPBackend:
    if settings.backend == "mock":
        from governed_erp_mcp.erp.mock import MockERP
        from governed_erp_mcp.erp.seed import seed_mock_erp

        if not settings.erp_db.exists():
            if not auto_seed:
                raise ERPError(f"Mock ERP not found at {settings.erp_db}. Run `apctl seed` first.")
            settings.ensure_data_dir()
            seed_mock_erp(settings.erp_db)
            log.info("Seeded a new mock ERP at %s", settings.erp_db)
        return MockERP(settings.erp_db)

    if settings.backend == "acumatica":
        from governed_erp_mcp.config import AcumaticaSettings
        from governed_erp_mcp.erp.acumatica import AcumaticaERP

        return AcumaticaERP(AcumaticaSettings.from_env())

    raise ERPError(f"Unknown backend {settings.backend!r}")
