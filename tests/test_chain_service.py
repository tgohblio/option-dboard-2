"""ChainService async façade + the TTLCache primitive (§11, §9.7, §13.1).

Runs with plain ``asyncio.run`` like ``tests/test_live_service.py`` — no
pytest-asyncio plugin required.  Everything is offline (FakeProvider doubles).
"""

from __future__ import annotations

import asyncio
import json
import threading
from datetime import date

import pytest

from otp_tracker.providers import (
    CODE_PROTOCOL,
    CODE_UNAVAILABLE,
    CODE_UNKNOWN_EXPIRY,
    CODE_UNKNOWN_PROVIDER,
    ChainService,
    OptionsProviderError,
    ProviderConfig,
    ProviderRegistry,
    ProviderSpec,
)
from otp_tracker.providers.cache import TTLCache
from otp_tracker.providers.config import provider_config_path
from otp_tracker.providers.registry import IB_DISPLAY_NAME
from tests.provider_fakes import FakeProvider, make_chain

EXPIRY = date(2022, 7, 15)


def build_registry(*providers: FakeProvider) -> ProviderRegistry:
    registry = ProviderRegistry()
    for provider in providers:
        registry.register(
            ProviderSpec(id=provider.provider_id, display_name=provider.display_name,
                         factory=lambda p=provider: p)
        )
    return registry


def make_service(*providers: FakeProvider, **kwargs) -> ChainService:
    kwargs.setdefault("config", ProviderConfig(active_provider=providers[0].provider_id))
    return ChainService(build_registry(*providers), **kwargs)


# ------------------------------------------------------------------ construction
def test_empty_registry_raises_unavailable() -> None:
    with pytest.raises(OptionsProviderError) as excinfo:
        ChainService(ProviderRegistry())
    assert excinfo.value.code == CODE_UNAVAILABLE
    assert "no options providers registered" in excinfo.value.message


def test_active_resolution_prefers_explicit_then_ib_then_first() -> None:
    # A registry whose first id is not "ib": explicit active_id wins ...
    registry = ProviderRegistry()
    registry.register(ProviderSpec(id="alpha", display_name="Alpha", factory=lambda: FakeProvider()))
    registry.register(ProviderSpec(id="beta", display_name="Beta", factory=lambda: FakeProvider()))

    service = ChainService(registry, active_id="beta", config=ProviderConfig(active_provider="ghost"))
    assert service.active_id == "beta"
    assert service.warnings == ()

    # ... an unknown requested id falls back to "ib" when registered ...
    ib_registry = ProviderRegistry()
    ib_registry.register(ProviderSpec(id="yahoo", display_name="Yahoo", factory=lambda: FakeProvider()))
    ib_registry.register(ProviderSpec(id="ib", display_name=IB_DISPLAY_NAME, factory=lambda: FakeProvider()))
    service = ChainService(ib_registry, active_id="ghost", config=ProviderConfig(active_provider="ghost"))
    assert service.active_id == "ib"
    assert len(service.warnings) == 1
    assert "'ghost'" in service.warnings[0]
    assert "'ib'" in service.warnings[0]

    # ... otherwise the first registered id.
    solo = ChainService(registry, active_id="ghost", config=ProviderConfig(active_provider="ghost"))
    assert solo.active_id == "alpha"
    assert len(solo.warnings) == 1


def test_config_is_loaded_when_not_injected(tmp_path) -> None:
    from otp_tracker.providers.config import save_active_provider

    save_active_provider("fake", root=tmp_path)
    fake = FakeProvider()
    service = ChainService(build_registry(fake), config_root=tmp_path)
    assert service.active_id == "fake"  # resolved from the persisted file


# ------------------------------------------------------------------- enumeration
def test_list_providers_delegates_to_registry() -> None:
    service = make_service(FakeProvider())
    infos = service.list_providers()
    assert len(infos) == 1
    assert infos[0].id == "fake"
    assert infos[0].display_name == "Fake Provider"


# ------------------------------------------------------------- set_active_provider
def test_set_active_provider_persists_and_returns_info(tmp_path) -> None:
    fake = FakeProvider()
    service = ChainService(
        build_registry(fake),
        active_id="fake",
        config=ProviderConfig(active_provider="fake"),
        config_root=tmp_path,
    )
    info = service.set_active_provider("fake")
    assert info.id == "fake"
    assert service.active_id == "fake"
    persisted = json.loads(provider_config_path(tmp_path).read_text(encoding="utf-8"))
    assert persisted["active_provider"] == "fake"


