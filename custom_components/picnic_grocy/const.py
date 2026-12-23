"""Constants for the Speisekammer integration."""

from __future__ import annotations

from datetime import timedelta
from typing import Final

DOMAIN: Final = "picnic_grocy"

# Config entry data
CONF_COUNTRY: Final = "country"
CONF_AUTH_TOKEN: Final = "auth_token"
CONF_GROCY_URL: Final = "grocy_url"
CONF_GROCY_API_KEY: Final = "grocy_api_key"
CONF_2FA_CHANNEL: Final = "channel"
CONF_2FA_CODE: Final = "code"

COUNTRIES: Final = ["DE", "NL", "FR"]
DEFAULT_GROCY_URL: Final = "http://a0d7b954-grocy"

# Options
OPT_AUTO_IMPORT: Final = "auto_import"
OPT_DRY_RUN: Final = "dry_run"
OPT_CREATE_PRODUCTS: Final = "create_missing_products"
OPT_MATCH_BY_NAME: Final = "match_by_name"
OPT_LOCATION_ID: Final = "location_id"
OPT_LOCATION_CHILLED_ID: Final = "location_chilled_id"
OPT_FRESH_GROUP_ID: Final = "fresh_product_group_id"
OPT_QU_ID: Final = "quantity_unit_id"
OPT_BBD_PERISHABLE: Final = "best_before_days_perishable"
OPT_BBD_DURABLE: Final = "best_before_days_durable"
OPT_SKIP_KEYWORDS: Final = "skip_keywords"
OPT_DAILY_TIME: Final = "daily_time"
OPT_DELIVERY_SENSOR: Final = "delivery_sensor"
DEFAULT_DAILY_TIME: Final = "20:00:00"
OPT_FRESH_KEYWORDS: Final = "fresh_keywords"
OPT_AI_ENTITY: Final = "ai_task_entity"
OPT_AI_BEST_BEFORE: Final = "ai_best_before"
OPT_FORECAST_DAYS: Final = "forecast_days"
OPT_FORECAST_TODO: Final = "forecast_todo"
OPT_PERSONS: Final = "persons"
OPT_FOOD_PREFS: Final = "food_preferences"
OPT_WEEKDAY_MINUTES: Final = "weekday_minutes"
OPT_VEGETARIANS: Final = "vegetarians"  # until 0.15.0: names; non-empty = on
OPT_VEGGIE_VARIANT: Final = "veggie_variant"
OPT_OPENGTINDB: Final = "opengtindb_query_id"
OPT_SIDEBAR: Final = "sidebar_panel"

DEFAULT_OPTIONS: Final = {
    OPT_AUTO_IMPORT: True,
    OPT_DRY_RUN: True,
    OPT_CREATE_PRODUCTS: True,
    OPT_MATCH_BY_NAME: True,
    OPT_BBD_PERISHABLE: 7,
    OPT_BBD_DURABLE: 180,
    OPT_SKIP_KEYWORDS: "Pfand, Tüte, Tasche",
    OPT_DAILY_TIME: DEFAULT_DAILY_TIME,
    OPT_AI_BEST_BEFORE: True,
    OPT_FORECAST_DAYS: 4,
    OPT_PERSONS: 4,
    OPT_FOOD_PREFS: "gemischte Küche, gern auch vegetarisch",
    OPT_WEEKDAY_MINUTES: 30,
    OPT_VEGGIE_VARIANT: False,
    OPT_SIDEBAR: True,
    OPT_FRESH_KEYWORDS: (
        "Tomate, Gurke, Paprika, Champignon, Pilz, Rucola, Salat, Spinat, "
        "Zucchini, Aubergine, Brokkoli, Blumenkohl, Möhre, Karotte, Lauch, "
        "Zwiebel, Kräuter, Banane, Apfel, Äpfel, Birne, Traube, Beere, Physalis, "
        "Zitrone, Limette, Orange, Mandarine, Clementine, Kiwi, Mango, Avocado, "
        "Ananas, Melone, Brot, Brötchen, "
        "-passiert, -getrocknet, -Saft, -Chips, -Dose, -in Öl, -Mark"
    ),
}

# After Picnic reports a delivery, the invoice e-mail (and with it the
# COMPLETED status) can take a while: check again after these delays.
FOLLOW_UP_DELAYS: Final = (
    timedelta(minutes=15),
    timedelta(hours=1),
    timedelta(hours=3),
    timedelta(hours=6),
)
PICNIC_DELIVERY_UNIQUE_SUFFIX: Final = ".last_order_delivery_time"

BARCODE_PREFIX: Final = "picnic:"

EVENT_IMPORTED: Final = f"{DOMAIN}_imported"

SERVICE_IMPORT_DELIVERY: Final = "import_delivery"
ATTR_DELIVERY_ID: Final = "delivery_id"
ATTR_DRY_RUN: Final = "dry_run"
ATTR_DEBUG: Final = "debug"
ATTR_CONFIG_ENTRY_ID: Final = "config_entry_id"

SERVICE_ADD_TO_CART: Final = "add_to_cart"
SERVICE_REMOVE_FROM_CART: Final = "remove_from_cart"
SERVICE_GET_CART: Final = "get_cart"
ATTR_PRODUCT: Final = "product"
ATTR_PICNIC_ID: Final = "picnic_id"
ATTR_AMOUNT: Final = "amount"
SERVICE_LOOKUP_BARCODE: Final = "lookup_barcode"
SERVICE_CREATE_FROM_BARCODE: Final = "create_from_barcode"
SERVICE_ESTIMATE_BEST_BEFORE: Final = "estimate_best_before"
SERVICE_GET_FORECAST: Final = "get_forecast"
ATTR_PRODUCT_IDS: Final = "product_ids"
ATTR_ONLY_DEFAULTS: Final = "only_defaults"
ATTR_UPDATE_STOCK: Final = "update_stock"
ATTR_FIX_LOCATION: Final = "fix_location"
SERVICE_FETCH_PICTURES: Final = "fetch_pictures"
SERVICE_SUGGEST_RECIPE: Final = "suggest_recipe"
SERVICE_RECIPE_ANSWER: Final = "recipe_answer"
SERVICE_RECIPE_COOKED: Final = "recipe_cooked"
ATTR_WISH: Final = "wish"
ATTR_VEGETARIAN: Final = "vegetarian"
ATTR_ANOTHER: Final = "another"
ATTR_ANSWER: Final = "answer"
ATTR_FORCE: Final = "force"
ATTR_NAME: Final = "name"
ATTR_BARCODE: Final = "barcode"
ATTR_LOCATION: Final = "location"
SCANNER_NOTE: Final = "Am Scanner angelegt"  # description of products created by a scan
ESTIMATE_COLLECT_SECONDS: Final = 60
ATTR_ASSIGN: Final = "assign"
SERVICE_FIND_EANS: Final = "find_eans"
ATTR_RETRY: Final = "retry"
ATTR_WAIT: Final = "wait"
ATTR_TRACE: Final = "trace"

STORAGE_VERSION: Final = 1
