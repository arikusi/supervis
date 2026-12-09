"""Per-model token pricing.

One place to keep token prices. CostTracker computes the running dollar total
from these rates at record() time, so a session that mixes models (flash for
routine drive steps, pro when escalated) is billed correctly per tier.

DeepSeek rates are USD per 1M tokens, from api-docs.deepseek.com/quick_start/pricing
(verified 2026-12-09). The table holds the off-peak price. DeepSeek charges
double during peak hours: 01:00-04:00 and 06:00-10:00 UTC, Monday to Friday.
Chinese public holidays are billed off-peak all day; this module does not know
the holiday calendar, so on those days the estimate runs high rather than low.

Because supervis can point at any OpenAI-compatible endpoint, a model may have
no entry here at all. price_for() returns None in that case rather than guessing
— quoting DeepSeek's rates for somebody else's model would be worse than saying
nothing. Users can supply rates for their own models with a [pricing] section in
config.toml; see register_pricing(). Those are taken as flat, with no peak hours.
"""

from __future__ import annotations

from datetime import datetime, timezone

# model id -> (input_miss, input_cached, output) per 1M tokens
Rates = tuple[float, float, float]

_FLASH: Rates = (0.15, 0.003, 0.60)
_PRO: Rates = (0.66, 0.022, 1.98)

PRICING: dict[str, Rates] = {
    "deepseek-flash": _FLASH,
    "deepseek-v4-pro": _PRO,
    # Retired names the API still accepts. Requests are served by V4.1 Flash and
    # billed at the flash price, so that is what they cost here too.
    "deepseek-v4-flash": _FLASH,
    "deepseek-v4-flash-vision-exp": _FLASH,
    "deepseek-chat": _FLASH,
    "deepseek-reasoner": _FLASH,
}

PEAK_MULTIPLIER = 2.0
_PEAK_WINDOWS = ((1, 4), (6, 10))  # [start, end) hours, UTC

# Rates supplied by the user's config, for models this table has never heard of.
_USER_PRICING: dict[str, Rates] = {}


def register_pricing(model: str, input_miss: float, output: float, cached: float | None = None) -> None:
    """Teach the tracker what a model costs. Called from config loading.

    `cached` defaults to the cache-miss rate, which is the pessimistic reading:
    a provider without prompt caching bills every input token at full price.
    """
    _USER_PRICING[model] = (input_miss, cached if cached is not None else input_miss, output)


def clear_user_pricing() -> None:
    """Drop config-supplied rates. Exists so tests don't leak into each other."""
    _USER_PRICING.clear()


def is_peak(when: datetime | None = None) -> bool:
    """True during DeepSeek's peak-price hours."""
    now = (when or datetime.now(timezone.utc)).astimezone(timezone.utc)
    if now.weekday() >= 5:
        return False
    return any(start <= now.hour < end for start, end in _PEAK_WINDOWS)


def price_for(model: str, when: datetime | None = None) -> Rates | None:
    """Return (input_miss, input_cached, output) per 1M tokens, or None if unknown.

    `when` is the moment the tokens are billed; it defaults to now.
    """
    user = _USER_PRICING.get(model)
    if user:
        return user
    base = PRICING.get(model)
    if base is None:
        return None
    if is_peak(when):
        miss, cached, output = base
        return (miss * PEAK_MULTIPLIER, cached * PEAK_MULTIPLIER, output * PEAK_MULTIPLIER)
    return base
