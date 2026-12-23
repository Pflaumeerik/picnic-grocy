"""Pantry view, product actions, pictures and recipes."""

from datetime import timedelta
import json

import pytest

from homeassistant.core import HomeAssistant, ServiceCall, SupportsResponse
from homeassistant.exceptions import HomeAssistantError
from homeassistant.util import dt as dt_util
from pytest_homeassistant_custom_component.common import async_fire_time_changed

from custom_components.picnic_grocy.const import DOMAIN
from custom_components.picnic_grocy.pantry import emoji_for

from .test_init import _setup


def test_emoji() -> None:
    assert emoji_for("Edeka Bio Frische Weidemilch") == "🥛"
    assert emoji_for("Barilla Spaghettoni") == "🍝"
    assert emoji_for("Sidolin Glasreiniger") == "🧽"
    assert emoji_for("Irgendwas") == "🛒"


async def _ai(hass, answer):
    calls = []

    async def generate(call: ServiceCall):
        calls.append(call.data)
        return {"conversation_id": "c", "data": json.dumps(answer)}

    hass.states.async_set("ai_task.test", "unknown")
    hass.services.async_register("ai_task", "generate_data", generate,
                                 supports_response=SupportsResponse.ONLY)
    return calls


async def test_stock_actions_and_pictures(hass: HomeAssistant) -> None:
    entry, picnic, grocy = await _setup(hass)
    pantry = entry.runtime_data.pantry
    grocy.prods[2] = {"id": 2, "name": "Weidemilch", "location_id": 2, "default_best_before_days": 7}
    grocy.barcodes["picnic:s100"] = 2
    grocy.stock.append((2, {"amount": 2}))
    view = await pantry.async_stock()
    milk = next(p for p in view["products"] if p["id"] == 2)
    assert milk["emoji"] == "🥛" and milk["picnic_id"] == "s100" and milk["picture"] is False

    await pantry.async_action(2, "consume")
    await pantry.async_action(2, "spoil")
    assert grocy.consumed == [(2, 1, False), (2, 1, True)]
    await pantry.async_action(2, "add")
    assert grocy.stock[-1][0] == 2
    result = await pantry.async_action(2, "cart")
    assert result["picnic_id"] == "s100" and picnic.cart["s100"][1] == 1

    stats = await pantry.async_fetch_pictures([2])
    assert stats == {"picnic": 1, "off": 0, "missing": 0}
    assert grocy.prods[2]["picture_file_name"] == "picnic_grocy_2.jpg"
    assert (await pantry.async_picture(2))[0] == b"png-img100"


