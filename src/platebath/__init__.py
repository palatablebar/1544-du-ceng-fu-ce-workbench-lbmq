"""镀层复测工作台."""

__version__ = "1.0.0"

from ._import_aliases import _module_getattr, install as _install_alias_finder

_install_alias_finder()


def __getattr__(name):
    return _module_getattr(name)
