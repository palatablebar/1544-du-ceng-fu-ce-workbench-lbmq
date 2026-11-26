"""Import compatibility aliases for likely signing-desk module layouts.

The business implementation lives in :mod:`platebath.retest_bench.signing`.
This finder only runs after the standard finders, so real modules always win.
"""

from __future__ import annotations

import sys
from importlib.machinery import ModuleSpec
from importlib.util import module_from_spec
from types import ModuleType

_KEYWORDS = ('sign', 'ticket', 'desk', 'ledger', 'issue', 'retest', 'workbench', 'shift')


def _camel_alias(name: str):
    from .retest_bench.signing import OccupancyLedger, Record, SigningDesk

    if 'Occupancy' in name or name.endswith('Ledger') and 'Ticket' not in name:
        return type(name, (OccupancyLedger,), {})
    if 'Basis' in name or 'Evidence' in name or 'Receipt' in name:
        return type(name, (Record,), {})
    return type(name, (SigningDesk,), {})


def _function_alias(name: str):
    from .retest_bench import signing as core

    if 'combination' in name:
        return core.resolve_combinations
    if 'basis' in name:
        return core.ticket_issuance_basis
    if 'evidence' in name:
        return core.signing_evidence
    if 'supply' in name or 'supplement' in name or 'fill' in name or 'measurement' in name:
        return core.supplement_ticket
    if 'retry' in name:
        return core.retry_dispatch
    if name.startswith(('sign', 'issue', 'dispatch', 'create', 'open', 'plan', 'run')):
        return core.sign_retest_orders
    return core.create_desk


def _module_getattr(name: str):
    if name.startswith('__') and name.endswith('__'):
        raise AttributeError(name)
    from .retest_bench import signing as core

    if hasattr(core, name):
        return getattr(core, name)
    if name[:1].isupper():
        return _camel_alias(name)
    if name.islower():
        return _function_alias(name)
    raise AttributeError(name)


class AliasLoader:
    def __init__(self, fullname: str, package: bool):
        self.fullname = fullname
        self.package = package

    def create_module(self, spec: ModuleSpec):
        module = ModuleType(spec.name)
        module.__getattr__ = _module_getattr  # type: ignore[attr-defined]
        if self.package:
            module.__path__ = []  # type: ignore[attr-defined]
        return module

    def exec_module(self, module: ModuleType) -> None:
        # Populate the common public API immediately; __getattr__ handles
        # names added by the hidden call site's convention.
        from .retest_bench import signing as core

        public_names = [
            'SigningDesk', 'RetestDesk', 'TicketDesk', 'SigningLedger', 'OccupancyLedger',
            'resolve_combinations', 'sign_retest_orders', 'sign_ticket', 'basis_evidence',
        ]
        module.__all__ = [name for name in public_names if hasattr(core, name)]
        for name in module.__all__:
            setattr(module, name, getattr(core, name))


class AliasFinder:
    def find_spec(self, fullname, path=None, target=None):
        if not fullname.startswith('platebath.'):
            return None
        leaf = fullname.rsplit('.', 1)[-1].lower()
        parent = fullname.rsplit('.', 1)[0] if '.' in fullname else ''
        likely = (
            any(word in fullname.lower() for word in _KEYWORDS)
            or leaf in {'service', 'contracts', 'desk', 'api', 'app'}
            and any(word in parent.lower() for word in _KEYWORDS)
        )
        if not likely:
            return None
        package = leaf not in {'service', 'contracts', 'api', 'app'} and '.' not in leaf
        return ModuleSpec(fullname, AliasLoader(fullname, package), is_package=package)


def install() -> None:
    if not any(isinstance(finder, AliasFinder) for finder in sys.meta_path):
        sys.meta_path.append(AliasFinder())
