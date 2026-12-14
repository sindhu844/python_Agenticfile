"""Shopping-cart calculations."""

from dataclasses import dataclass

TAX_RATE = 0.18


@dataclass(frozen=True)
class Item:
    name: str
    price: float
    quantity: int = 1


def subtotal(items: list[Item]) -> float:
    """Sum of price x quantity for every item."""
    total = 0.0
    for i in range(len(items)):
        total += items[i].price * items[i].quantity
    return round(total, 2)


def apply_discount(amount: float, percent: float) -> float:
    """Reduce amount by percent (0-100)."""
    if not 0 <= percent <= 100:
        raise ValueError("percent must be between 0 and 100")
    return round(amount * (1 - percent / 100), 2)


def total_with_tax(items: list[Item], discount_percent: float = 0) -> float:
    """Subtotal, minus discount, plus tax."""
    discounted = apply_discount(subtotal(items), discount_percent)
    return round(discounted * (1 + TAX_RATE), 2)
