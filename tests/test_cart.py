"""Picnic cart: ranking, add, remove, get and the cart sensor."""

import pytest

from homeassistant.core import HomeAssistant
from homeassistant.exceptions import ServiceValidationError

from custom_components.picnic_grocy.cart import rank
from custom_components.picnic_grocy.const import DOMAIN

from .test_init import _setup


def test_rank_prefers_whole_word_then_stock() -> None:
    entries = [
        ("s1", "Dovgan Gezuckerte Kondensmilch", 0.0),
        ("s2", "Edeka Bio Frische Weidemilch 1,5%", 2.0),
        ("s3", "Milch 3,5%", 0.0),
    ]
    assert [c.picnic_id for c in rank(entries, "Milch")] == ["s3", "s2", "s1"]
    assert [c.picnic_id for c in rank(entries[:2], "milch")] == ["s2", "s1"]
    assert rank(entries, "Käse") == []


async def _with_known_products(hass):
    entry, picnic, grocy = await _setup(hass)
    grocy.prods[2] = {"id": 2, "name": "Edeka Bio Weidemilch"}
    grocy.prods[3] = {"id": 3, "name": "Dovgan Kondensmilch"}
    grocy.barcodes["picnic:s100"] = 2
    grocy.barcodes["picnic:s400"] = 3
    grocy.stock.append((2, {"amount": 2}))
    return entry, picnic, grocy


async def test_add_by_name(hass: HomeAssistant) -> None:
    entry, picnic, _ = await _with_known_products(hass)
    result = await hass.services.async_call(
        DOMAIN, "add_to_cart", {"product": "milch", "amount": 2}, blocking=True, return_response=True
    )
    assert result["picnic_id"] == "s100"
    assert result["name"] == "Edeka Bio Weidemilch"
    assert result["alternatives"] == ["Dovgan Kondensmilch"]
    assert result["amount_in_cart"] == 2
    assert picnic.cart == {"s100": ("Milch 3,5%", 2)}
    await hass.async_block_till_done()
    state = hass.states.get("sensor.speisekammer_warenkorb") or next(
        s for s in hass.states.async_all("sensor") if s.entity_id.endswith("_cart")
    )
    assert state.state == "2"
    assert state.attributes["items"][0]["name"] == "Milch 3,5%"


async def test_add_unknown_product(hass: HomeAssistant) -> None:
    await _with_known_products(hass)
    with pytest.raises(ServiceValidationError):
        await hass.services.async_call(
            DOMAIN, "add_to_cart", {"product": "Käse"}, blocking=True, return_response=True
        )


async def test_remove_by_cart_or_grocy_name(hass: HomeAssistant) -> None:
    _, picnic, _ = await _with_known_products(hass)
    picnic.cart = {"s100": ("Milch 3,5%", 3), "s200": ("Spaghetti", 1)}
    result = await hass.services.async_call(
        DOMAIN, "remove_from_cart", {"product": "Milch", "amount": 1}, blocking=True, return_response=True
    )
    assert result["removed"] == 1 and result["remaining"] == 2
    # Grocy name, not Picnic's: still found; no amount = all pieces.
    result = await hass.services.async_call(
        DOMAIN, "remove_from_cart", {"product": "Weidemilch"}, blocking=True, return_response=True
    )
    assert result["removed"] == 2
    assert picnic.cart == {"s200": ("Spaghetti", 1)}
    with pytest.raises(ServiceValidationError):
        await hass.services.async_call(
            DOMAIN, "remove_from_cart", {"product": "Eier"}, blocking=True, return_response=True
        )


async def test_get_cart(hass: HomeAssistant) -> None:
    _, picnic, _ = await _with_known_products(hass)
    picnic.cart = {"s200": ("Spaghetti", 2)}
    result = await hass.services.async_call(
        DOMAIN, "get_cart", {}, blocking=True, return_response=True
    )
    assert result["total_count"] == 2
    assert result["total_price"] == 2.58
    assert result["items"][0]["price"] == 2.58


def test_similar_names() -> None:
    from custom_components.picnic_grocy.cart import similar

    names = ["Edeka Bio Bio Frische Weidemilch 1,5%", "Barilla Spaghettoni", "Dovgan Kondensmilch"]
    assert similar(names, "Edeka Bio Frische Weide-Milch")[0] == names[0]
    assert similar(names, "Spaghettoni n.5 Barilla") == ["Barilla Spaghettoni"]
    assert similar(names, "Zahnpasta") == []


async def test_cart_shows_what_is_at_home(hass: HomeAssistant) -> None:
    _, picnic, grocy = await _with_known_products(hass)
    grocy.stock.append((2, {"amount": 1}))
    result = await hass.services.async_call(
        DOMAIN, "add_to_cart", {"product": "Weidemilch"}, blocking=True, return_response=True
    )
    assert result["in_stock"] == 3
    cart = await hass.services.async_call(DOMAIN, "get_cart", {}, blocking=True, return_response=True)
    assert cart["already_at_home"] == [
        {"name": "Milch 3,5%", "amount": 1, "in_stock": 3.0, "best_before_date": None}
    ]


