import pytest

from shop.cart import Item, apply_discount, subtotal, total_with_tax


def test_subtotal_adds_price_times_quantity():
    items = [Item("pen", 10.0, 2), Item("book", 25.5)]
    assert subtotal(items) == 45.5


def test_subtotal_empty_cart_is_zero():
    assert subtotal([]) == 0.0


def test_apply_discount():
    assert apply_discount(200.0, 10) == 180.0


def test_apply_discount_rejects_invalid_percent():
    with pytest.raises(ValueError):
        apply_discount(100.0, 120)


def test_total_with_tax():
    items = [Item("pen", 10.0, 2), Item("book", 25.5)]
    assert total_with_tax(items, discount_percent=10) == 48.32