async def test_recipe_suggest_voice_and_cooked(hass: HomeAssistant) -> None:
    entry, picnic, grocy = await _setup(hass)
    recipes = entry.runtime_data.recipes
    grocy.prods[2] = {"id": 2, "name": "Weidemilch"}
    grocy.barcodes["picnic:s100"] = 2
    grocy.stock.append((2, {"amount": 1}))
    grocy.stock.append((1, {"amount": 1}))
    calls = await _ai(hass, {
        "title": "Milchreis", "why": "Die Milch muss weg.", "minutes": 30, "servings": 4,
        "ingredients": [
            {"name": "Milch", "amount": "1 l", "product_id": 2, "use": "all", "units": 1},
            {"name": "Reis", "amount": "250 g", "product_id": 999},
            {"name": "Spaghetti", "amount": "1", "product_id": 1, "use": "part"},
        ],
        "missing": [{"name": "Milch", "amount": "1 l", "optional": False}],
        "steps": ["Kochen"],
    })
    answer = await hass.services.async_call(DOMAIN, "suggest_recipe", {},
                                            blocking=True, return_response=True)
    assert "4 Personen" in calls[0]["instructions"] and "2: Weidemilch" in calls[0]["instructions"]
    assert answer["speech"].startswith("Wie wäre es mit Milchreis?")
    assert "Soll ich das in den Picnic-Warenkorb legen?" in answer["speech"]
    recipe = answer["recipe"]
    assert recipe["ingredients"][1]["product_id"] is None  # unknown id dropped

    yes = await hass.services.async_call(DOMAIN, "recipe_answer", {"answer": True},
                                         blocking=True, return_response=True)
    assert "Picnic-Warenkorb" in yes["speech"] and picnic.cart["s100"][1] == 1
    again = await hass.services.async_call(DOMAIN, "recipe_answer", {"answer": True},
                                           blocking=True, return_response=True)
    assert again["speech"] == "Ich habe gerade nichts gefragt."

    await hass.services.async_call(DOMAIN, "suggest_recipe", {"another": True},
                                   blocking=True, return_response=True)
    assert "Milchreis" in calls[1]["instructions"].split("Nicht vorschlagen")[1].split("\n")[0]

    cooked = await hass.services.async_call(DOMAIN, "recipe_cooked", {},
                                            blocking=True, return_response=True)
    assert cooked["rows"] == [
        {"product_id": 2, "name": "Weidemilch", "action": "consume", "amount": 1.0},
        {"product_id": 1, "name": "Spaghetti", "action": "open", "amount": 1.0},
    ]
    done = await hass.services.async_call(DOMAIN, "recipe_answer", {"answer": True},
                                          blocking=True, return_response=True)
    assert done["speech"].startswith("Erledigt")
    assert grocy.consumed == [(2, 1.0, False)] and grocy.opened == [1]

    saved = await recipes.async_save_current()
    assert recipes.favorites[0]["title"] == saved["title"] == "Milchreis"


async def test_recipe_check_from_photo(hass: HomeAssistant, tmp_path) -> None:
    hass.config.media_dirs = {"local": str(tmp_path)}
    entry, _, grocy = await _setup(hass)
    grocy.prods[2] = {"id": 2, "name": "Cremefine"}
    grocy.stock.append((2, {"amount": 2}))
    grocy.stock.append((1, {"amount": 1}))
    await _ai(hass, {"title": "Nudelauflauf", "items": [
        {"name": "Spaghetti", "amount": "400 g", "status": "have", "product_id": 1},
        {"name": "Sahne", "amount": "200 g", "status": "missing", "product_id": None,
         "substitute": {"name": "Cremefine", "product_id": 2}},
        {"name": "Parmesan", "amount": "50 g", "status": "missing", "product_id": None, "substitute": None},
    ]})
    result = await entry.runtime_data.receipts.async_analyze(b"x", "image/jpeg", None, "recipe")
    assert result["mode"] == "recipe"
    assert [i["status"] for i in result["items"]] == ["have", "missing", "missing"]
    assert result["recipe"]["missing"] == [{"name": "Parmesan", "amount": "50 g", "optional": False}]
    assert {i["product_id"] for i in result["recipe"]["ingredients"]} == {1, 2}
    assert not any((tmp_path / "kassenbons").iterdir())  # photo removed


def test_spoken_and_plain() -> None:
    from custom_components.picnic_grocy.recipes import _plain, spoken

    assert spoken("Edeka Bio Bio Frische Weidemilch 1,5%") == "Frische Weidemilch 1,5 Prozent"
    assert _plain("Die Burrata und die Tomaten (23, 63) müssen weg, die Pinsa (21) auch.") == (
        "Die Burrata und die Tomaten müssen weg, die Pinsa auch."
    )


