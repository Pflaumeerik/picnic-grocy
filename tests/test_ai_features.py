"""AI best-before estimate and the running-low forecast."""

from datetime import datetime, timedelta, timezone
import json

from homeassistant.core import HomeAssistant, ServiceCall, SupportsResponse

from custom_components.picnic_grocy.const import DOMAIN
from custom_components.picnic_grocy.forecast import forecast

from .test_init import _setup

NOW = datetime(2026, 12, 4, 12, tzinfo=timezone.utc)


def _consume(pid, days_ago, amount=1, **extra):
    ts = (NOW - timedelta(days=days_ago)).strftime("%Y-%m-%d %H:%M:%S")
    return {"product_id": pid, "transaction_type": "consume", "amount": -amount,
            "row_created_timestamp": ts, "undone": 0, "spoiled": 0, **extra}


def test_forecast_rate_and_lead_time() -> None:
    log = [_consume(1, d) for d in (20, 13, 6)]  # 3 in 20 days → ~1/week
    log += [_consume(2, d) for d in (2, 1)]  # too few events
    log += [_consume(3, d, spoiled=1) for d in (9, 8, 7)]  # thrown away: ignored
    log += [{"product_id": 1, "transaction_type": "purchase", "amount": 5,
             "row_created_timestamp": "2026-11-01 10:00:00"}]
    names = {1: "Milch", 2: "Eier", 3: "Salat"}
    low = forecast(log, {1: 0.0}, names, 4, NOW)
    assert [i["name"] for i in low] == ["Milch"]
    assert low[0]["days_left"] == 0 and 1.0 <= low[0]["per_week"] <= 1.2
    # One left lasts ~6.7 days: not within 4, but within 7.
    assert forecast(log, {1: 1.0}, names, 4, NOW) == []
    assert 6 <= forecast(log, {1: 1.0}, names, 7, NOW)[0]["days_left"] <= 7


async def _fake_ai(hass, answer):
    calls = []

    async def generate(call: ServiceCall):
        calls.append(call.data)
        return {"conversation_id": "c", "data": json.dumps(answer)}

    hass.states.async_set("ai_task.test", "unknown")
    hass.services.async_register("ai_task", "generate_data", generate,
                                 supports_response=SupportsResponse.ONLY)
    return calls


async def test_estimate_best_before_and_redate_stock(hass: HomeAssistant) -> None:
    entry, _, grocy = await _setup(hass)
    grocy.prods[2] = {"id": 2, "name": "Weidemilch", "default_best_before_days": 7, "location_id": 2}
    grocy.prods[3] = {"id": 3, "name": "Kaminholz", "default_best_before_days": 180}
    grocy.prods[1]["default_best_before_days"] = 365  # not a default → untouched
    grocy.entries[2] = [
        {"id": 50, "amount": 1, "purchased_date": "2026-12-01", "best_before_date": "2026-12-08",
         "location_id": 2, "price": 1.1, "open": 0},
        {"id": 51, "amount": 1, "purchased_date": "2026-12-01", "best_before_date": "2026-12-20",
         "location_id": 2, "price": 1.1, "open": 0},  # set by hand: keep
    ]
    calls = await _fake_ai(hass, {"items": [
        {"id": 2, "days": 10, "days_after_open": 5},
        {"id": 3, "days": 0, "days_after_open": 0},
    ]})
    result = await hass.services.async_call(DOMAIN, "estimate_best_before", {},
                                            blocking=True, return_response=True)
    assert "2: Weidemilch – Kühlschrank" in calls[0]["instructions"]
    assert "Spaghetti" not in calls[0]["instructions"]
    assert grocy.prods[2]["default_best_before_days"] == 10
    assert grocy.prods[2]["default_best_before_days_after_open"] == 5
    assert grocy.prods[3]["default_best_before_days"] == 0
    assert grocy.updated_entries == {50: {**grocy.updated_entries[50], "best_before_date": "2026-12-11"}}
    milk = next(c for c in result["changed"] if c["product_id"] == 2)
    assert milk["old_days"] == 7 and milk["stock_entries_updated"] == 1


async def test_forecast_sensor_and_todo(hass: HomeAssistant) -> None:
    from unittest.mock import patch

    added = []

    async def get_items(call):
        return {call.data["entity_id"][0] if isinstance(call.data["entity_id"], list)
                else call.data["entity_id"]: {"items": [{"summary": "Eier"}]}}

    async def add_item(call):
        added.append(call.data["item"])

    hass.states.async_set("todo.einkauf", "1")
    hass.services.async_register("todo", "get_items", get_items, supports_response=SupportsResponse.ONLY)
    hass.services.async_register("todo", "add_item", add_item)

    with patch("custom_components.picnic_grocy.forecast.dt_util.now", return_value=NOW):
        entry, _, grocy = await _setup(hass, {"forecast_todo": "todo.einkauf"})
        grocy.prods[2] = {"id": 2, "name": "Eier"}
        grocy.log = [_consume(1, d) for d in (20, 13, 6)] + [_consume(2, d) for d in (9, 5, 1)]
        result = await hass.services.async_call(DOMAIN, "get_forecast", {},
                                                blocking=True, return_response=True)
    assert [i["name"] for i in result["items"]] == ["Eier", "Spaghetti"]
    assert added == ["Spaghetti"]  # Eier is already on the list
    await hass.async_block_till_done()
    state = next(s for s in hass.states.async_all("sensor") if s.entity_id.endswith("running_low"))
    assert state.state == "2"


async def test_estimate_moves_frozen_goods(hass: HomeAssistant) -> None:
    entry, _, grocy = await _setup(hass, {"location_id": 3})

    async def locations():
        return [{"id": 2, "name": "Kühlschrank"}, {"id": 3, "name": "Küche"},
                {"id": 4, "name": "Tiefkühler", "is_freezer": 1}]

    grocy.locations = locations
    grocy.prods[5] = {"id": 5, "name": "Backofen Frites", "default_best_before_days": 180, "location_id": 3}
    grocy.prods[6] = {"id": 6, "name": "Salami", "default_best_before_days": 7, "location_id": 2}
    grocy.entries[5] = [{"id": 70, "amount": 1, "purchased_date": "2026-12-01",
                         "best_before_date": "2027-05-30", "location_id": 3, "price": 2, "open": 0}]
    await _fake_ai(hass, {"items": [
        {"id": 5, "days": 365, "days_after_open": 0, "storage": "freezer"},
        {"id": 6, "days": 30, "days_after_open": 7, "storage": "pantry"},
    ]})
    result = await hass.services.async_call(
        DOMAIN, "estimate_best_before", {"product_ids": [5, 6], "fix_location": True},
        blocking=True, return_response=True)
    assert grocy.prods[5]["location_id"] == 4
    assert grocy.prods[6]["location_id"] == 2  # never moved out of the fridge by the AI
    assert grocy.updated_entries[70]["location_id"] == 4
    assert grocy.updated_entries[70]["best_before_date"] == "2027-12-01"
    assert next(c for c in result["changed"] if c["product_id"] == 5)["moved_to"] == "Tiefkühler"
