"""Minimal async client for the Grocy REST API."""

from __future__ import annotations

import base64
from typing import Any
from urllib.parse import quote

import aiohttp

_TIMEOUT = aiohttp.ClientTimeout(total=30)


class GrocyError(Exception):
    """Grocy API error."""


class GrocyAuthError(GrocyError):
    """API key rejected."""


def _transaction_id(rows: Any) -> str | None:
    """Transaction of a booking, needed to undo it."""
    if isinstance(rows, list) and rows and isinstance(rows[0], dict):
        return rows[0].get("transaction_id") or None
    return None


class GrocyClient:
    """Async Grocy client."""

    def __init__(self, session: aiohttp.ClientSession, url: str, api_key: str) -> None:
        self._session = session
        self._base = url.rstrip("/")
        if self._base.endswith("/api"):
            self._base = self._base[: -len("/api")]
        self._headers = {"GROCY-API-KEY": api_key, "Accept": "application/json"}

    async def _request(
        self, method: str, path: str, payload: Any = None, ok_404: bool = False
    ) -> Any:
        try:
            async with self._session.request(
                method,
                f"{self._base}/api{path}",
                json=payload,
                headers=self._headers,
                timeout=_TIMEOUT,
            ) as resp:
                if resp.status in (401, 403):
                    raise GrocyAuthError(f"HTTP {resp.status}")
                if resp.status == 204:
                    return None
                text = await resp.text()
                try:
                    data = await resp.json(content_type=None) if text else None
                except ValueError as err:
                    raise GrocyError(
                        f"No JSON from Grocy (HTTP {resp.status}) – wrong URL or port?"
                    ) from err
                if resp.status == 400 and ok_404:
                    return None
                if resp.status >= 400:
                    msg = data.get("error_message") if isinstance(data, dict) else text
                    raise GrocyError(f"HTTP {resp.status}: {msg}")
                return data
        except aiohttp.ClientError as err:
            raise GrocyError(f"Connection error: {err}") from err

    async def system_info(self) -> dict[str, Any]:
        """Check connection and key."""
        data = await self._request("GET", "/system/info")
        if not isinstance(data, dict) or "grocy_version" not in data:
            raise GrocyError("Unexpected answer – is this really Grocy?")
        return data

    async def locations(self) -> list[dict[str, Any]]:
        return await self._request("GET", "/objects/locations") or []

    async def quantity_units(self) -> list[dict[str, Any]]:
        return await self._request("GET", "/objects/quantity_units") or []

    async def product_groups(self) -> list[dict[str, Any]]:
        return await self._request("GET", "/objects/product_groups") or []

    async def products(self) -> list[dict[str, Any]]:
        return await self._request("GET", "/objects/products") or []

    async def shopping_locations(self) -> list[dict[str, Any]]:
        return await self._request("GET", "/objects/shopping_locations") or []

    async def create_shopping_location(self, name: str) -> int:
        data = await self._request("POST", "/objects/shopping_locations", {"name": name})
        return int(data["created_object_id"])

    async def product_barcodes(self) -> list[dict[str, Any]]:
        return await self._request("GET", "/objects/product_barcodes") or []

    async def stock_overview(self) -> list[dict[str, Any]]:
        """Products currently in stock with their amount."""
        return await self._request("GET", "/stock") or []

    async def stock_all(self) -> list[dict[str, Any]]:
        """All stock entries (batches) with their location, amount and best-before date."""
        return await self._request("GET", "/objects/stock") or []

    async def product_by_barcode(self, barcode: str) -> dict[str, Any] | None:
        """Product details for a barcode, or None if unknown."""
        data = await self._request(
            "GET", f"/stock/products/by-barcode/{quote(barcode, safe='')}", ok_404=True
        )
        if isinstance(data, dict) and data.get("product"):
            return data["product"]
        return None

    async def create_product(self, fields: dict[str, Any]) -> int:
        data = await self._request("POST", "/objects/products", fields)
        return int(data["created_object_id"])

    async def add_barcode(self, product_id: int, barcode: str, note: str) -> None:
        await self._request(
            "POST",
            "/objects/product_barcodes",
            {"product_id": product_id, "barcode": barcode, "note": note},
        )

    async def update_product(self, product_id: int, fields: dict[str, Any]) -> None:
        await self._request("PUT", f"/objects/products/{product_id}", fields)

    async def stock_entries(self, product_id: int) -> list[dict[str, Any]]:
        return await self._request("GET", f"/stock/products/{product_id}/entries") or []

    async def update_stock_entry(self, entry_id: int, fields: dict[str, Any]) -> None:
        await self._request("PUT", f"/stock/entry/{entry_id}", fields)

    async def stock_log(self) -> list[dict[str, Any]]:
        """Stock journal (consume, purchase, …), oldest first."""
        return await self._request("GET", "/objects/stock_log") or []

    async def consume(
        self,
        product_id: int,
        amount: float,
        spoiled: bool = False,
        location_id: int | None = None,
        transaction_type: str = "consume",
    ) -> str | None:
        fields: dict[str, Any] = {
            "amount": amount, "spoiled": spoiled, "transaction_type": transaction_type,
        }
        if location_id:
            fields["location_id"] = location_id
        return _transaction_id(
            await self._request("POST", f"/stock/products/{product_id}/consume", fields)
        )

    async def transfer(
        self, product_id: int, amount: float, location_from: int, location_to: int
    ) -> None:
        """Move an amount of a product from one location to another (Grocy "Umlagern")."""
        await self._request(
            "POST",
            f"/stock/products/{product_id}/transfer",
            {"amount": amount, "location_id_from": location_from, "location_id_to": location_to},
        )

    async def open_product(self, product_id: int, amount: float = 1) -> None:
        await self._request("POST", f"/stock/products/{product_id}/open", {"amount": amount})

    async def upload_picture(self, file_name: str, data: bytes) -> None:
        """Store a product picture in Grocy's file storage (group productpictures)."""
        encoded = base64.b64encode(file_name.encode()).decode()
        try:
            async with self._session.put(
                f"{self._base}/api/files/productpictures/{encoded}",
                data=data,
                headers={**self._headers, "Content-Type": "application/octet-stream"},
                timeout=_TIMEOUT,
            ) as resp:
                if resp.status >= 400:
                    raise GrocyError(f"HTTP {resp.status}: {await resp.text()}")
        except aiohttp.ClientError as err:
            raise GrocyError(f"Connection error: {err}") from err

    async def picture(self, file_name: str, width: int = 300) -> tuple[bytes, str] | None:
        """A product picture, scaled by Grocy; None if missing."""
        encoded = base64.b64encode(file_name.encode()).decode()
        try:
            async with self._session.get(
                f"{self._base}/api/files/productpictures/{encoded}",
                params={"force_serve_as": "picture", "best_fit_width": str(width)},
                headers={k: v for k, v in self._headers.items() if k != "Content-Type"},
                timeout=_TIMEOUT,
            ) as resp:
                if resp.status != 200:
                    return None
                return await resp.read(), resp.headers.get("Content-Type", "image/jpeg")
        except aiohttp.ClientError as err:
            raise GrocyError(f"Connection error: {err}") from err

    async def inventory(self, product_id: int, fields: dict[str, Any]) -> None:
        """Set the stock of a product to new_amount (Grocy books the difference)."""
        await self._request("POST", f"/stock/products/{product_id}/inventory", fields)

    async def merge_products(self, keep_id: int, remove_id: int) -> None:
        """Move stock, journal and barcodes of remove_id to keep_id and delete remove_id."""
        await self._request("POST", f"/stock/products/{keep_id}/merge/{remove_id}")

    async def undo_transaction(self, transaction_id: str) -> None:
        """Take back one booking (Grocy "Rückgängig")."""
        await self._request(
            "POST", f"/stock/transactions/{quote(transaction_id, safe='')}/undo"
        )

    async def delete_product(self, product_id: int) -> None:
        """Delete a product; Grocy removes its barcodes and journal with it."""
        await self._request("DELETE", f"/objects/products/{product_id}")

    async def add_stock(self, product_id: int, fields: dict[str, Any]) -> str | None:
        return _transaction_id(
            await self._request("POST", f"/stock/products/{product_id}/add", fields)
        )