async def test_phone_scanner(hass: HomeAssistant) -> None:
    from unittest.mock import patch

    entry, _picnic, grocy = await _setup(hass)
    pantry = entry.runtime_data.pantry
    grocy.prods[2] = {"id": 2, "name": "Weidemilch", "default_best_before_days": 7}
    grocy.barcodes["4000000000001"] = 2
    grocy.stock.append((2, {"amount": 2}))

    used = await pantry.async_scan("4000000000001", "consume")
    assert used["status"] == "done" and grocy.consumed == [(2, 1, False)]
    assert used["text"] == "Weidemilch: −1 (noch 1)"
    bought = await pantry.async_scan("4000000000001", "add")
    assert bought["text"] == "Weidemilch: +1 (jetzt 3)"

    with patch("custom_components.picnic_grocy.cart.product_lookup", return_value=("Balea Shampoo", "openbeautyfacts")):
        unknown = await pantry.async_scan("4032254771197", "add")
    assert unknown["status"] == "unknown" and unknown["name"] == "Balea Shampoo"

    with patch("custom_components.picnic_grocy.coordinator.PicnicGrocyCoordinator.estimate_later"):
        done = await pantry.async_scan_assign("4032254771197", "add", name="Balea Shampoo")
    assert done["status"] == "done" and grocy.barcodes["4032254771197"] == done["product_id"]
    assert done["text"] == "Balea Shampoo: +1 (jetzt 1)"

    # assign to an existing product while using it up
    done = await pantry.async_scan_assign("4000000000099", "consume", product_id=2)
    assert grocy.barcodes["4000000000099"] == 2 and done["text"].startswith("Weidemilch: −1")


async def test_recipe_vegetarian_variant_and_switch(hass: HomeAssistant) -> None:
    entry, _, grocy = await _setup(hass, {"veggie_variant": True})
    grocy.stock.append((1, {"amount": 1}))
    calls = await _ai(hass, {
        "title": "Spaghetti Bolognese", "why": "Geht schnell.", "minutes": 25, "servings": 4,
        "ingredients": [{"name": "Spaghetti", "amount": "500 g", "product_id": 1, "use": "all"}],
        "missing": [], "veggie": "Vegetarisch: eine Portion mit veganem Hack.", "steps": ["Kochen"],
    })
    answer = await hass.services.async_call(DOMAIN, "suggest_recipe", {},
                                            blocking=True, return_response=True)
    assert "isst jemand vegetarisch" in calls[0]["instructions"]
    assert "keine Namen" in calls[0]["instructions"]
    assert answer["recipe"]["veggie"] == "Vegetarisch: eine Portion mit veganem Hack."
    assert "veganem Hack" in answer["speech"]

    answer = await hass.services.async_call(DOMAIN, "suggest_recipe", {"vegetarian": True},
                                            blocking=True, return_response=True)
    assert "ganze Gericht muss vegetarisch" in calls[1]["instructions"]
    assert "isst jemand" not in calls[1]["instructions"]
    assert answer["recipe"]["vegetarian"] is True and answer["recipe"]["veggie"] is None


async def test_old_vegetarian_names_option_still_on(hass: HomeAssistant) -> None:
    entry, _, _ = await _setup(hass, {"vegetarians": "Antje"})
    assert "isst jemand vegetarisch" in entry.runtime_data.recipes._veggie_rule(False)


async def test_inventory_count_scan_and_book(hass: HomeAssistant) -> None:
    entry, _picnic, grocy = await _setup(hass)
    pantry = entry.runtime_data.pantry
    grocy.prods[2] = {"id": 2, "name": "Weidemilch", "default_best_before_days": 7, "location_id": 2}
    grocy.prods[3] = {"id": 3, "name": "Butter", "default_best_before_days": 30, "location_id": 2}
    grocy.prods[4] = {"id": 4, "name": "Bier", "default_best_before_days": 180, "location_id": 2}
    grocy.barcodes["4000000000001"] = 2
    grocy.stock.append((2, {"amount": 2}))
    grocy.stock.append((3, {"amount": 1}))
    grocy.stock.append((1, {"amount": 4, "location_id": 3}))
    grocy.stock.append((4, {"amount": 1, "location_id": 2}))  # one beer in the kitchen
    grocy.stock.append((4, {"amount": 2, "location_id": 3}))  # two in the cellar

    # the pantry lists a product once per location
    view = await pantry.async_stock()
    beers = sorted((p["location_id"], p["amount"], p["total"]) for p in view["products"] if p["id"] == 4)
    assert beers == [(2, 1.0, 3.0), (3, 2.0, 3.0)]

    # counting only identifies the product, nothing is booked
    found = await pantry.async_scan("4000000000001", "count")
    assert found["status"] == "found" and found["product_id"] == 2
    assert grocy.consumed == []

    # cellar (3): 3 beers counted (+1 there), spaghetti unchanged
    result = await pantry.async_inventory(
        3, [{"product_id": 4, "amount": 3}, {"product_id": 1, "amount": 4}]
    )
    assert grocy.inventoried[4]["new_amount"] == 4 and grocy.inventoried[4]["location_id"] == 3
    assert 1 not in grocy.inventoried and result["unchanged"] == 1

    # kitchen (2): milk 3 (+1), butter gone, beer gone – only from the kitchen
    result = await pantry.async_inventory(2, [{"product_id": 2, "amount": 3}], zero=[3, 4])
    assert grocy.inventoried[2]["new_amount"] == 3
    assert (3, 1.0, 2, "inventory-correction") in grocy.consumed_at
    assert (4, 1.0, 2, "inventory-correction") in grocy.consumed_at
    assert len(result["changed"]) == 3 and not result["failed"]

    # tile actions happen at the tile's location
    await pantry.async_action(4, "consume", location_id=3)
    assert grocy.consumed_at[-1][:3] == (4, 1, 3)


