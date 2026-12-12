"""Fixtures."""

import pytest


@pytest.fixture(autouse=True)
def auto_enable_custom_integrations(enable_custom_integrations):
    """Enable loading custom_components in every test."""
    yield


@pytest.fixture(autouse=True)
def no_open_food_facts_search():
    """New products start an EAN search in the background: keep it offline."""
    from unittest.mock import AsyncMock, patch

    with patch(
        "custom_components.picnic_grocy.ean_finder.search_products",
        AsyncMock(return_value=[]),
    ):
        yield
