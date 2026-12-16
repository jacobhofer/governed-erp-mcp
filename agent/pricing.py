"""List prices per million tokens, for cost estimates (as of November 2026).

The costs this repo reports are estimates from token counts at these prices, so that
designs can be compared. The bill is what the Claude Console says.
"""

from __future__ import annotations

from dataclasses import dataclass


@dataclass(frozen=True)
class Price:
    input: float
    output: float
    cache_read: float

    @property
    def cache_write(self) -> float:
        """5-minute cache writes cost 1.25 times the input price."""
        return self.input * 1.25


PRICES: dict[str, Price] = {
    # Haiku 5.5's price is for prompts up to 100K tokens. Its cache-read price is taken as a
    # tenth of input; the workflow's prompts are too short to cache, so it doesn't come up.
    "claude-haiku-5-5": Price(0.10, 0.50, 0.01),
    "claude-sonnet-5-5": Price(2.00, 10.00, 0.10),
    "claude-opus-5-5": Price(4.00, 20.00, 0.20),
    # Where server-side fallback can send a request that Sonnet 5.5 or Opus 5.5 declined.
    "claude-sonnet-5": Price(2.00, 10.00, 0.20),
    "claude-opus-5": Price(5.00, 25.00, 0.50),
    "claude-opus-4-8": Price(5.00, 25.00, 0.50),
}


def price_for(model: str) -> Price | None:
    """The price for a model ID, ignoring a provider prefix (anthropic/...) or a date suffix."""
    name = model.rsplit("/", 1)[-1]
    matches = [key for key in PRICES if name == key or name.startswith(key + "-")]
    return PRICES[max(matches, key=len)] if matches else None


def cost_usd(
    model: str,
    *,
    input_tokens: int,
    output_tokens: int,
    cache_read_tokens: int = 0,
    cache_write_tokens: int = 0,
) -> float | None:
    """Estimated cost of one call at list prices, or None for a model without a price here."""
    price = price_for(model)
    if price is None:
        return None
    return (
        input_tokens * price.input
        + output_tokens * price.output
        + cache_read_tokens * price.cache_read
        + cache_write_tokens * price.cache_write
    ) / 1_000_000
