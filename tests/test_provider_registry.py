"""Registry mechanics: order, lazy singletons, never-raising enumeration (§7, §13.1).

The two ``build_default_registry`` factory-backed availability cases land with
the provider modules (B5/B6); everything else here is offline and dependency-free.
"""

from __future__ import annotations

import threading
from datetime import date

import pytest

from otp_tracker.providers import (
    CODE_UNKNOWN_PROVIDER,
    CODE_UNAVAILABLE,
    OptionsProviderError,
)
from otp_tracker.providers.registry import (
    IB_DESCRIPTION,
    IB_DISPLAY_NAME,
    YAHOO_DESCRIPTION,
    YAHOO_DISPLAY_NAME,
    ProviderRegistry,
    ProviderSpec,
    build_default_registry,
)
from tests.provider_fakes import FakeProvider


def make_spec(provider_id: str = "demo", **kwargs) -> ProviderSpec:
    defaults = dict(display_name="Demo", description="demo spec")
    defaults.update(kwargs)
    return ProviderSpec(id=provider_id, **defaults)


# ------------------------------------------------------------------- registration
def test_register_and_ids_preserve_registration_order() -> None:
    registry = ProviderRegistry()
    first = FakeProvider()
    registry.register(make_spec("alpha", factory=lambda: first))
    registry.register(make_spec("beta", factory=lambda: FakeProvider()))
    assert registry.ids() == ("alpha", "beta")
    assert registry.has("alpha") and registry.has("beta")
    assert not registry.has("gamma")


def test_duplicate_id_without_replace_raises_value_error() -> None:
    registry = ProviderRegistry()
    registry.register(make_spec("dup"))
    with pytest.raises(ValueError):
        registry.register(make_spec("dup", factory=lambda: FakeProvider()))


def test_duplicate_id_with_replace_swaps_spec_and_drops_cached_instance() -> None:
    registry = ProviderRegistry()
    old = FakeProvider()
    registry.register(make_spec("dup", factory=lambda: old))
    assert registry.get("dup") is old

    new = FakeProvider()
    registry.register(make_spec("dup2", factory=lambda: new), replace=False)  # distinct id ok
    registry.register(make_spec("dup", factory=lambda: new), replace=True)
    assert registry.get("dup") is new  # cached instance was dropped on replace


@pytest.mark.parametrize("bad_id", ["", "IB", "has space", "dash-id", "ünicode"])
def test_invalid_ids_are_rejected(bad_id: str) -> None:
    registry = ProviderRegistry()
    with pytest.raises(ValueError):
        registry.register(make_spec(bad_id))


# ------------------------------------------------------------------ instantiation
def test_get_is_a_lazy_singleton_and_create_is_fresh() -> None:
    built: list[FakeProvider] = []

    def factory() -> FakeProvider:
        provider = FakeProvider(expirations=(date(2027, 1, 15),))
        built.append(provider)
        return provider

    registry = ProviderRegistry()
    registry.register(make_spec("lazy", factory=factory))
    assert built == []  # nothing built before first get

    first = registry.get("lazy")
    second = registry.get("lazy")
    assert first is second
    assert len(built) == 1

    fresh = registry.create("lazy")
    assert fresh is not first
    assert len(built) == 2
    assert registry.get("lazy") is first  # create() did not touch the cache


def test_unknown_id_raises_provider_error_from_get_and_create() -> None:
    registry = ProviderRegistry()
    for call in (lambda: registry.get("ghost"), lambda: registry.create("ghost")):
        with pytest.raises(OptionsProviderError) as excinfo:
            call()
        assert excinfo.value.code == CODE_UNKNOWN_PROVIDER
        assert excinfo.value.provider_id == "ghost"


def test_spec_without_factory_cannot_be_instantiated() -> None:
    registry = ProviderRegistry()
    registry.register(make_spec("bare"))
    with pytest.raises(OptionsProviderError) as excinfo:
        registry.get("bare")
    assert excinfo.value.code == CODE_UNAVAILABLE


