"""In-memory fakes for Picnic and Grocy."""

from __future__ import annotations

from typing import Any

from custom_components.picnic_grocy.grocy_api import GrocyError

DELIVERY = {
    "delivery_id": "D1",
    "status": "COMPLETED",
    "orders": [
        {
            "items": [
                {
                    "price": 358,
                    "items": [
                        {
                            "id": "s100",
                            "name": "Milch 3,5%",
                            "image_ids": ["img100"],
                            "unit_quantity": "1 Liter",
                            "perishable": True,
                            "decorators": [{"type": "QUANTITY", "quantity": 2}],
                        }
                    ],
                },
                {
                    "price": 129,
                    "items": [
                        {
                            "id": "s200",
                            "name": "Spaghetti",
                            "unit_quantity": "500 g",
                            "perishable": False,
                            "decorators": [],
                        }
                    ],
                },
                {
                    "price": 25,
                    "items": [{"id": "s300", "name": "Pfand Flasche", "decorators": []}],
                },
            ]
        },
        {
            "items": [
                {
                    "price": 179,
                    "items": [
                        {"id": "s100", "name": "Milch 3,5%", "perishable": True, "decorators": []}
                    ],
                }
            ]
        },
    ],
}


class FakeGrocy:
    """Grocy with products, barcodes and stock in memory."""

    def __init__(self) -> None:
        self.prods: dict[int, dict[str, Any]] = {
            1: {"id": 1, "name": "Spaghetti", "default_best_before_days": 365},
        }
        self.barcodes: dict[str, int] = {}
        self.stock: list[tuple[int, dict[str, Any]]] = []
        self.fail_add_for: set[int] = set()
        self.shops: dict[int, str] = {}
        self.log: list[dict[str, Any]] = []
        self.entries: dict[int, list[dict[str, Any]]] = {}
        self.updated_entries: dict[int, dict[str, Any]] = {}
        self.inventoried: dict[int, dict[str, Any]] = {}
        self.consumed: list[tuple[int, float, bool]] = []
        self.consumed_at: list[tuple[int, float, Any, str]] = []
        self.opened: list[int] = []
        self.pictures: dict[str, bytes] = {}
        self.bookings: dict[str, tuple[int, dict[str, Any]]] = {}
        self.undone: list[str] = []

    async def system_info(self):
        return {"grocy_version": {"Version": "4.7.1"}}

    async def locations(self):
        return [{"id": 2, "name": "Kühlschrank"}, {"id": 3, "name": "Vorrat"}]

    async def quantity_units(self):
        return [{"id": 3, "name": "Pack"}, {"id": 2, "name": "Stück"}]

    async def product_groups(self):
        return [{"id": 1, "name": "Frischware"}]

    async def products(self):
        return list(self.prods.values())

    async def consume(self, product_id, amount, spoiled=False, location_id=None,
                      transaction_type="consume"):
        self.consumed.append((product_id, amount, spoiled))
        self.consumed_at.append((product_id, amount, location_id, transaction_type))
        return f"c{len(self.consumed)}"

    async def open_product(self, product_id, amount=1):
        self.opened.append(product_id)

    async def upload_picture(self, file_name, data):
        self.pictures[file_name] = data

    async def picture(self, file_name, width=300):
        return (self.pictures[file_name], "image/jpeg") if file_name in self.pictures else None

    async def inventory(self, product_id, fields):
        self.inventoried[product_id] = fields

    async def stock_log(self):
        return list(self.log)

    async def update_product(self, product_id, fields):
        self.prods[product_id].update(fields)

    async def stock_entries(self, product_id):
        return list(self.entries.get(product_id, []))

    async def update_stock_entry(self, entry_id, fields):
        self.updated_entries[entry_id] = fields

    async def shopping_locations(self):
        return [{"id": i, "name": n} for i, n in self.shops.items()]

    async def create_shopping_location(self, name):
        sid = len(self.shops) + 1
        self.shops[sid] = name
        return sid

    async def product_barcodes(self):
        return [
            {"product_id": pid, "barcode": code} for code, pid in self.barcodes.items()
        ]

    async def stock_overview(self):
        totals: dict[int, float] = {}
        for pid, fields in self.stock:
            totals[pid] = totals.get(pid, 0) + float(fields.get("amount", 0))
        return [{"product_id": pid, "amount": amt} for pid, amt in totals.items()]

    async def stock_all(self):
        return [
            {"product_id": pid, "amount": fields.get("amount", 0),
             "location_id": fields.get("location_id"),
             "best_before_date": fields.get("best_before_date")}
            for pid, fields in self.stock
        ]

    async def product_by_barcode(self, barcode):
        pid = self.barcodes.get(barcode)
        return dict(self.prods[pid]) if pid else None

    async def create_product(self, fields):
        pid = max(self.prods) + 1
        self.prods[pid] = {"id": pid, **fields}
        return pid

    async def merge_products(self, keep_id, remove_id):
        del self.prods[remove_id]
        self.barcodes = {c: keep_id if p == remove_id else p for c, p in self.barcodes.items()}

    async def add_barcode(self, product_id, barcode, note):
        self.barcodes[barcode] = product_id

    async def add_stock(self, product_id, fields):
        if product_id in self.fail_add_for:
            raise GrocyError("boom")
        self.stock.append((product_id, fields))
        self.bookings[f"a{len(self.stock)}"] = self.stock[-1]
        return f"a{len(self.stock)}"

    async def undo_transaction(self, transaction_id):
        self.undone.append(transaction_id)
        if transaction_id in self.bookings:
            self.stock.remove(self.bookings.pop(transaction_id))

    async def delete_product(self, product_id):
        del self.prods[product_id]
        self.barcodes = {c: p for c, p in self.barcodes.items() if p != product_id}


class FakePicnic:
    """Picnic account with one completed delivery."""

    def __init__(self, *args, **kwargs) -> None:
        self.auth_token = "token-1"
        self.deliveries = [{"delivery_id": "D1", "status": "COMPLETED"}]
        self.cart: dict[str, tuple[str, int]] = {}  # id -> (name, count)
        self.names = {"s100": "Milch 3,5%", "s200": "Spaghetti", "s400": "Kondensmilch"}
        self.gtins = {"4000000000100": "s100", "4000000000999": "s999"}

    async def get_deliveries(self, statuses=None):
        return list(self.deliveries)

    async def get_delivery(self, delivery_id):
        return {**DELIVERY, "delivery_id": delivery_id}

    async def get_user(self):
        return {"user_id": "u"}

    def _cart(self):
        return {
            "type": "ORDER",
            "total_price": 129 * sum(c for _, c in self.cart.values()),
            "items": [
                {
                    "price": 129 * count,
                    "items": [
                        {
                            "id": pid,
                            "name": name,
                            "decorators": [{"type": "QUANTITY", "quantity": count}],
                        }
                    ],
                }
                for pid, (name, count) in self.cart.items()
            ],
        }

    async def get_cart(self):
        return self._cart()

    async def add_to_cart(self, product_id, count=1):
        name, have = self.cart.get(product_id, (self.names.get(product_id, product_id), 0))
        self.cart[product_id] = (name, have + count)
        return self._cart()

    async def remove_from_cart(self, product_id, count=1):
        name, have = self.cart[product_id]
        if have - count > 0:
            self.cart[product_id] = (name, have - count)
        else:
            del self.cart[product_id]
        return self._cart()

    async def image(self, image_id):
        return b"png-" + image_id.encode()

    async def article_id_by_gtin(self, gtin, trace=None):
        if trace is not None:
            trace.append(f"302 {self.gtins.get(gtin)}")
        return self.gtins.get(gtin)
