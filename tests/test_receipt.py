"""Shop receipts: AI answer parsing, analysis and booking."""

import json

import pytest

from homeassistant.core import HomeAssistant, ServiceCall, SupportsResponse
from homeassistant.exceptions import HomeAssistantError

from custom_components.picnic_grocy.receipt import _parse_json, normalize

from .test_init import _setup

AI_ANSWER = {
    "store": "EDEKA Seelow",
    "date": "2026-12-03",
    "total": 7.86,
    "items": [
        {"text": "SPAGHETTI 500G", "name": "Spaghetti", "amount": 2, "unit_price": 1.29,
         "product_id": 1, "chilled": False, "skip": False},
        {"text": "BIO VOLLM 3,8%", "name": "Bio Vollmilch 3,8%", "amount": 1, "unit_price": 1.49,
         "product_id": 999, "chilled": True, "skip": False},
        {"text": "PFAND 0,25", "name": "Pfand", "amount": 1, "unit_price": 0.25, "skip": True},
        {"text": "", "name": "", "amount": 1},
    ],
}


def test_parse_json_with_fences() -> None:
    assert _parse_json('```json\n{"a": 1}\n```') == {"a": 1}
    assert _parse_json('Hier: {"a": 2} fertig') == {"a": 2}
    with pytest.raises(HomeAssistantError):
        _parse_json("leider nichts")


def test_normalize_drops_unknown_ids_and_empty_lines() -> None:
    data = normalize(AI_ANSWER, {1})
    assert data["store"] == "EDEKA Seelow" and data["date"] == "2026-12-03"
    assert [i["product_id"] for i in data["items"]] == [1, None, None]
    assert data["items"][2]["skip"] is True
    assert normalize({"date": "3.12.", "items": []}, set())["date"] is None


async def _with_ai(hass, answer):
    calls = []

    async def generate(call: ServiceCall):
        calls.append(call.data)
        return {"conversation_id": "c", "data": json.dumps(answer)}

    hass.states.async_set("ai_task.gemini", "unknown")
    hass.services.async_register(
        "ai_task", "generate_data", generate, supports_response=SupportsResponse.ONLY
    )
    return calls


async def test_analyze_and_book(hass: HomeAssistant, tmp_path) -> None:
    hass.config.media_dirs = {"local": str(tmp_path)}
    entry, _, grocy = await _setup(hass)
    calls = await _with_ai(hass, AI_ANSWER)
    manager = entry.runtime_data.receipts

    result = await manager.async_analyze(b"\xff\xd8jpeg", "image/jpeg", "user")
    assert calls[0]["entity_id"] == "ai_task.gemini"
    assert "1: Spaghetti" in calls[0]["instructions"]
    assert calls[0]["attachments"][0]["media_content_id"].startswith(
        "media-source://media_source/local/kassenbons/"
    )
    assert result["items"][0]["product_name"] == "Spaghetti"
    photo = tmp_path / "kassenbons" / f"{result['receipt_id']}.jpg"
    assert photo.exists()

    booked = await manager.async_book(
        result["receipt_id"],
        {
            "store": "EDEKA Seelow",
            "date": "2026-12-03",
            "items": [
                {"name": "Spaghetti", "amount": 2, "unit_price": 1.29, "product_id": 1},
                {"name": "Bio Vollmilch 3,8%", "amount": 1, "unit_price": 1.49,
                 "product_id": "new", "chilled": True},
            ],
        },
    )
    assert booked["created"] == ["Bio Vollmilch 3,8%"]
    assert len(booked["booked"]) == 2 and booked["failed"] == []
    assert grocy.shops == {1: "EDEKA Seelow"}
    spaghetti = next(f for pid, f in grocy.stock if pid == 1)
    assert spaghetti["amount"] == 2 and spaghetti["price"] == 1.29
    assert spaghetti["shopping_location_id"] == 1
    assert spaghetti["purchased_date"] == "2026-12-03"
    new_id = next(p["id"] for p in grocy.prods.values() if p["name"] == "Bio Vollmilch 3,8%")
    assert grocy.prods[new_id]["location_id"] == 2  # chilled → Kühlschrank
    assert not photo.exists()  # photo deleted after booking
    with pytest.raises(HomeAssistantError):
        await manager.async_book(result["receipt_id"], {"items": []})


async def test_discard_deletes_photo(hass: HomeAssistant, tmp_path) -> None:
    hass.config.media_dirs = {"local": str(tmp_path)}
    entry, _, _ = await _setup(hass)
    await _with_ai(hass, AI_ANSWER)
    manager = entry.runtime_data.receipts
    result = await manager.async_analyze(b"x", "image/jpeg", None)
    await manager.async_discard(result["receipt_id"])
    assert not any((tmp_path / "kassenbons").iterdir())


async def test_no_ai_entity(hass: HomeAssistant, tmp_path) -> None:
    hass.config.media_dirs = {"local": str(tmp_path)}
    entry, _, _ = await _setup(hass)
    with pytest.raises(HomeAssistantError):
        await entry.runtime_data.receipts.async_analyze(b"x", "image/jpeg", None)
    assert not any((tmp_path / "kassenbons").iterdir())


