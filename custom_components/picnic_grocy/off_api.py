"""Open Food Facts: product name for a barcode (free, no account needed)."""

from __future__ import annotations

import aiohttp

URL = "https://world.openfoodfacts.org/api/v2/product/{code}.json"
_TIMEOUT = aiohttp.ClientTimeout(total=10)
_HEADERS = {"User-Agent": "picnic-grocy/0.4 (Home Assistant integration)"}


async def product_name(session: aiohttp.ClientSession, barcode: str) -> str | None:
    """'Brand Product name' for a barcode, or None (unknown or unreachable)."""
    try:
        async with session.get(
            URL.format(code=barcode.strip()),
            params={"fields": "product_name,product_name_de,brands"},
            headers=_HEADERS,
            timeout=_TIMEOUT,
        ) as resp:
            if resp.status != 200:
                return None
            data = await resp.json(content_type=None)
    except (aiohttp.ClientError, TimeoutError, ValueError):
        return None
    product = (data or {}).get("product") or {}
    name = (product.get("product_name_de") or product.get("product_name") or "").strip()
    brand = (product.get("brands") or "").split(",")[0].strip()
    if not name:
        return None
    return f"{brand} {name}" if brand and brand.lower() not in name.lower() else name


async def product_image(session: aiohttp.ClientSession, barcode: str) -> bytes | None:
    """Front picture of a product from Open Food Facts, or None."""
    try:
        async with session.get(
            URL.format(code=barcode.strip()),
            params={"fields": "image_front_small_url,image_front_url"},
            headers=_HEADERS,
            timeout=_TIMEOUT,
        ) as resp:
            if resp.status != 200:
                return None
            data = await resp.json(content_type=None)
        product = (data or {}).get("product") or {}
        url = product.get("image_front_small_url") or product.get("image_front_url")
        if not url:
            return None
        async with session.get(url, headers=_HEADERS, timeout=_TIMEOUT) as resp:
            return await resp.read() if resp.status == 200 else None
    except (aiohttp.ClientError, TimeoutError, ValueError):
        return None