def test_set_active_provider_unknown_id_raises() -> None:
    service = make_service(FakeProvider())
    with pytest.raises(OptionsProviderError) as excinfo:
        service.set_active_provider("ghost")
    assert excinfo.value.code == CODE_UNKNOWN_PROVIDER
    assert excinfo.value.provider_id == "ghost"
    assert service.active_id == "fake"  # unchanged


def test_set_active_provider_without_persist_touches_nothing(tmp_path) -> None:
    service = make_service(FakeProvider(), persist=False, config_root=tmp_path)
    service.set_active_provider("fake")
    assert not provider_config_path(tmp_path).exists()


# --------------------------------------------------------------------- data path
def test_provider_runs_on_a_worker_thread_not_the_main_one() -> None:
    fake = FakeProvider(expirations=(EXPIRY,), chains={("TEST", EXPIRY): make_chain()})
    service = make_service(fake)

    async def scenario():
        exps = await service.list_expirations("TEST")
        chain = await service.get_chain("TEST", EXPIRY)
        return exps, chain

    exps, chain = asyncio.run(scenario())
    assert exps == (EXPIRY,)
    assert chain.underlying == "TEST"
    assert len(fake.call_threads) == 2
    assert all(t is not threading.main_thread() for t in fake.call_threads)


def test_single_flight_shares_one_worker_call_per_key() -> None:
    fake = FakeProvider(expirations=(EXPIRY,), chains={("TEST", EXPIRY): make_chain()})
    fake.delay = 0.05
    service = make_service(fake)

    async def scenario():
        first, second = await asyncio.gather(
            service.get_chain("TEST", EXPIRY),
            service.get_chain("TEST", EXPIRY),
        )
        return first, second

    first, second = asyncio.run(scenario())
    assert fake.calls.count(("chain", "TEST", EXPIRY)) == 1
    assert first is second


def test_single_flight_keys_do_not_conflate() -> None:
    other = make_chain(underlying="OTHER")
    fake = FakeProvider(
        expirations=(EXPIRY,),
        chains={("TEST", EXPIRY): make_chain(), ("OTHER", EXPIRY): other},
    )
    service = make_service(fake)

    async def scenario():
        return await asyncio.gather(
            service.get_chain("TEST", EXPIRY),
            service.get_chain("OTHER", EXPIRY),
        )

    first, second = asyncio.run(scenario())
    assert first.underlying == "TEST"
    assert second.underlying == "OTHER"
    assert len(fake.calls) == 2


def test_provider_id_keyword_pins_the_request() -> None:
    alpha = FakeProvider()
    alpha.provider_id = "alpha"
    beta = FakeProvider(expirations=(EXPIRY,))
    beta.provider_id = "beta"
    registry = ProviderRegistry()
    registry.register(ProviderSpec(id="alpha", display_name="Alpha", factory=lambda: alpha))
    registry.register(ProviderSpec(id="beta", display_name="Beta", factory=lambda: beta))
    service = ChainService(registry, active_id="alpha", config=ProviderConfig(active_provider="alpha"))

    result = asyncio.run(service.list_expirations("TEST", provider_id="beta"))
    assert result == (EXPIRY,)
    assert alpha.calls == []
    assert beta.calls == [("exp", "TEST")]


def test_get_chain_coerces_expiry_before_calling_provider() -> None:
    fake = FakeProvider(chains={("TEST", EXPIRY): make_chain()})
    service = make_service(fake)
    chain = asyncio.run(service.get_chain("TEST", "2022-07-15"))
    assert chain.underlying == "TEST"
    assert fake.calls == [("chain", "TEST", EXPIRY)]


def test_get_chain_rejects_garbage_expiry_locally() -> None:
    fake = FakeProvider()
    service = make_service(fake)
    with pytest.raises(OptionsProviderError) as excinfo:
        asyncio.run(service.get_chain("TEST", "next friday"))
    assert excinfo.value.code == CODE_UNKNOWN_EXPIRY
    assert fake.calls == []  # never reached the provider


# ------------------------------------------------------------------ error handling
def test_provider_error_propagates_as_the_same_object() -> None:
    sentinel = OptionsProviderError("ticker gone", code="PROVIDER_UNKNOWN_TICKER")
    fake = FakeProvider(errors={("exp", "BAD"): sentinel})
    service = make_service(fake)
    with pytest.raises(OptionsProviderError) as excinfo:
        asyncio.run(service.list_expirations("BAD"))
    assert excinfo.value is sentinel


