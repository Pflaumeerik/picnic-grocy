"""Product names and pictures for a barcode from free open databases.

Open Food Facts (food), Open Beauty Facts (shampoo, cosmetics) and Open Products
Facts (household) share one API. Optionally the German opengtindb.org, which knows
many store brands; it needs a free query ID.
"""

from __future__ import annotations

import logging

import aiohttp

_LOGGER = logging.getLogger(__name__)

HOSTS = (
    "world.openfoodfacts.org",
    "world.openbeautyfacts.org",
    "world.openproductsfacts.org",
)
URL = "https://{host}/api/v2/product/{code}.json"
OPENGTINDB_URL = "http://opengtindb.org/"
_TIMEOUT = aiohttp.ClientTimeout(total=10)
_HEADERS = {"User-Agent": "speisekammer/0.14 (Home Assistant integration picnic_grocy)"}
_NAME_FIELDS = (
    "product_name_de",
    "product_name",
    "abbreviated_product_name",
    "generic_name_de",
    "generic_name",
)


async def _product(
    session: aiohttp.ClientSession, host: str, barcode: str, fields: str
) -> dict:
    try:
        async with session.get(
            URL.format(host=host, code=barcode),
            params={"fields": fields},
            headers=_HEADERS,
            timeout=_TIMEOUT,
        ) as resp:
            if resp.status != 200:
                return {}
            data = await resp.json(content_type=None)
    except (aiohttp.ClientError, TimeoutError, ValueError) as err:
        _LOGGER.debug("%s lookup of %s failed: %s", host, barcode, err)
        return {}
    return (data or {}).get("product") or {}


def _name(product: dict) -> str | None:
    name = next(
        (str(product[f]).strip() for f in _NAME_FIELDS if str(product.get(f) or "").strip()),
        "",
    )
    brand = str(product.get("brands") or "").split(",")[0].strip()
    if not name:
        return None
    return f"{brand} {name}" if brand and brand.lower() not in name.lower() else name


def parse_opengtindb(text: str) -> str | None:
    """'Vendor Name' from an opengtindb.org answer (key=value lines)."""
    values: dict[str, str] = {}
    for line in text.splitlines():
        key, sep, value = line.partition("=")
        if sep and key.strip() not in values:
            values[key.strip()] = value.strip()
    if values.get("error") != "0":
        return None
    name = values.get("name") or values.get("detailname") or ""
    vendor = values.get("vendor") or ""
    if not name:
        return None
    return f"{vendor} {name}" if vendor and vendor.lower() not in name.lower() else name


async def _opengtindb(
    session: aiohttp.ClientSession, barcode: str, query_id: str
) -> str | None:
    try:
        async with session.get(
            OPENGTINDB_URL,
            params={"ean": barcode, "cmd": "query", "queryid": query_id},
            headers=_HEADERS,
            timeout=_TIMEOUT,
        ) as resp:
            if resp.status != 200:
                return None
            text = (await resp.read()).decode("iso-8859-1", errors="replace")
    except (aiohttp.ClientError, TimeoutError) as err:
        _LOGGER.debug("opengtindb lookup of %s failed: %s", barcode, err)
        return None
    return parse_opengtindb(text)


async def product_name(
    session: aiohttp.ClientSession, barcode: str, opengtindb_id: str | None = None
) -> str | None:
    """'Brand Product name' for a barcode, or None (unknown everywhere)."""
    return (await product_lookup(session, barcode, opengtindb_id))[0]


async def product_lookup(
    session: aiohttp.ClientSession, barcode: str, opengtindb_id: str | None = None
) -> tuple[str | None, str | None]:
    """(name, source) for a barcode; (None, None) when no database knows it."""
    code = barcode.strip()
    fields = ",".join((*_NAME_FIELDS, "brands"))
    for host in HOSTS:
        if name := _name(await _product(session, host, code, fields)):
            return name, host.split(".")[1]
    if opengtindb_id and (name := await _opengtindb(session, code, opengtindb_id)):
        return name, "opengtindb"
    return None, None


async def product_image(session: aiohttp.ClientSession, barcode: str) -> bytes | None:
    """Front picture of a product from the open databases, or None."""
    code = barcode.strip()
    for host in HOSTS:
        product = await _product(session, host, code, "image_front_small_url,image_front_url")
        url = product.get("image_front_small_url") or product.get("image_front_url")
        if not url:
            continue
        try:
            async with session.get(url, headers=_HEADERS, timeout=_TIMEOUT) as resp:
                if resp.status == 200:
                    return await resp.read()
        except (aiohttp.ClientError, TimeoutError) as err:
            _LOGGER.debug("Picture download failed: %s", err)
    return None


SEARCH_URL = "https://world.openfoodfacts.org/cgi/search.pl"
SEARCH_ALICIOUS_URL = "https://search.openfoodfacts.org/search"
_SEARCH_TIMEOUT = aiohttp.ClientTimeout(total=20)
_SEARCH_FIELDS = ("code", "brands", "quantity", *_NAME_FIELDS)


async def _get_json(
    session: aiohttp.ClientSession, url: str, params: dict[str, str]
) -> dict | None:
    try:
        async with session.get(
            url, params=params, headers=_HEADERS, timeout=_SEARCH_TIMEOUT
        ) as resp:
            if resp.status != 200:
                _LOGGER.debug("Search %s: HTTP %s", url, resp.status)
                return None
            data = await resp.json(content_type=None)
    except (aiohttp.ClientError, TimeoutError, ValueError) as err:
        _LOGGER.debug("Search %s failed: %s", url, err)
        return None
    return data if isinstance(data, dict) else None


def _hits(products: list) -> list[dict[str, str]]:
    result = []
    for product in products or []:
        if not isinstance(product, dict):
            continue
        if isinstance(product.get("brands"), list):
            product = {**product, "brands": ",".join(map(str, product["brands"]))}
        code = str(product.get("code") or "").strip()
        name = _name(product)
        if code.isdigit() and len(code) >= 8 and name:
            result.append(
                {"code": code, "name": name, "quantity": str(product.get("quantity") or "")}
            )
    return result


async def search_products(
    session: aiohttp.ClientSession, terms: str, page_size: int = 15
) -> list[dict[str, str]]:
    """Products sold in Germany matching a name: [{code, name, quantity}].

    Classic Open Food Facts search first, the newer search service if that one
    fails. Open Food Facts allows about 10 searches per minute; callers pace
    themselves.
    """
    data = await _get_json(
        session,
        SEARCH_URL,
        {
            "search_terms": terms,
            "search_simple": "1",
            "action": "process",
            "json": "1",
            "page_size": str(page_size),
            "tagtype_0": "countries",
            "tag_contains_0": "contains",
            "tag_0": "germany",
            "fields": ",".join(_SEARCH_FIELDS),
        },
    )
    if data is not None and "products" in data:
        return _hits(data["products"])
    data = await _get_json(
        session,
        SEARCH_ALICIOUS_URL,
        {
            "q": f"{terms} countries_tags:en:germany",
            "page_size": str(page_size),
            "fields": ",".join(_SEARCH_FIELDS),
        },
    )
    return _hits((data or {}).get("hits") or [])
