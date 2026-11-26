"""Compatibility facade for the stateful signing ticket workflow."""

from ..retest_bench.signing import *  # noqa: F401,F403
from ..retest_bench.signing import (  # noqa: F401
    Record,
    SigningDesk,
    basis_evidence,
    create_desk,
    resolve_combinations,
    sign_retest_orders,
    sign_ticket,
    supplement_ticket,
    ticket_issuance_basis,
)

TicketDesk = SigningDesk
TicketLedger = SigningDesk
RetestTicketDesk = SigningDesk
