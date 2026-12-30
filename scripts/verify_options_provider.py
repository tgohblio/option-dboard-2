"""Live smoke check for the pluggable options providers (design §14.1 step B7).

Run from the project root after ``uv sync``::

    .venv/bin/python scripts/verify_options_provider.py
    # or: uv run python scripts/verify_options_provider.py

Prints the registry contents/order, the AAPL expiration list, the nearest
expiry chain's size and a sample row, and the error code a bogus ticker
produces.  Exits 0 only when every acceptance check passes:

* at least one AAPL expiration,
* a non-empty AAPL chain for the nearest expiry,
* ``PROVIDER_UNKNOWN_TICKER`` for the bogus symbol.

The IB entry is reported informationally (it needs a logged-in Client Portal
Gateway); its absence does not fail the run.  Yahoo calls are paced at the
configured interval (default 1 req/s), so the whole run takes a few seconds.
"""

from __future__ import annotations

import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT / "src") not in sys.path:
    sys.path.insert(0, str(ROOT / "src"))

from otp_tracker.providers import build_default_registry  # noqa: E402
from otp_tracker.providers.errors import (  # noqa: E402
    CODE_UNKNOWN_TICKER,
    OptionsProviderError,
)

TICKER = "AAPL"
BOGUS_TICKER = "ZZZZNOPE99"  # ≤12 chars: passes local validation, fails remotely


def main() -> int:
    registry = build_default_registry()
    infos = registry.list_providers()

    print("Registered providers (registration order):")
    for info in infos:
        if info.available:
            print(f"  - {info.id}: {info.display_name} [available]")
        else:
            print(f"  - {info.id}: {info.display_name} [UNAVAILABLE: {info.unavailable_reason}]")

    failures: list[str] = []
    try:
        yahoo = registry.get("yahoo")
    except OptionsProviderError as exc:
        print(f"\nFATAL: the yahoo provider could not be built: {exc.user_message}")
        return 1

    # 1) Expirations for a known liquid ticker.
    try:
        expirations = yahoo.list_expirations(TICKER)
    except OptionsProviderError as exc:
        print(f"\nFATAL: {TICKER} expirations failed: {exc.code}: {exc.user_message}")
        return 1
    print(f"\n{TICKER}: {len(expirations)} expirations")
    print(f"  first: {expirations[0].isoformat()}   last: {expirations[-1].isoformat()}")
    if not expirations:
        failures.append("no expirations returned")

    # 2) A non-empty normalized chain for the nearest expiry.
    expiry = expirations[0]
    try:
        chain = yahoo.get_chain(TICKER, expiry)
    except OptionsProviderError as exc:
        print(f"FATAL: {TICKER} {expiry.isoformat()} chain failed: {exc.code}: {exc.user_message}")
        return 1
    print(f"\n{TICKER} {expiry.isoformat()}: {len(chain.calls)} calls / {len(chain.puts)} puts")
    print(
        f"  underlying={chain.underlying_price} flags={chain.flags or '—'} "
        f"as_of={chain.as_of:%H:%M:%S}Z source={chain.source!r}"
    )
    if chain.is_empty:
        failures.append("empty chain")
    else:
        sample = chain.rows()[0]
        print(
            f"  sample: {sample.contract_symbol} strike={sample.strike:g} "
            f"bid={sample.bid} ask={sample.ask} mark={sample.mark} iv={sample.iv} "
            f"state={sample.quote_state} flags={sample.flags or '—'}"
        )

    # 3) Bogus ticker -> the contract's unknown-ticker code.
    try:
        yahoo.list_expirations(BOGUS_TICKER)
    except OptionsProviderError as exc:
        print(f"\nbogus ticker {BOGUS_TICKER!r} -> {exc.code}")
        if exc.code != CODE_UNKNOWN_TICKER:
            failures.append(f"bogus ticker produced {exc.code}, expected {CODE_UNKNOWN_TICKER}")
    else:
        failures.append("bogus ticker did not raise")

    if failures:
        print("\nSMOKE CHECK FAILED:")
        for failure in failures:
            print(f"  - {failure}")
        return 1
    print("\nSMOKE CHECK PASSED")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())