async def test_transfer_between_locations(hass: HomeAssistant) -> None:
    """Umlagern moves the amount at the source location; sole location becomes the default."""
    entry, _picnic, grocy = await _setup(hass)
    grocy.transferred = []

    async def transfer(pid, amount, loc_from, loc_to):
        grocy.transferred.append((pid, amount, loc_from, loc_to))

    grocy.transfer = transfer
    pid = 4
    grocy.prods[pid] = {"id": pid, "name": "Bier", "default_best_before_days": 180, "location_id": 3}
    grocy.stock = [(pid, {"amount": 3, "location_id": 3})]
    pantry = entry.runtime_data.pantry
    res = await pantry.async_transfer(3, 2, [pid, 999])
    assert grocy.transferred == [(pid, 3.0, 3, 2)]
    assert grocy.prods[pid]["location_id"] == 2
    assert [m["amount"] for m in res["moved"]] == [3.0]
    assert len(res["failed"]) == 1


async def test_new_product_asks_for_location(hass: HomeAssistant) -> None:
    from unittest.mock import patch

    entry, _picnic, grocy = await _setup(hass)
    pantry = entry.runtime_data.pantry
    later_path = "custom_components.picnic_grocy.coordinator.PicnicGrocyCoordinator.estimate_soon"
    with patch(later_path) as later:
        done = await pantry.async_scan_assign("4000000000011", "add", name="Bohnen", location_id=2)
    pid = done["product_id"]
    assert grocy.prods[pid]["location_id"] == 2
    assert grocy.stock[-1][0] == pid and grocy.stock[-1][1]["location_id"] == 2
    later.assert_called_once_with([pid])
    assert done["created"] is True

    # inventory: only identified, the product still gets the open location
    with patch(later_path):
        found = await pantry.async_scan_assign("4000000000012", "count", name="Mais", location_id=2)
    assert found["status"] == "found" and grocy.prods[found["product_id"]]["location_id"] == 2
    assert grocy.stock[-1][0] == pid


async def test_ai_keeps_chosen_location(hass: HomeAssistant) -> None:
    from unittest.mock import patch

    entry, _picnic, grocy = await _setup(hass)

    async def locations():
        return [{"id": 2, "name": "Kühlschrank"}, {"id": 3, "name": "Vorrat"},
                {"id": 4, "name": "Tiefkühler"}]

    grocy.locations = locations
    pid = max(grocy.prods) + 1
    calls = await _ai(hass, {"items": [{"id": pid, "days": 300, "days_after_open": 3, "storage": "freezer"}]})
    with (
        patch.object(entry.runtime_data.pantry, "async_fetch_pictures"),
        patch.object(entry.runtime_data.eans, "async_run"),
    ):
        created = await hass.services.async_call(
            DOMAIN, "create_from_barcode",
            {"barcode": "4000000000013", "name": "Erbsen", "location": "vorrat"},
            blocking=True, return_response=True,
        )
        assert not calls  # collected first
        async_fire_time_changed(hass, dt_util.utcnow() + timedelta(seconds=61))
        await hass.async_block_till_done(wait_background_tasks=True)
    assert created["product_id"] == pid and calls
    assert grocy.prods[pid]["default_best_before_days"] == 300
    assert grocy.prods[pid]["location_id"] == 3


