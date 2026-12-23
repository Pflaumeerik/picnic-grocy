<img src="docs/icon.png" alt="" width="96" align="right">

# Speisekammer

*Formerly "Picnic → Grocy". The internal domain is still `picnic_grocy`, so existing services and entities keep working.*

Home Assistant integration that books your delivered [Picnic](https://picnic.app) groceries into [Grocy](https://grocy.info) – automatically, after every delivery.

> **Unofficial.** This project is not affiliated with Picnic. It uses Picnic's undocumented app API; if Picnic changes it, the import can stop working until the integration is updated.

🇩🇪 [Deutsche Anleitung weiter unten](#deutsch)

## How it works

1. The integration asks Picnic for **completed** deliveries once a day (default 20:00), when you press the button *Check deliveries now*, and a few times in the hours after Home Assistant's own Picnic integration reports a delivery. Picnic marks a delivery completed once the invoice e-mail is sent, so missing or substituted articles are already settled.
2. For each new delivery it reads the delivered articles and their quantities.
3. Each Picnic article is matched to a Grocy product via the barcode `picnic:<article id>`. If there is none yet, it optionally matches an existing product with exactly the same name, or creates a new product (storage location, quantity unit and default due days from the options).
4. The articles are added to stock as a purchase, with price and due date (today + the product's default due days).
5. A notification and the event `picnic_grocy_imported` report the result; the sensor *Last import* shows details.

Deliveries that already existed when you set up the integration are **not** imported automatically. Use the action below to import one manually.

**Dry run is on by default:** imports only report what would happen. Switch it off in the options once a test looks right.

## Installation

1. HACS / Marketplace → ⋮ → *Custom repositories* → `https://github.com/Pflaumeerik/picnic-grocy`, type *Integration* → download → restart Home Assistant.
2. *Settings → Devices & services → Add integration → Speisekammer*.
3. Enter Picnic country, e-mail, password, the Grocy URL and a Grocy API key. Picnic usually asks for a second factor – choose SMS or e-mail and enter the code.

**Grocy add-on:** use `http://a0d7b954-grocy`. The add-on only serves its API when a host port is set in its network settings (e.g. `9192`).

## Action `picnic_grocy.import_delivery`

| Field | Meaning |
|---|---|
| `delivery_id` | Optional, default: latest completed delivery |
| `dry_run` | Default `true` – only report |

Returns the full result (all articles with status) as response data.

## Picnic cart (since 0.3.0)

Picnic's cart is available in Home Assistant:

- **Sensor "Cart"**: number of articles; the articles (name, amount, price) and the total price as attributes. Refreshed at start-up, after every change made through this integration, with the daily check and with the button **"Refresh cart"** (changes made in the Picnic app show up after the next refresh).
- **`picnic_grocy.add_to_cart`** (`product`, `amount`): finds the article in Grocy among products bought at Picnic before (barcode `picnic:<id>`) and adds exactly that article. Whole-word matches win over partial ones, then the product with the most stock. Returns the chosen product and alternatives. Unknown products raise an error. For those, use the Picnic integration's name search (`picnic.add_product`).
- **`picnic_grocy.remove_from_cart`** (`product`, optional `amount`, default all pieces): matches Picnic's names in the cart, or the Grocy name.
- **`picnic_grocy.get_cart`**: fetches the cart and returns it as response data.

## Barcodes and "already at home" (since 0.4.0)

- **`picnic_grocy.lookup_barcode`** (`barcode`, `assign`): finds the Grocy product for a shop barcode (EAN). First Grocy itself, then Picnic: Picnic resolves the EAN to its article ID, which maps exactly to the Grocy product with barcode `picnic:<id>`. With `assign: true` the EAN is then saved in Grocy. If that fails, the product name from [Open Food Facts](https://world.openfoodfacts.org) is used to suggest similar Grocy products.
- The cart sensor and `get_cart` show for every article how much is still in stock (`in_stock`, `best_before_date`) and list them under `already_at_home`. `add_to_cart` returns `in_stock` too.

## Barcodes of Picnic products ahead of scanning (since 0.14.0)

- **`picnic_grocy.find_eans`** (button "Find barcodes of Picnic products"): Picnic never says which EAN an article has, but it maps an EAN to its article. So for every Grocy product with a `picnic:<id>` barcode and no EAN, Open Food Facts is searched by name, and each plausible EAN is checked with Picnic. Only an EAN that Picnic maps to exactly this article is saved (note "EAN über Picnic bestätigt"). Runs in the background and reports with a notification; products without a result are retried after 30 days (`retry: true` forces it). New products from a Picnic delivery are searched automatically. `trace: true` returns Picnic's answers for diagnosis.
- Fix: Picnic article links that contain "storefront" are no longer mistaken for "unknown barcode".

## Shop receipts (since 0.5.0)

A sidebar panel **"Kassenbon"** (for all users, also non-admins): take a photo of a receipt from any shop, an AI Task entity (e.g. Google Gemini) reads it, you check and correct the lines (product, amount, price) and book them into Grocy – with price, purchase date and the shop as shopping location. Unknown lines can be created as new products. The AI gets your Grocy product list, so abbreviations like "BIO VOLLM 3,8%" map to your products.

**Shelf photos (0.8.0):** the panel (now "Speisekammer") also takes a photo of a fridge compartment, freezer drawer or shelf. The AI counts the products, you check them, pick the location, and the counted amounts are set via Grocy's inventory booking – ideal for the first inventory.

Needs an `ai_task` entity that supports attachments. The photo is stored in `/media/kassenbons` only until it is booked or discarded (unconfirmed photos are deleted after two days) and is sent to the AI provider for reading.

Tip (Android/iOS companion app): open the panel and add it to the home screen for one-tap access.

## AI best-before days and "running low" (since 0.6.0)

- **Best-before by AI:** new products (from Picnic or a receipt) get a shelf life estimated by your AI Task entity instead of the flat 7/180 days, plus days after opening. `picnic_grocy.estimate_best_before` does the same for existing products (default: those still on the flat value) and re-dates stock entries whose date was only that guess; dates set by hand are kept.
- **Running low:** learns from Grocy's stock journal how fast each product is used (at least 3 "consume" bookings in 60 days, thrown-away food excluded) and lists products that run out within N days in the sensor **"Running low"**. Optionally they are put on a to-do list of your choice (no duplicates). `picnic_grocy.get_forecast` returns the list.
- **Freezer goods (0.7.0):** the same AI call also says where a product belongs. New products that are frozen goods move to the freezer location (Grocy location with "is freezer" or named Tiefkühler/Gefrier…), stock included; chilled goods move from the general location to the fridge. Existing products: `estimate_best_before` with `fix_location: true`.
- Option **"AI for receipts and best-before dates"** picks the AI Task entity (e.g. Gemini or Anthropic Claude); empty = HA's default.

## Pantry, recipes and recipe check (since 0.9.0)

The panel **"Speisekammer"** has three tabs:

- **🧺 Vorrat** – everything in stock as tiles with picture, by location, "expiring soon" first, with search. Tap a product: −1 used, thrown away (booked as spoiled), add to Picnic cart, take a photo, change location, +1. Pictures come from Picnic and Open Food Facts and are stored in Grocy (`picnic_grocy.fetch_pictures`); without a picture a fitting emoji is shown. Deep link: `/kassenbon#vorrat`.
- **🍳 Kochen** – the AI suggests one dish from what is at home (expiring first; household size, preferences and weekday time from the options), "something else", ⭐ save as favourite, missing items into the Picnic cart, **✅ Gekocht** with a list to confirm what was used up or opened.
- **📷 Erfassen** – receipt, shelf photo and **📖 recipe check**: a screenshot or photo of an ingredient list (e.g. Thermomix/Cookidoo) is compared with the stock; missing items get substitutes from the pantry.

Voice (sentence triggers in an automation): `picnic_grocy.suggest_recipe` returns `speech` for the satellite; `recipe_answer` handles the follow-up "ja"/"nein" (missing items into the cart, or book after cooking), `recipe_cooked` prepares the booking.

## Full inventory by location (since 0.16.0)

In the Erfassen tab, **📋 Inventur je Lagerort** goes through one location after the other. Everything Grocy expects there is listed with its old amount: count with − / +, type the amount or tap ✓ when it is right. Scan with the phone (each pack counts 1) or take a shelf photo to count faster; "➕ Produkt" adds something that belongs elsewhere. **Lagerort fertig** sets the counted amounts via Grocy's inventory API; products nobody counted are set to 0 only after confirming.

## Options

Auto import · dry run · create unknown products · match by exact name · storage location and quantity unit for new products · default due days for fresh and long-life products · keywords to skip (default: `Pfand, Tüte, Tasche`).

## Example automation: push message

```yaml
triggers:
  - trigger: event
    event_type: picnic_grocy_imported
actions:
  - action: notify.mobile_app_your_phone
    data:
      title: "Speisekammer"
      message: >
        {{ trigger.event.data.booked }} articles booked,
        {{ trigger.event.data.new_products }} new products.
```

---

## Deutsch

Bucht gelieferte Picnic-Einkäufe nach jeder Lieferung automatisch in Grocy ein.

> **Inoffiziell.** Kein Projekt von Picnic. Es nutzt die nicht dokumentierte App-Schnittstelle von Picnic. Ändert Picnic sie, funktioniert der Import erst nach einem Update wieder.

**Ablauf:** Die Integration fragt bei Picnic nach **abgeschlossenen** Lieferungen: einmal täglich (Standard 20:00), auf Knopfdruck („Lieferungen jetzt prüfen“) und mehrmals in den Stunden nach einer Lieferung, die die Picnic-Integration von Home Assistant meldet. Abgeschlossen ist eine Lieferung erst, wenn die Rechnungsmail verschickt wurde, fehlende oder ersetzte Artikel sind dann also schon berücksichtigt. Jeder Picnic-Artikel wird über den Barcode `picnic:<Artikelnummer>` einem Grocy-Produkt zugeordnet. Gibt es keins, ordnet die Integration ein Produkt mit exakt gleichem Namen zu oder legt ein neues an. Danach bucht sie den Artikel als Einkauf ein, mit Preis und MHD (heute + Standard-MHD des Produkts).

Lieferungen, die es beim Einrichten schon gab, werden nicht automatisch importiert. Dafür gibt es die Aktion `picnic_grocy.import_delivery`.

**Der Probelauf ist anfangs eingeschaltet:** Die Integration zeigt nur an, was sie einbuchen würde. Schalte ihn in den Optionen aus, wenn ein Test passt.

**Installation:** HACS bzw. Marketplace → ⋮ → *Benutzerdefinierte Repositories* → `https://github.com/Pflaumeerik/picnic-grocy`, Typ *Integration* → herunterladen → HA neu starten → Integration „Speisekammer“ hinzufügen. Gib Land, Picnic-Zugangsdaten, die Grocy-Adresse und einen Grocy-API-Schlüssel ein und bestätige dann den 2FA-Code.

**Picnic-Warenkorb (ab 0.3.0):** Sensor „Warenkorb“ mit allen Artikeln, Knopf „Warenkorb aktualisieren“ und die Aktionen `picnic_grocy.add_to_cart`, `remove_from_cart` und `get_cart`. Beim Hinzufügen sucht die Integration das Produkt in Grocy unter den schon bei Picnic gekauften Produkten und legt genau diesen Artikel in den Warenkorb. Änderungen in der Picnic-App sieht der Sensor erst nach der nächsten Aktualisierung.

**Barcodes und „schon im Haus“ (ab 0.4.0):** `picnic_grocy.lookup_barcode` ordnet einen Verpackungs-Barcode (EAN) über Picnic exakt dem Grocy-Produkt zu und speichert ihn auf Wunsch. Kennt Picnic ihn nicht, gibt es Vorschläge über Open Food Facts. Der Warenkorb zeigt bei jedem Artikel, wie viel davon noch im Haus ist.

**Kassenbons (ab 0.5.0):** Seite „Kassenbon“ in der Seitenleiste, für alle Benutzer. Bon fotografieren, die KI (z. B. Gemini über AI Task) liest ihn, ihr prüft und korrigiert die Zeilen und bucht sie in Grocy ein – mit Preis, Kaufdatum und Geschäft. Das Foto liegt nur bis zum Einbuchen in `/media/kassenbons` und geht zum Auslesen an den KI-Anbieter. Ab 0.16.4 geht statt eines Fotos auch ein PDF-Bon (z. B. von Kaufland), über „oder Kassenbon aus der Galerie bzw. als PDF“; der KI-Dienst muss PDFs lesen können (Gemini und Claude können das).

**KI-Haltbarkeit und „Geht bald aus“ (ab 0.6.0):** Neue Produkte bekommen eine von der KI geschätzte Haltbarkeit statt pauschal 7/180 Tage; `picnic_grocy.estimate_best_before` korrigiert vorhandene Produkte und deren geschätzte Bestandsdaten. Der Sensor „Geht bald aus“ lernt aus dem Grocy-Journal, wie schnell ihr etwas verbraucht, und kann knappe Produkte auf eine To-do-Liste setzen. In den Optionen lässt sich die KI wählen (z. B. Gemini oder Claude). Ab 0.7.0 erkennt die KI auch Tiefkühlware und verschiebt sie samt Bestand in den Tiefkühler.

**Inventur per Foto (ab 0.8.0):** Auf der Seite „Speisekammer“ ein Kühlschrankfach oder Regal fotografieren; die KI zählt die Produkte, ihr prüft, wählt den Lagerort und übernehmt die Anzahl als Bestand.

**Komplette Inventur je Lagerort (ab 0.16.0):** Im Reiter Erfassen auf „📋 Inventur je Lagerort“ tippen, Lagerort wählen und zählen (− / +, Zahl eintippen oder ✓ = stimmt). Handy-Scan zählt jede Packung 1, ein Regal-Foto zählt mehrere auf einmal. „Lagerort fertig“ übernimmt die Mengen; nicht Gezähltes wird nur nach Rückfrage auf 0 gesetzt.

**Vorrat, Kochen, Rezept prüfen (ab 0.9.0):** Die Seite „Speisekammer“ hat drei Reiter: Vorrat mit Bildern (nach Lagerort, bald Ablaufendes zuerst, Suche, Aktionen je Produkt), Kochen (KI-Vorschlag aus dem Vorrat, gemerkte Rezepte, Fehlendes in den Picnic-Warenkorb, „Gekocht“ zum Ausbuchen) und Erfassen (Kassenbon, Regal); „Rezept prüfen“ steht ab 0.16.5 im Reiter Kochen. Für den Satelliten gibt es `suggest_recipe`, `recipe_answer` und `recipe_cooked`.

**Grocy-App in HA:** Adresse `http://a0d7b954-grocy`. Die App liefert ihre API nur aus, wenn in ihren Netzwerk-Einstellungen ein Port eingetragen ist (z. B. `9192`).

## License

MIT

**Unbekannte Barcodes (ab 0.11.0):** Gesucht wird nacheinander in Open Food Facts, Open Beauty Facts (Shampoo, Kosmetik) und Open Products Facts (Haushalt), optional zusätzlich in opengtindb.org (kostenlose Zugangs-ID in den Optionen). Ohne Treffer schlägt `lookup_barcode` die zuletzt gekauften Produkte vor (`suggestions_recent`). Mit `create_from_barcode` (barcode, name) wird ein neues Produkt samt Barcode angelegt; Bild und Haltbarkeit holt die Integration im Hintergrund.

**Lagerort bei neuen Produkten (ab 0.17.0):** Wer am Handy-Scanner ein neues Produkt anlegt, wählt dazu den Lagerort; der zuletzt gewählte ist vorausgewählt (je Gerät). In der Inventur gilt der gerade offene Lagerort. `create_from_barcode` nimmt dafür `location` (Name oder ID). Einen so gewählten Lagerort ändert die KI-Schätzung nicht mehr.

**Erstaufnahme (ab 0.17.0):** In der Inventur eines Lagerorts den Schalter „⚡ Erstaufnahme“ einschalten und scannen. Unbekannte Barcodes, deren Namen die Datenbanken kennen, werden sofort dort angelegt und gezählt, die Kamera bleibt offen. Ohne Namen hält der Scanner an: Vorderseite fotografieren (die KI liest den Namen, das Foto wird Produktbild) oder tippen, danach geht die Kamera wieder auf. „🆕 Neu angelegt prüfen“ zeigt alle neuen Produkte zum Umbenennen oder Zusammenführen mit vorhandenen. Der Zählstand bleibt je Lagerort auf dem Gerät gespeichert, bis er übernommen oder verworfen wird.

**Schneller scannen und korrigieren (ab 0.18.0):** Das Ergebnis jedes Scans steht knapp 2 Sekunden über dem Kamerabild und muss nicht mehr bestätigt werden (Android-App ab 2026.11, sonst nur Vibration). Solange eine Packung im Bild bleibt, zählt sie nur einmal. „Fertig“ zeigt die Liste der Scans; „Entfernen“ macht einen einzelnen Scan rückgängig und löscht ein dabei neu angelegtes Produkt wieder. In der Inventur entfernt 🗑 ein versehentlich gezähltes Produkt.

**Als Dashboard-Karte (ab 0.12.0):** Dieselbe Oberfläche gibt es als Karte `type: custom:speisekammer-card` (optional `tab: vorrat | kochen | erfassen`), z. B. als Unterseite eines Küchen-Dashboards. Die Integration lädt die Karte selbst, eine Ressource muss nicht eingetragen werden. **Umlagern (ab 0.16.7):** Im Reiter „Erfassen“ unter „📦 Umlagern“ einen Lagerort wählen, Produkte abhaken und an einen anderen Lagerort bringen (Grocy-Umlagern). Liegt ein Produkt danach nur noch dort, wird das auch sein Standard-Lagerort. Mit `scanner_entity: input_boolean.…` zeigt der Reiter „Erfassen“ oben einen Schalter, der einen fest montierten Barcode-Scanner (z. B. am Mülleimer) zwischen Aus- und Einbuchen umschaltet (ab 0.16.2).

**Handy als Scanner (ab 0.13.0):** Im Reiter Erfassen gibt es „📷 ➖ Verbraucht“ und „📷 ➕ Eingekauft“. In der Home-Assistant-App öffnet sich deren eingebauter Barcode-Scanner (mehrere Packungen nacheinander), im Browser die Kamera (BarcodeDetector), sonst Eintippen. Bekannte Produkte werden sofort −1/+1 gebucht; unbekannte zeigen den gefundenen Namen zum Anlegen oder eine Auswahl zum Zuordnen. API: `POST /api/picnic_grocy/scan/lookup` und `/scan/assign`.

**Barcodes der Picnic-Produkte vorab (ab 0.14.0):** Knopf „Barcodes der Picnic-Produkte suchen“ bzw. `picnic_grocy.find_eans`. Für jedes Picnic-Produkt ohne EAN sucht die Integration bei Open Food Facts nach dem Namen und lässt jeden passenden Barcode von Picnic bestätigen. Gespeichert wird nur, was Picnic genau diesem Artikel zuordnet. Neue Produkte aus Picnic-Lieferungen werden automatisch gesucht.

**Vegetarier im Haushalt (ab 0.15.0):** Option „Jemand isst vegetarisch“. Schlägt die KI ein Gericht mit Fleisch oder Fisch vor, nennt sie gleich eine vegetarische Variante, die im selben Kochgang klappt (Karte, Sprachantwort), ohne Namen. Im Reiter Kochen gibt es zusätzlich den Schalter „🥦 Ganz vegetarisch“ (`suggest_recipe` mit `vegetarian: true`).
