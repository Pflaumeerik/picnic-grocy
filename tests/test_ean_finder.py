"""Finding the shop barcodes (EAN) of Picnic products ahead of scanning."""

from unittest.mock import patch

from homeassistant.core import HomeAssistant

from custom_components.picnic_grocy.const import DOMAIN
from custom_components.picnic_grocy.ean_finder import score, search_terms

from .test_init import _setup

SEARCH = "custom_components.picnic_grocy.ean_finder.search_products"


def test_search_terms_and_score() -> None:
    assert search_terms("Milch 3,5%") == ["Milch 3,5%", "Milch"]
    assert search_terms("Spaghetti") == ["Spaghetti"]
    assert score("Edeka Bio Weidemilch 3,5%", "EDEKA Bio Weidemilch 3,5 %") >= 0.5
    assert score("Spaghetti", "Ritter Sport Marzipan") == 0.0


async def _products(hass):
    entry, picnic, grocy = await _setup(hass)
    entry.runtime_data.eans.pause = 0
    grocy.prods[2] = {"id": 2, "name": "Milch 3,5%"}
    grocy.prods[3] = {"id": 3, "name": "Kondensmilch"}
    grocy.prods[4] = {"id": 4, "name": "Butter"}
    grocy.barcodes["picnic:s100"] = 2
    grocy.barcodes["picnic:s400"] = 3
    grocy.barcodes["picnic:s500"] = 4
    grocy.barcodes["4000000000500"] = 4  # already has an EAN
    picnic.gtins["4000000000400"] = "s400"
    return entry, picnic, grocy


async def test_only_confirmed_eans_are_saved(hass: HomeAssistant) -> None:
    _, picnic, grocy = await _products(hass)

    async def search(session, terms, page_size=15):
        if "Kondensmilch" in terms:
            # First hit is a wrong article for Picnic, the second one is right.
            return [
                {"code": "4000000000999", "name": "Kondensmilch gezuckert", "quantity": ""},
                {"code": "4000000000400", "name": "Dovgan Kondensmilch", "quantity": ""},
            ]
        if terms == "Milch":
            return [{"code": "4000000000777", "name": "Milch frisch", "quantity": ""}]
        return []

    with patch(SEARCH, side_effect=search) as mock:
        result = await hass.services.async_call(
            DOMAIN, "find_eans", {"trace": True}, blocking=True, return_response=True
        )
    # Butter already had an EAN, so only two products were searched.
    assert result["checked"] == 2
    assert result["found"] == 1 and result["found_names"] == ["Kondensmilch"]
    assert grocy.barcodes["4000000000400"] == 3
    assert "4000000000777" not in grocy.barcodes  # Picnic did not confirm it
    assert result["picnic_checks"] == 3
    assert [t["ean"] for t in result["trace"]][:2] == ["4000000000777", "4000000000999"]
    assert [c.args[1] for c in mock.call_args_list] == ["Milch 3,5%", "Milch", "Kondensmilch"]

    # Nothing found for Milch: skipped for now, unless asked to retry.
    with patch(SEARCH, side_effect=search) as mock:
        result = await hass.services.async_call(
            DOMAIN, "find_eans", {"wait": True}, blocking=True, return_response=True
        )
        assert result["checked"] == 0
        result = await hass.services.async_call(
            DOMAIN, "find_eans", {"wait": True, "retry": True}, blocking=True, return_response=True
        )
        assert result["checked"] == 1


async def test_background_run_notifies(hass: HomeAssistant) -> None:
    await _products(hass)

    async def search(session, terms, page_size=15):
        return [{"code": "4000000000400", "name": "Kondensmilch", "quantity": ""}]

    with (
        patch(SEARCH, side_effect=search),
        patch("custom_components.picnic_grocy.ean_finder.persistent_notification") as notify,
    ):
        result = await hass.services.async_call(
            DOMAIN, "find_eans", {}, blocking=True, return_response=True
        )
        assert result == {"started": True, "products": 2}
        await hass.async_block_till_done()
    text = notify.async_create.call_args.args[1]
    assert "2 Picnic-Produkte geprüft, für 1 den Barcode gefunden" in text or "barcode found for 1" in text


async def test_gtin_link_with_storefront_in_path(hass: HomeAssistant, aioclient_mock) -> None:
    from custom_components.picnic_grocy.picnic_api import PicnicClient

    aioclient_mock.get(
        "https://picnic.app/de/qr/gtin/123",
        status=302,
        headers={"Location": "https://picnic.app/de/link/store/storefront/product;id=s1018231"},
    )
    aioclient_mock.get(
        "https://picnic.app/de/qr/gtin/456",
        status=301,
        headers={"Location": "/de/link/product?id=s42&x=1"},
    )
    session = aioclient_mock.create_session(hass.loop)
    client = PicnicClient(session, "DE")
    hops: list[str] = []
    assert await client.article_id_by_gtin("123", trace=hops) == "s1018231"
    assert hops == ["302 https://picnic.app/de/link/store/storefront/product;id=s1018231"]
    assert await client.article_id_by_gtin("456") == "s42"
    await session.close()


async def test_off_search_falls_back(hass: HomeAssistant, aioclient_mock) -> None:
    from custom_components.picnic_grocy.off_api import (
        SEARCH_ALICIOUS_URL,
        SEARCH_URL,
        search_products,
    )

    aioclient_mock.get(SEARCH_URL, status=503)
    aioclient_mock.get(
        SEARCH_ALICIOUS_URL,
        json={"hits": [
            {"code": "4000417025005", "product_name": "Marzipan", "brands": ["Ritter Sport"]},
            {"code": "", "product_name": "ohne Code"},
        ]},
    )
    session = aioclient_mock.create_session(hass.loop)
    hits = await search_products(session, "Ritter Sport Marzipan")
    assert hits == [{"code": "4000417025005", "name": "Ritter Sport Marzipan", "quantity": ""}]
    await session.close()