async def test_lookup_barcode_via_picnic_and_assign(hass: HomeAssistant) -> None:
    _, _, grocy = await _with_known_products(hass)
    result = await hass.services.async_call(
        DOMAIN, "lookup_barcode", {"barcode": "4000000000100", "assign": True},
        blocking=True, return_response=True,
    )
    assert result["source"] == "picnic"
    assert result["product_name"] == "Edeka Bio Weidemilch"
    assert result["assigned"] is True
    assert grocy.barcodes["4000000000100"] == 2
    # Next time Grocy knows it directly.
    result = await hass.services.async_call(
        DOMAIN, "lookup_barcode", {"barcode": "4000000000100"}, blocking=True, return_response=True
    )
    assert result["source"] == "grocy"


async def test_lookup_barcode_suggestions(hass: HomeAssistant) -> None:
    from unittest.mock import patch

    await _with_known_products(hass)
    with patch(
        "custom_components.picnic_grocy.cart.product_lookup",
        return_value=("Dovgan Gezuckerte Kondensmilch", "openfoodfacts"),
    ):
        result = await hass.services.async_call(
            DOMAIN, "lookup_barcode", {"barcode": "4000000000999", "assign": True},
            blocking=True, return_response=True,
        )
    # Picnic knows the EAN, but the article was never bought → no product, suggestions.
    assert result["source"] is None and result["picnic_id"] == "s999"
    assert result["suggestions"][0] == "Dovgan Kondensmilch"


async def test_gtin_redirects(hass: HomeAssistant, aioclient_mock) -> None:
    from custom_components.picnic_grocy.picnic_api import PicnicClient

    aioclient_mock.get(
        "https://picnic.app/de/qr/gtin/123",
        status=302,
        headers={"Location": "https://picnic.app/de/link/product;id=s1120037"},
    )
    aioclient_mock.get(
        "https://picnic.app/de/qr/gtin/999",
        status=302,
        headers={"Location": "http://picnic.app/de/link/store/storefront"},
    )
    session = aioclient_mock.create_session(hass.loop)
    client = PicnicClient(session, "DE")
    assert await client.article_id_by_gtin("123") == "s1120037"
    assert await client.article_id_by_gtin("999") is None
    await session.close()


async def test_unknown_barcode_suggests_recent_and_creates(hass: HomeAssistant) -> None:
    from unittest.mock import patch

    _, _, grocy = await _with_known_products(hass)
    grocy.log.extend(
        [
            {"id": 1, "product_id": 1, "transaction_type": "purchase", "undone": 0},
            {"id": 2, "product_id": 2, "transaction_type": "purchase", "undone": 0},
            {"id": 3, "product_id": 2, "transaction_type": "consume", "undone": 0},
        ]
    )
    with patch(
        "custom_components.picnic_grocy.cart.product_lookup", return_value=(None, None)
    ):
        result = await hass.services.async_call(
            DOMAIN, "lookup_barcode", {"barcode": "4032254771197"},
            blocking=True, return_response=True,
        )
    assert result["off_name"] is None
    assert result["suggestions_recent"] is True
    assert result["suggestions"][0] == "Edeka Bio Weidemilch"

    with patch(
        "custom_components.picnic_grocy.coordinator.PicnicGrocyCoordinator.estimate_later"
    ) as later:
        created = await hass.services.async_call(
            DOMAIN, "create_from_barcode", {"barcode": "4032254771197", "name": "Shampoo Kamille"},
            blocking=True, return_response=True,
        )
    later.assert_called_once_with([created["product_id"]])
    assert created["created"] is True and created["name"] == "Shampoo Kamille"
    assert grocy.barcodes["4032254771197"] == created["product_id"]
    again = await hass.services.async_call(
        DOMAIN, "lookup_barcode", {"barcode": "4032254771197"}, blocking=True, return_response=True
    )
    assert again["source"] == "grocy" and again["product_name"] == "Shampoo Kamille"


async def test_open_databases_fallback(hass: HomeAssistant, aioclient_mock) -> None:
    from custom_components.picnic_grocy.off_api import parse_opengtindb, product_lookup

    aioclient_mock.get(
        "https://world.openfoodfacts.org/api/v2/product/4032254771197.json",
        json={"status": 0},
    )
    aioclient_mock.get(
        "https://world.openbeautyfacts.org/api/v2/product/4032254771197.json",
        json={"product": {"product_name": "", "generic_name_de": "Shampoo Kamille", "brands": "Balea,dm"}},
    )
    session = aioclient_mock.create_session(hass.loop)
    assert await product_lookup(session, "4032254771197") == (
        "Balea Shampoo Kamille", "openbeautyfacts"
    )
    await session.close()
    text = "error=0\n---\nname=Duschgel\ndetailname=Duschgel Sensitive\nvendor=Isana\n"
    assert parse_opengtindb(text) == "Isana Duschgel"
    assert parse_opengtindb("error=1\n") is None
