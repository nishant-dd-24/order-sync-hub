"""Which classes talk to the two systems. SYNC_MODE is the only switch."""

import httpx

from hub.clients import Erp, Shopify
from hub.odoo import Odoo


def clients(settings, http: httpx.Client) -> tuple[Shopify, Erp | Odoo]:
    """The mock and the real Shopify have the same API. For another ERP, name its class here."""
    erp = Odoo if settings.sync_mode == "live" else Erp
    return Shopify(settings, http), erp(settings, http)
