"""Provider dropdown for the Options Chain screen (provider design spec §12.4).

Built **from the registry enumeration** — ``service.list_providers()`` — never
a hard-coded list (§12.4).  Shows each provider's ``display_name`` (the stable
id is only ever the option *key*); unavailable providers stay listed but
disabled with an `` (unavailable)`` suffix and their reason as a tooltip.

Flet 1.0.5 note (verified against the installed package): ``ft.Dropdown``
fires ``on_select`` (there is no ``on_change``), the chosen id lives on
``control.value``, and ``ft.DropdownOption`` accepts ``disabled=``.
"""

from __future__ import annotations

from typing import TYPE_CHECKING, Callable, Sequence

import flet as ft

if TYPE_CHECKING:  # pragma: no cover - typing only; the runtime path is duck-typed
    from ..providers.models import ProviderInfo

__all__ = ["build_provider_selector"]


def build_provider_selector(
    providers: "Sequence[ProviderInfo]",
    active_id: str,
    on_select: Callable[[str], None],
) -> ft.Dropdown:
    """The ``chain-provider-select`` dropdown (§12.3 frozen key).

    ``active_id`` stays the selected ``value`` even when that provider is
    unavailable — the screen then shows the failure on load and the user picks
    again; the UI never auto-substitutes another provider (§10.3, §12.4).
    """
    options = [
        ft.DropdownOption(
            key=p.id,
            text=p.display_name + ("" if p.available else " (unavailable)"),
            disabled=not p.available,
            # Unavailable entries lead with the reason; others describe the source.
            tooltip=(p.unavailable_reason or p.description or None)
            if not p.available
            else (p.description or None),
        )
        for p in providers
    ]
    selector = ft.Dropdown(
        key="chain-provider-select",
        label="Data source",
        value=active_id,
        width=280,
        dense=True,
        options=options,
    )
    selector.on_select = lambda e=None: on_select(selector.value)
    return selector