async def test_shelf_photo_sets_inventory(hass: HomeAssistant, tmp_path) -> None:
    hass.config.media_dirs = {"local": str(tmp_path)}
    entry, _, grocy = await _setup(hass)
    grocy.stock.append((1, {"amount": 3}))
    calls = await _with_ai(hass, {"items": [
        {"text": "2 Packungen Nudeln", "name": "Spaghetti", "amount": 2, "product_id": 1},
        {"text": "Joghurtbecher", "name": "Bio Joghurt", "amount": 4, "product_id": None, "chilled": True},
    ]})
    manager = entry.runtime_data.receipts
    result = await manager.async_analyze(b"x", "image/jpeg", None, "shelf")
    assert "Kühlschrank, Tiefkühler, Regal" in calls[0]["instructions"]
    assert result["mode"] == "shelf"
    assert result["items"][0]["in_stock"] == 3
    assert {loc["name"] for loc in result["locations"]} == {"Kühlschrank", "Vorrat"}
    booked = await manager.async_book(result["receipt_id"], {
        "location_id": 2,
        "items": [
            {"name": "Spaghetti", "amount": 2, "product_id": 1},
            {"name": "Bio Joghurt", "amount": 4, "product_id": "new", "chilled": True},
        ],
    })
    # 3 lie elsewhere, 2 were photographed at location 2: only location 2 changes (3 + 2)
    assert grocy.inventoried[1]["new_amount"] == 5 and grocy.inventoried[1]["location_id"] == 2
    new_id = next(p["id"] for p in grocy.prods.values() if p["name"] == "Bio Joghurt")
    assert grocy.prods[new_id]["location_id"] == 2
    assert grocy.inventoried[new_id]["new_amount"] == 4
    assert booked["created"] == ["Bio Joghurt"]
    assert {b["name"] for b in booked["booked"]} == {"Spaghetti", "Bio Joghurt"}


async def test_shelf_photo_needs_location(hass: HomeAssistant, tmp_path) -> None:
    """Without a chosen location nothing is booked (it used to land at the default location)."""
    hass.config.media_dirs = {"local": str(tmp_path)}
    entry, _, grocy = await _setup(hass)
    await _with_ai(hass, {"items": [{"text": "Nudeln", "name": "Spaghetti", "amount": 2, "product_id": 1}]})
    manager = entry.runtime_data.receipts
    result = await manager.async_analyze(b"x", "image/jpeg", None, "shelf")
    with pytest.raises(HomeAssistantError):
        await manager.async_book(result["receipt_id"], {
            "location_id": "", "items": [{"name": "Spaghetti", "amount": 2, "product_id": 1}],
        })
    assert 1 not in grocy.inventoried


async def test_analyze_pdf_receipt(hass: HomeAssistant, tmp_path) -> None:
    """A PDF receipt (e.g. Kaufland) is stored as .pdf and sent as application/pdf."""
    hass.config.media_dirs = {"local": str(tmp_path)}
    entry, _, _ = await _setup(hass)
    calls = await _with_ai(hass, AI_ANSWER)
    manager = entry.runtime_data.receipts

    result = await manager.async_analyze(b"%PDF-1.7 bon", "application/octet-stream", "user")
    attachment = calls[0]["attachments"][0]
    assert attachment["media_content_type"] == "application/pdf"
    assert attachment["media_content_id"].endswith(".pdf")
    assert (tmp_path / "kassenbons" / f"{result['receipt_id']}.pdf").exists()


def test_discount_lines_are_dropped() -> None:
    from custom_components.picnic_grocy.receipt import normalize

    data = {
        "items": [
            {"name": "Bio Vollmilch", "text": "BIO VOLLM", "amount": 2, "unit_price": 1.29},
            {"name": "Rabatt", "text": "RABATT 20%", "amount": 1, "unit_price": -0.5},
            {"name": "Coupon Joghurt", "text": "COUPON", "amount": 1, "unit_price": None},
            {"name": "Preisvorteil", "text": "PREISVORTEIL", "amount": 1, "unit_price": 0.3},
            {"name": "Butter", "text": "BUTTER", "amount": 1, "unit_price": 2.19},
        ]
    }
    names = [it["name"] for it in normalize(data, set())["items"]]
    assert names == ["Bio Vollmilch", "Butter"]


async def test_long_receipt_retries_compact(hass: HomeAssistant, tmp_path) -> None:
    """Gemini MAX_TOKENS on a long receipt → second, compact request (rows as lists)."""
    from homeassistant.exceptions import HomeAssistantError

    hass.config.media_dirs = {"local": str(tmp_path)}
    entry, _, _ = await _setup(hass)
    calls = []

    async def generate(call: ServiceCall):
        calls.append(call.data)
        if len(calls) == 1:
            raise HomeAssistantError(
                "Sorry, I had a problem getting a response from Google Generative AI. "
                "Reason: FinishReason.MAX_TOKENS"
            )
        return {"conversation_id": "c", "data": json.dumps(
            {"store": "Kaufland", "date": "2026-12-30", "total": 282.25,
             "rows": [["Kartoffeln", 2, 1.79, None, 0], ["Gouda", 4, 1.59, None, 1]]}
        )}

    hass.states.async_set("ai_task.gemini", "unknown")
    hass.services.async_register(
        "ai_task", "generate_data", generate, supports_response=SupportsResponse.ONLY
    )
    result = await entry.runtime_data.receipts.async_analyze(b"%PDF-1.7 bon", "application/pdf", "u")
    assert len(calls) == 2
    assert "rows" in calls[1]["instructions"]
    assert [(it["name"], it["amount"], it["chilled"]) for it in result["items"]] == [
        ("Kartoffeln", 2, False), ("Gouda", 4, True)
    ]
    assert result["store"] == "Kaufland"
