"""Finding the out-of-tree bootloader-entry provider (W10 step D).

Entering the ECU's bootloader and uploading the RAM kernel needs two things
this repository does not contain and will not:

* the kernel's own encryption -- the kernel is GPLv3 and not ours to ship; and
* the ECU's SecurityAccess keyset -- recovered, not published.

:func:`src.control.ecu_flash.upload_kernel` takes both as arguments for exactly
that reason, and ``config.ecu_flash.entry_provider`` names the operator's own
module that supplies them. This resolves that name, and nothing else: no
plugin registry, no search path, no discovery. One dotted path from one config
field, imported once at daemon start.

That does import operator-named code into the daemon. It is the operator's own
rig and their own module, reached from their own config file -- not a path
anything untrusted travels. The alternative, vendoring a GPL binary and a
published keyset into a public repository, is worse on every axis.
"""

from __future__ import annotations

from collections.abc import Callable
from importlib import import_module
from typing import TYPE_CHECKING, cast

if TYPE_CHECKING:  # pragma: no cover - typing only
    from src.config import CanaryConfig, EcuFlashConfig
    from src.control.ecu_flash import KernelLink

#: What a provider must return: ``(transport_name, kernel_bytes) -> KernelLink``.
BringUp = Callable[[str, bytes], "KernelLink"]


class EntryProviderError(RuntimeError):
    """The configured provider could not be loaded, or is not one."""


def load_entry_provider(flash_config: EcuFlashConfig, config: CanaryConfig) -> BringUp | None:
    """Import and call the configured provider factory, or return ``None``.

    ``None`` means no provider is configured -- a routine state, not a failure.
    A provider that is configured but cannot be loaded raises, because silently
    falling back to "this install cannot flash" would hide a typo in the one
    field that decides whether a flash is possible at all.
    """
    name = flash_config.entry_provider
    if name is None:
        return None
    module_path, _, attribute = name.partition(":")
    try:
        module = import_module(module_path)
    except ImportError as exc:
        raise EntryProviderError(
            f"ecu_flash.entry_provider names module {module_path!r}, which does not import: {exc}"
        ) from exc
    try:
        factory = getattr(module, attribute)
    except AttributeError as exc:
        raise EntryProviderError(
            f"ecu_flash.entry_provider names {attribute!r} in {module_path!r}, which has no "
            "such attribute"
        ) from exc
    if not callable(factory):
        raise EntryProviderError(
            f"ecu_flash.entry_provider names {name!r}, which is {type(factory).__name__}, "
            "not callable"
        )
    try:
        bring_up = factory(config)
    except Exception as exc:  # noqa: BLE001 - any provider failure is one refusal
        raise EntryProviderError(
            f"ecu_flash.entry_provider {name!r} raised {type(exc).__name__} when called: {exc}"
        ) from exc
    if not callable(bring_up):
        raise EntryProviderError(
            f"ecu_flash.entry_provider {name!r} returned {type(bring_up).__name__}, not a "
            "callable taking (transport_name, kernel_bytes)"
        )
    return cast("BringUp", bring_up)


__all__ = ["BringUp", "EntryProviderError", "load_entry_provider"]