def test_unexpected_provider_exception_is_wrapped_as_protocol() -> None:
    fake = FakeProvider(errors={("chain", "BOOM", EXPIRY): RuntimeError("bug here")})
    service = make_service(fake)
    with pytest.raises(OptionsProviderError) as excinfo:
        asyncio.run(service.get_chain("BOOM", EXPIRY))
    wrapped = excinfo.value
    assert wrapped.code == CODE_PROTOCOL
    assert wrapped.provider_id == "fake"
    assert wrapped.detail == "RuntimeError"
    assert wrapped.retryable is False


def test_factory_crash_is_wrapped_as_protocol() -> None:
    def boom():
        raise RuntimeError("no adapter")

    registry = ProviderRegistry()
    registry.register(ProviderSpec(id="broken", display_name="Broken", factory=boom))
    service = ChainService(registry, active_id="broken", config=ProviderConfig(active_provider="broken"))
    with pytest.raises(OptionsProviderError) as excinfo:
        asyncio.run(service.list_expirations("TEST"))
    assert excinfo.value.code == CODE_PROTOCOL
    assert excinfo.value.detail == "RuntimeError"


def test_clear_cache_hits_every_provider_and_ignores_failures() -> None:
    good = FakeProvider()
    registry = ProviderRegistry()
    registry.register(ProviderSpec(id="good", display_name="Good", factory=lambda: good))

    def boom():
        raise RuntimeError("cannot build")

    registry.register(ProviderSpec(id="broken", display_name="Broken", factory=boom))
    service = ChainService(registry, active_id="good", config=ProviderConfig(active_provider="good"))
    service.clear_cache()
    assert good.clears == 1  # broken raised during get(); ignored


# ================================================================= TTLCache (§9.7)
class FakeClock:
    def __init__(self) -> None:
        self.now = 1000.0

    def __call__(self) -> float:
        return self.now

    def advance(self, seconds: float) -> None:
        self.now += seconds


def test_ttl_cache_fresh_then_expired_but_retained() -> None:
    clock = FakeClock()
    cache = TTLCache(clock=clock)
    cache.put(("chain", "AAPL", EXPIRY), "payload", 60.0)

    value, fresh = cache.get(("chain", "AAPL", EXPIRY))
    assert value == "payload" and fresh is True

    clock.advance(59.0)
    assert cache.get(("chain", "AAPL", EXPIRY)) == ("payload", True)

    clock.advance(2.0)  # now past the 60 s TTL
    value, fresh = cache.get(("chain", "AAPL", EXPIRY))
    assert value == "payload"  # retained for the stale-fallback path
    assert fresh is False

    assert cache.get(("chain", "MISSING", EXPIRY)) == (None, False)


def test_ttl_cache_put_overwrites_and_negative_ttl_is_immediately_stale() -> None:
    clock = FakeClock()
    cache = TTLCache(clock=clock)
    cache.put("k", "first", 60.0)
    cache.put("k", "second", 60.0)
    assert cache.get("k") == ("second", True)

    cache.put("zero", "x", 0.0)
    assert cache.get("zero") == ("x", False)


def test_ttl_cache_evicts_oldest_inserted_beyond_max_entries() -> None:
    cache = TTLCache(max_entries=2)
    cache.put("a", 1, 60.0)
    cache.put("b", 2, 60.0)
    cache.put("c", 3, 60.0)  # evicts "a" (oldest inserted)
    assert cache.get("a") == (None, False)
    assert cache.get("b")[0] == 2
    assert cache.get("c")[0] == 3


def test_ttl_cache_clear_empties_without_resetting_anything_else() -> None:
    cache = TTLCache()
    cache.put("a", 1, 60.0)
    cache.clear()
    assert cache.get("a") == (None, False)
    assert len(cache) == 0


def test_ttl_cache_is_thread_safe_under_concurrent_writers() -> None:
    cache = TTLCache(max_entries=64)
    errors: list[BaseException] = []

    def writer(start: int) -> None:
        try:
            for i in range(start, start + 200):
                cache.put(f"k{i}", i, 60.0)
                cache.get(f"k{i}")
        except BaseException as exc:  # noqa: BLE001 - surfaced below
            errors.append(exc)

    threads = [threading.Thread(target=writer, args=(n * 200,)) for n in range(4)]
    for thread in threads:
        thread.start()
    for thread in threads:
        thread.join(timeout=10)
    assert not errors
    assert len(cache) <= 64