async def test_unknown_location_creates_nothing(hass: HomeAssistant) -> None:
    import pytest
    from homeassistant.exceptions import ServiceValidationError

    _entry, _picnic, grocy = await _setup(hass)
    before = len(grocy.prods)
    with pytest.raises(ServiceValidationError):
        await hass.services.async_call(
            DOMAIN, "create_from_barcode",
            {"barcode": "4000000000014", "name": "Senf", "location": "Mond"}, blocking=True,
        )
    assert len(grocy.prods) == before


async def test_rename_and_merge_new_product(hass: HomeAssistant) -> None:
    entry, _picnic, grocy = await _setup(hass)
    pantry = entry.runtime_data.pantry
    created = await pantry.async_scan_assign("4000000000015", "count", name="Bohnen", location_id=2)
    pid = created["product_id"]
    await pantry.async_action(pid, "rename", "Kidneybohnen")
    assert grocy.prods[pid]["name"] == "Kidneybohnen"
    with pytest.raises(HomeAssistantError):  # an old product is never merged away
        await pantry.async_action(1, "merge", pid)
    await pantry.async_action(pid, "merge", 1)
    assert pid not in grocy.prods and grocy.barcodes["4000000000015"] == 1


async def test_product_name_from_photo(hass: HomeAssistant, tmp_path) -> None:
    hass.config.media_dirs = {"local": str(tmp_path)}
    entry, _, _ = await _setup(hass)
    calls = await _ai(hass, {"name": " Bonduelle Kidneybohnen 400 g "})
    result = await entry.runtime_data.receipts.async_product_name(b"x", "image/jpeg")
    assert result == {"name": "Bonduelle Kidneybohnen 400 g"} and calls[0]["attachments"]
    assert not any((tmp_path / "kassenbons").iterdir())


async def test_undo_scan(hass: HomeAssistant) -> None:
    entry, _picnic, grocy = await _setup(hass)
    pantry = entry.runtime_data.pantry
    grocy.barcodes["4000000000001"] = 1
    before = len(grocy.stock)
    bought = await pantry.async_scan("4000000000001", "add")
    assert bought["transaction_id"] and len(grocy.stock) == before + 1
    await pantry.async_scan_undo(1, bought["transaction_id"])
    assert len(grocy.stock) == before and 1 in grocy.prods

    # a product created by the wrong scan goes away together with its booking
    new = await pantry.async_scan_assign("4000000000016", "add", name="Falsch", location_id=2)
    undone = await pantry.async_scan_undo(new["product_id"], new["transaction_id"], True)
    assert undone["removed"] and new["product_id"] not in grocy.prods
    assert "4000000000016" not in grocy.barcodes

    # with stock left the product stays
    new = await pantry.async_scan_assign("4000000000017", "add", name="Doppelt", location_id=2)
    again = await pantry.async_scan("4000000000017", "add")
    undone = await pantry.async_scan_undo(new["product_id"], again["transaction_id"], True)
    assert not undone["removed"] and new["product_id"] in grocy.prods
    with pytest.raises(HomeAssistantError):
        await pantry.async_action(new["product_id"], "remove_new")
    with pytest.raises(HomeAssistantError):  # never an older product
        await pantry.async_action(1, "remove_new")


async def test_same_name_is_not_new(hass: HomeAssistant) -> None:
    entry, _picnic, _grocy = await _setup(hass)
    pantry = entry.runtime_data.pantry
    first = await pantry.async_scan_assign("4000000000018", "count", name="Mais", location_id=2)
    second = await pantry.async_scan_assign("4000000000019", "count", name="Mais", location_id=2)
    assert first["created"] is True and second["created"] is False
    assert first["product_id"] == second["product_id"]
