"""Small helper around Home Assistant's AI Task (Gemini, Claude, OpenAI, Ollama …)."""

from __future__ import annotations

import json
import re
from typing import Any

from homeassistant.core import HomeAssistant
from homeassistant.exceptions import HomeAssistantError


def pick_entity(hass: HomeAssistant, configured: str | None = None) -> str:
    """Configured AI Task entity, else HA's preferred one, else the first available."""
    entities = hass.states.async_entity_ids("ai_task")
    if configured and configured in entities:
        return configured
    if not entities:
        raise HomeAssistantError(
            "Keine KI eingerichtet: Es fehlt eine AI-Task-Entität (z. B. Google Gemini oder Anthropic)"
        )
    prefs = hass.data.get("ai_task_preferences")
    preferred = getattr(prefs, "gen_data_entity_id", None) if prefs is not None else None
    return preferred if preferred in entities else sorted(entities)[0]


def parse_json(text: Any) -> dict[str, Any]:
    """JSON object from an AI answer (tolerates ``` fences and chatter around it)."""
    if isinstance(text, dict):
        return text
    raw = str(text or "").strip()
    raw = re.sub(r"^```(?:json)?\s*|\s*```$", "", raw, flags=re.IGNORECASE)
    start, end = raw.find("{"), raw.rfind("}")
    if start < 0 or end < start:
        raise HomeAssistantError("Die KI hat keine lesbare Antwort geliefert")
    try:
        return json.loads(raw[start : end + 1])
    except ValueError as err:
        raise HomeAssistantError("Die KI hat keine lesbare Antwort geliefert") from err


async def async_ai_json(
    hass: HomeAssistant,
    entity_id: str,
    task_name: str,
    instructions: str,
    attachments: list[dict[str, str]] | None = None,
) -> dict[str, Any]:
    """Run ai_task.generate_data and return the answer as a dict."""
    data: dict[str, Any] = {
        "task_name": task_name,
        "entity_id": entity_id,
        "instructions": instructions,
    }
    if attachments:
        data["attachments"] = attachments
    response = await hass.services.async_call(
        "ai_task", "generate_data", data, blocking=True, return_response=True
    )
    return parse_json((response or {}).get("data"))
