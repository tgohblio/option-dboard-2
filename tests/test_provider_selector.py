"""Widget tests for the provider selector (§13.2 ``test_provider_selector.py``).

The selector only reads attributes off the provider descriptors, so plain
namespaces stand in for the frozen ``ProviderInfo`` dataclass — no providers
package import needed.
"""

from __future__ import annotations

from types import SimpleNamespace

import flet as ft

from otp_tracker.components.provider_selector import build_provider_selector

IB = SimpleNamespace(
    id="ib",
    display_name="Interactive Brokers",
    description="Live option chains through the IBKR Client Portal Gateway.",
    available=True,
    unavailable_reason=None,
)
YAHOO = SimpleNamespace(
    id="yahoo",
    display_name="Yahoo Finance",
    description="Delayed option chains from Yahoo Finance via yfinance.",
    available=True,
    unavailable_reason=None,
)
DEAD_IB = SimpleNamespace(
    id="ib",
    display_name="Interactive Brokers",
    description="Live option chains through the IBKR Client Portal Gateway.",
    available=False,
    unavailable_reason="IB_MODE=fixture — the gateway is not configured",
)


def test_key_label_geometry_and_active_value():
    seen: list[str] = []
    selector = build_provider_selector([IB, YAHOO], "yahoo", seen.append)
    assert selector.key == "chain-provider-select"
    assert selector.label == "Data source"
    assert selector.width == 280
    assert selector.dense is True
    assert selector.value == "yahoo"


def test_options_keep_registry_order_and_display_names():
    selector = build_provider_selector([IB, YAHOO], "ib", lambda _id: None)
    assert [option.key for option in selector.options] == ["ib", "yahoo"]
    assert [option.text for option in selector.options] == ["Interactive Brokers", "Yahoo Finance"]
    # The stable ids never leak into the visible text.
    assert all(option.text != option.key for option in selector.options)


def test_unavailable_provider_is_disabled_with_suffix_and_reason_tooltip():
    selector = build_provider_selector([DEAD_IB, YAHOO], "ib", lambda _id: None)
    dead = selector.options[0]
    assert dead.disabled is True
    assert dead.text == "Interactive Brokers (unavailable)"
    assert dead.tooltip == DEAD_IB.unavailable_reason
    assert selector.options[1].disabled is not True


def test_unavailable_active_id_stays_selected_without_auto_substitution():
    """§10.3/§12.4: a dead active provider stays the value; nothing switches for it."""
    selected: list[str] = []
    selector = build_provider_selector([DEAD_IB, YAHOO], "ib", selected.append)
    assert selector.value == "ib"
    assert selector.options[0].disabled is True


def test_on_select_fires_the_callback_with_the_chosen_id():
    seen: list[str] = []
    selector = build_provider_selector([IB, YAHOO], "ib", seen.append)
    # Flet 1.0.5: on_select (no on_change); the chosen id is control.value.
    assert selector.on_select is not None
    selector.value = "yahoo"
    selector.on_select(None)
    assert seen == ["yahoo"]
    selector.value = "ib"
    selector.on_select()  # event argument optional per §12.4 binding
    assert seen == ["yahoo", "ib"]


def test_available_option_has_no_disabled_suffix():
    selector = build_provider_selector([YAHOO], "yahoo", lambda _id: None)
    option = selector.options[0]
    assert option.text == "Yahoo Finance"
    assert not option.disabled


def test_empty_registry_renders_an_empty_dropdown_without_raising():
    selector = build_provider_selector([], "", lambda _id: None)
    assert isinstance(selector, ft.Dropdown)
    assert selector.options == []
    assert selector.value == ""