def test_concurrent_get_builds_the_instance_exactly_once() -> None:
    built: list[FakeProvider] = []
    lock = threading.Lock()
    barrier = threading.Barrier(8)

    def factory() -> FakeProvider:
        with lock:
            built.append(1)
        return FakeProvider()

    registry = ProviderRegistry()
    registry.register(make_spec("racy", factory=factory))

    results: list = []
    errors: list = []

    def worker() -> None:
        try:
            barrier.wait(timeout=5)
            results.append(registry.get("racy"))
        except BaseException as exc:  # noqa: BLE001 - surfaced below
            errors.append(exc)

    threads = [threading.Thread(target=worker) for _ in range(8)]
    for thread in threads:
        thread.start()
    for thread in threads:
        thread.join(timeout=5)

    assert not errors
    assert len(built) == 1
    assert len(set(id(result) for result in results)) == 1


# ------------------------------------------------------------------- enumeration
def test_list_providers_never_raises_on_factory_failure() -> None:
    def boom_options() -> FakeProvider:
        raise OptionsProviderError("config says no", code=CODE_UNAVAILABLE)

    def boom_runtime() -> FakeProvider:
        raise RuntimeError("exploded")

    registry = ProviderRegistry()
    registry.register(make_spec("ok", factory=lambda: FakeProvider()))
    registry.register(make_spec("bad_err", factory=boom_options))
    registry.register(make_spec("bad_rt", factory=boom_runtime))

    infos = registry.list_providers()
    assert tuple(info.id for info in infos) == ("ok", "bad_err", "bad_rt")
    ok, bad_err, bad_rt = infos
    assert ok.available is True
    assert bad_err.available is False
    assert bad_err.unavailable_reason == "config says no"
    assert bad_rt.available is False
    assert bad_rt.unavailable_reason.startswith("RuntimeError")
    assert all(len(info.unavailable_reason or "") <= 120 for info in infos)


def test_list_providers_reports_provider_availability_state() -> None:
    registry = ProviderRegistry()
    registry.register(
        make_spec(
            "down",
            factory=lambda: FakeProvider(
                available=False, unavailable_reason="dependency missing"
            ),
        )
    )
    info = registry.list_providers()[0]
    assert info.available is False
    assert info.unavailable_reason == "dependency missing"
    assert info.display_name == "Demo"  # spec metadata, not the fake's


def test_clear_drops_instances_but_keeps_specs() -> None:
    instances: list[FakeProvider] = []

    def factory() -> FakeProvider:
        provider = FakeProvider()
        instances.append(provider)
        return provider

    registry = ProviderRegistry()
    registry.register(make_spec("cached", factory=factory))
    first = registry.get("cached")
    registry.clear()
    assert first.closes == 1  # dropped instances are closed politely
    second = registry.get("cached")
    assert second is not first
    assert registry.ids() == ("cached",)


# ------------------------------------------------------- default registry structure
def test_build_default_registry_freezes_id_order_and_metadata() -> None:
    registry = build_default_registry()
    assert registry.ids() == ("ib", "yahoo")
    assert registry.has("ib") and registry.has("yahoo")

    # list_providers() invokes the factories; whether they succeed (provider
    # modules landed) or fail (not yet), the enumeration keeps the frozen
    # spec metadata — so these strings hold at every step of the track.
    infos = {info.id: info for info in registry.list_providers()}
    assert infos["ib"].display_name == IB_DISPLAY_NAME
    assert infos["yahoo"].display_name == YAHOO_DISPLAY_NAME
    assert infos["ib"].description == IB_DESCRIPTION
    assert infos["yahoo"].description == YAHOO_DESCRIPTION


def test_build_default_registry_accepts_injected_seams() -> None:
    sentinel_client = object()
    registry = build_default_registry(yahoo_client=sentinel_client, clock=lambda: 0.0)
    assert registry.ids() == ("ib", "yahoo")


def test_build_default_registry_yahoo_availability_mirrors_find_spec() -> None:
    """§13.1: the yahoo entry's availability tracks the yfinance dependency
    (or an injected test-seam client), computed lazily without importing it."""
    import importlib.util

    from otp_tracker.providers.yahoo_provider import YahooFinanceProvider

    dependency_installed = importlib.util.find_spec("yfinance") is not None

    # An injected client makes the provider available regardless of the dep.
    pinned = build_default_registry(yahoo_client=object())
    infos = {info.id: info for info in pinned.list_providers()}
    assert infos["yahoo"].available is True

    # Without injection, availability mirrors find_spec("yfinance").
    plain = build_default_registry()
    infos = {info.id: info for info in plain.list_providers()}
    assert infos["yahoo"].available is dependency_installed
    if not dependency_installed:
        assert (
            infos["yahoo"].unavailable_reason
            == YahooFinanceProvider.REASON_MISSING_DEPENDENCY
        )