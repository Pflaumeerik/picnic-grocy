// Speisekammer – the family's one screen for the pantry:
//   Vorrat:   what is at home (pictures, by location, expiring first) + quick actions
//   Kochen:   recipe ideas from the stock, favourites, "Gekocht" booking
//   Erfassen: receipt photo, shelf photo (inventory), recipe check
//   Inventur: count one location after the other (list, phone scan, shelf photo)
// Plain web component, no build step. Uses the logged-in HA user (hass.fetchWithAuth).

const API = "/api/picnic_grocy";
const MAX_SIDE = 2000;
const TABS = { vorrat: "pantry", kochen: "cook", erfassen: "capture" };

const esc = (s) =>
  String(s ?? "").replace(/[&<>"']/g, (c) => ({ "&": "&amp;", "<": "&lt;", ">": "&gt;", '"': "&quot;", "'": "&#39;" })[c]);
const euro = (v) => (v == null || v === "" ? "" : Number(v).toFixed(2).replace(".", ","));
const num = (v) => (Math.round(Number(v) * 10) / 10).toString().replace(".", ",");
const short = (n) =>
  String(n || "").replace(/^(edeka bio bio|edeka herzstücke|edeka genussmomente|edeka bio|edeka|gut&günstig)\s+/i, "");

function bbdText(p) {
  if (p.days_left == null) return "";
  const d = p.days_left;
  if (d < 0) return `seit ${-d} T. abgelaufen`;
  if (d === 0) return "heute fällig";
  if (d === 1) return "bis morgen";
  if (d <= 14) return `noch ${d} Tage`;
  return `bis ${p.best_before.slice(8, 10)}.${p.best_before.slice(5, 7)}.${p.best_before.slice(2, 4)}`;
}
const bbdClass = (p) => (p.days_left == null ? "" : p.days_left < 0 ? "red" : p.days_left <= 3 ? "orange" : "");

async function shrink(file, side = MAX_SIDE) {
  // Phones take 10+ MB photos; 2000 px JPEG is plenty.
  const url = URL.createObjectURL(file);
  try {
    const img = await new Promise((ok, fail) => {
      const i = new Image();
      i.onload = () => ok(i);
      i.onerror = fail;
      i.src = url;
    });
    const scale = Math.min(1, side / Math.max(img.naturalWidth, img.naturalHeight));
    const canvas = document.createElement("canvas");
    canvas.width = Math.round(img.naturalWidth * scale);
    canvas.height = Math.round(img.naturalHeight * scale);
    canvas.getContext("2d").drawImage(img, 0, 0, canvas.width, canvas.height);
    return await new Promise((ok) => canvas.toBlob(ok, "image/jpeg", 0.85));
  } catch (e) {
    return file;
  } finally {
    URL.revokeObjectURL(url);
  }
}

const LAST_LOC = "speisekammer_last_location";
const FLASH_MS = 1800; // how long a scan result is shown over the camera
const AGAIN_MS = 2500; // a package must be out of view this long to count again
const DRAFTS = "speisekammer_inventory"; // counts not booked yet, per location

class PicnicGrocyReceipt extends HTMLElement {
  constructor() {
    super();
    this.attachShadow({ mode: "open" });
    this.tab = TABS[(location.hash || "").replace("#", "")] || "pantry";
    // capture tab
    this.state = "start"; // start | reading | review | booking | done | error | check
    this.receipt = null;
    this.result = null;
    this.check = null;
    this.message = "";
    this.mode = "receipt"; // receipt | shelf | recipe
    // pantry tab
    this.stock = null;
    this.loc = "all";
    this.search = "";
    this.detail = null;
    this.pics = new Map(); // product id -> object URL | "none"
    this.inv = null; // full inventory of one location (see invHtml)
    this.mv = null; // Umlagern: move products between locations (see mvHtml)
    // cook tab
    this.recipe = null;
    this.favorites = [];
    this.cooked = null;
    this.cookBusy = "";
    this.cookError = "";
    this.toastText = "";
  }

  set hass(hass) {
    const first = !this._hass;
    this._hass = hass;
    if (first) {
      this.render();
      this.openTab(this.tab);
    }
    const ent = this.config?.scanner_entity;
    if (ent && !first) {
      const st = hass.states[ent]?.state;
      if (st !== this._scanSwitch) {
        this._scanSwitch = st;
        if (this.tab === "capture" && this.state === "start") this.render();
      }
    }
    const menu = this.shadowRoot.querySelector("ha-menu-button");
    if (menu) menu.hass = hass;
  }

  set narrow(narrow) {
    this._narrow = narrow;
    const menu = this.shadowRoot.querySelector("ha-menu-button");
    if (menu) menu.narrow = narrow;
  }

  async api(path, options = {}) {
    const opts = { ...options };
    if (opts.json !== undefined) {
      opts.method = opts.method || "POST";
      opts.headers = { "Content-Type": "application/json" };
      opts.body = JSON.stringify(opts.json);
      delete opts.json;
    }
    const resp = await this._hass.fetchWithAuth(API + path, opts);
    let data = {};
    try {
      data = await resp.json();
    } catch (e) {
      /* empty */
    }
    if (!resp.ok) throw new Error(data.message || `Fehler ${resp.status}`);
    return data;
  }

  toast(text) {
    this.toastText = text;
    this.render();
    clearTimeout(this._toastTimer);
    this._toastTimer = setTimeout(() => {
      this.toastText = "";
      this.render();
    }, 3500);
  }

  async openTab(tab) {
    this.tab = tab;
    this.render();
    if (tab === "pantry") await this.loadStock();
    if (tab === "cook") await this.loadCook();
  }

  // ---------------------------------------------------------------- pantry

  async loadStock() {
    try {
      this.stock = await this.api("/stock");
    } catch (e) {
      this.stock = { error: e.message, products: [], locations: [] };
    }
    if (this.detail) {
      const d = this.detail;
      this.detail = this.stock.products.find((p) => p.id === d.id && p.location_id === d.location_id) || null;
    }
    this.render();
  }

  filtered() {
    const q = this.search.trim().toLowerCase();
    return (this.stock?.products || []).filter(
      (p) => (this.loc === "all" || String(p.location_id) === String(this.loc)) && (!q || p.name.toLowerCase().includes(q))
    );
  }

  tile(p) {
    const pic = this.pics.get(p.id);
    const img = p.picture && pic && pic.startsWith("blob:")
      ? `<img src="${pic}" alt="">`
      : p.picture && (!pic || pic === "loading")
      ? `<img data-pid="${p.id}" alt="">`
      : `<span class="emoji">${p.emoji}</span>`;
    return `<button class="tile" data-id="${p.id}" data-l="${p.location_id}">
      <div class="pic">${img}</div>
      <div class="tname">${esc(short(p.name))}</div>
      <div class="tmeta"><b>${num(p.amount)}×</b>${p.opened ? " · offen" : ""}
        <span class="${bbdClass(p)}">${esc(bbdText(p))}</span></div>
    </button>`;
  }

  pantryHtml() {
    if (!this.stock) return `<div class="center"><div class="spinner"></div></div>`;
    if (this.stock.error) return `<p class="err">⚠️ ${esc(this.stock.error)}</p>`;
    const locs = this.stock.locations;
    const all = this.stock.products;
    const chips = [{ id: "all", name: "Alle" }, ...locs]
      .map((l) => {
        const n = l.id === "all" ? all.length : all.filter((p) => p.location_id === l.id).length;
        if (l.id !== "all" && !n) return "";
        return `<button class="chip ${String(this.loc) === String(l.id) ? "on" : ""}" data-loc="${l.id}">${esc(l.name)} ${n}</button>`;
      })
      .join("");
    return `
      <input id="search" type="search" placeholder="🔍 Suchen, z. B. Quark" value="${esc(this.search)}">
      <div class="chips">${chips}</div>
      <div id="list">${this.listHtml()}</div>`;
  }

  listHtml() {
    const items = this.filtered();
    if (!items.length) return `<p class="hint center">Nichts gefunden.</p>`;
    const soon = items.filter((p) => p.days_left != null && p.days_left <= 3).sort((a, b) => a.days_left - b.days_left);
    let html = soon.length
      ? `<h3>⏰ Bald ablaufen</h3><div class="grid">${soon.map((p) => this.tile(p)).join("")}</div>`
      : "";
    const locs = this.stock.locations.filter((l) => this.loc === "all" || String(l.id) === String(this.loc));
    for (const l of locs) {
      const group = items.filter((p) => p.location_id === l.id);
      if (!group.length) continue;
      html += `<h3>${esc(l.name)} <span class="hint">${group.length}</span></h3>
        <div class="grid">${group.map((p) => this.tile(p)).join("")}</div>`;
    }
    const rest = items.filter((p) => !this.stock.locations.some((l) => l.id === p.location_id));
    if (rest.length) html += `<h3>Ohne Lagerort</h3><div class="grid">${rest.map((p) => this.tile(p)).join("")}</div>`;
    return html;
  }

  detailHtml() {
    const p = this.detail;
    if (!p) return "";
    const pic = this.pics.get(p.id);
    const img = pic && pic.startsWith("blob:") ? `<img src="${pic}" alt="">` : `<span class="emoji big-emoji">${p.emoji}</span>`;
    const locOptions = (this.stock?.locations || [])
      .map((l) => `<option value="${l.id}" ${l.id === p.location_id ? "selected" : ""}>${esc(l.name)}</option>`)
      .join("");
    return `<div class="sheet-bg" id="sheetbg"><div class="sheet" role="dialog">
      <div class="dpic">${img}</div>
      <h2>${esc(p.name)}</h2>
      <p>${num(p.amount)} Stück${p.opened ? ` (${num(p.opened)} offen)` : ""}${p.total && p.total !== p.amount ? ` · insgesamt ${num(p.total)}` : ""}
        ${p.days_left != null ? ` · <span class="${bbdClass(p)}">${esc(bbdText(p))}</span>` : " · läuft nicht ab"}</p>
      <div class="acts">
        <button data-act="consume">➖ 1 verbraucht</button>
        <button data-act="spoil">🗑 Weggeworfen</button>
        ${p.picnic_id ? `<button data-act="cart">🛒 In den Picnic-Warenkorb</button>` : ""}
        <label class="btn">📷 Foto<input id="ppic" type="file" accept="image/*" capture="environment" hidden></label>
        <label class="locsel">Lagerort <select id="pmove">${locOptions}</select></label>
        <button data-act="add">➕ 1 dazu</button>
      </div>
      <button id="close" class="primary">Schließen</button>
    </div></div>`;
  }

  async productAction(act, value) {
    const p = this.detail;
    if (!p) return;
    try {
      await this.api(`/product/${p.id}/${act}`, { json: { value, location_id: p.location_id } });
      const msg = {
        consume: "1 × verbraucht",
        spoil: "Als weggeworfen gebucht",
        add: "1 × dazu",
        cart: "Liegt im Picnic-Warenkorb",
        move: "Lagerort geändert",
      }[act];
      if (act === "spoil" || act === "consume") {
        if (p.amount <= 1) this.detail = null;
      }
      await this.loadStock();
      this.toast(`✅ ${msg}`);
    } catch (e) {
      this.toast(`⚠️ ${e.message}`);
    }
  }

  async productPhoto(ev) {
    const file = ev.target.files && ev.target.files[0];
    if (!file || !this.detail) return;
    const id = this.detail.id;
    try {
      const form = new FormData();
      form.append("image", await shrink(file, 800), "foto.jpg");
      await this.api(`/product/${id}/picture`, { method: "POST", body: form });
      this.pics.delete(id);
      await this.loadStock();
      this.toast("✅ Foto gespeichert");
    } catch (e) {
      this.toast(`⚠️ ${e.message}`);
    }
  }

  loadPictures() {
    const imgs = this.shadowRoot.querySelectorAll("img[data-pid]");
    if (!imgs.length) return;
    const load = async (img) => {
      const id = Number(img.dataset.pid);
      const known = this.pics.get(id);
      if (known && known.startsWith("blob:")) {
        img.src = known;
        img.removeAttribute("data-pid");
        return;
      }
      if (known) return;
      this.pics.set(id, "loading");
      try {
        const resp = await this._hass.fetchWithAuth(`${API}/picture/${id}`);
        if (!resp.ok) throw new Error();
        const url = URL.createObjectURL(await resp.blob());
        this.pics.set(id, url);
        this.shadowRoot.querySelectorAll(`img[data-pid="${id}"]`).forEach((el) => {
          el.src = url;
          el.removeAttribute("data-pid");
        });
      } catch (e) {
        this.pics.set(id, "none");
      }
    };
    if (!this._observer) {
      this._observer = new IntersectionObserver((entries) => {
        entries.forEach((e) => {
          if (e.isIntersecting) {
            this._observer.unobserve(e.target);
            load(e.target);
          }
        });
      }, { rootMargin: "200px" });
    }
    imgs.forEach((img) => this._observer.observe(img));
  }

  // ---------------------------------------------------------------- cook

  async loadCook() {
    try {
      const [current, favs] = await Promise.all([this.api("/recipe/current"), this.api("/recipe/favorites")]);
      if (current && current.title && !this.recipe) this.recipe = current;
      this.favorites = favs || [];
    } catch (e) {
      this.cookError = e.message;
    }
    this.render();
  }

  async suggest(another) {
    const wish = this.shadowRoot.querySelector("#wish")?.value || "";
    const veg = this.shadowRoot.querySelector("#veggie");
    if (veg && !another) this.veggie = veg.checked;
    this.cookBusy = "Ich überlege …";
    this.cookError = "";
    this.cooked = null;
    this.render();
    try {
      this.recipe = await this.api("/recipe/suggest", {
        json: { wish, another, vegetarian: !!this.veggie },
      });
    } catch (e) {
      this.cookError = e.message;
    }
    this.cookBusy = "";
    this.render();
  }

  async recipeAction(action) {
    try {
      if (action === "save") {
        await this.api("/recipe/save", { json: {} });
        this.favorites = await this.api("/recipe/favorites");
        this.toast("⭐ Gemerkt");
      } else if (action === "cart") {
        const boxes = [...this.shadowRoot.querySelectorAll("input.miss")];
        const names = boxes.length ? boxes.filter((c) => c.checked).map((c) => c.value) : null;
        const r = await this.api("/recipe/cart", { json: { names } });
        this.toast(
          r.added.length
            ? `🛒 Im Warenkorb: ${r.added.join(", ")}${r.unknown.length ? ` · nicht gefunden: ${r.unknown.join(", ")}` : ""}`
            : "⚠️ Bei Picnic nicht gefunden"
        );
      } else if (action === "cooked") {
        this.cooked = await this.api("/recipe/cooked", { json: {} });
        this.tab = "cook";
        this.render();
      } else if (action === "book") {
        const rows = (this.cooked || []).map((r, i) => {
          const sel = this.shadowRoot.querySelector(`#ck${i}`).value;
          const amount = Number(this.shadowRoot.querySelector(`#cka${i}`)?.value || 1);
          return { ...r, action: sel, amount };
        });
        const res = await this.api("/recipe/book_cooked", { json: { rows } });
        this.cooked = null;
        this.toast(res.failed.length ? `⚠️ Nicht geklappt: ${res.failed.map((f) => f.name).join(", ")}` : "✅ Ausgebucht – guten Appetit!");
        this.stock = null;
      }
    } catch (e) {
      this.toast(`⚠️ ${e.message}`);
    }
  }

  async favorite(id, del) {
    try {
      if (del) {
        await this.api("/recipe/delete", { json: { id } });
        this.favorites = this.favorites.filter((f) => f.id !== id);
      } else {
        this.recipe = await this.api("/recipe/load", { json: { id } });
        this.cooked = null;
      }
      this.render();
    } catch (e) {
      this.toast(`⚠️ ${e.message}`);
    }
  }

  recipeHtml(r) {
    const ings = r.ingredients
      .map((i) => `<li>✅ ${esc(i.amount)} ${esc(i.name)}${i.product_name && short(i.product_name).toLowerCase() !== i.name.toLowerCase() ? ` <span class="hint">(${esc(short(i.product_name))})</span>` : ""}</li>`)
      .join("");
    const miss = r.missing
      .map((m, i) => `<li><label class="check"><input class="miss" type="checkbox" value="${esc(m.name)}" ${m.optional ? "" : "checked"}>
        ❌ ${esc(m.amount)} ${esc(m.name)}${m.optional ? " <span class='hint'>(optional)</span>" : ""}</label></li>`)
      .join("");
    return `<div class="card">
      <h2>${esc(r.title)}</h2>
      ${r.why ? `<p>${esc(r.why)}</p>` : ""}
      ${r.vegetarian ? `<p class="hint">🥦 Ganz vegetarisch</p>` : ""}
      ${r.veggie ? `<p class="veggie">🥦 ${esc(r.veggie)}</p>` : ""}
      <p class="hint">${r.minutes ? `⏱ ${r.minutes} Min.` : ""}${r.servings ? ` · 🍽 ${r.servings} Portionen` : ""}</p>
      ${ings ? `<h3>Aus dem Vorrat</h3><ul>${ings}</ul>` : ""}
      ${miss ? `<h3>Fehlt</h3><ul>${miss}</ul><button data-r="cart">🛒 Angehaktes in den Picnic-Warenkorb</button>` : ""}
      ${r.steps.length ? `<h3>Zubereitung</h3><ol>${r.steps.map((s) => `<li>${esc(s)}</li>`).join("")}</ol>` : ""}
      <div class="acts">
        ${r.source === "suggestion" ? `<button data-r="another">🔄 Was anderes</button>` : ""}
        <button data-r="save">⭐ Merken</button>
        <button data-r="cooked" class="primary">✅ Gekocht</button>
      </div></div>`;
  }

  cookedHtml() {
    if (!this.cooked) return "";
    if (!this.cooked.length) return `<div class="card"><p>Keine Zutaten aus dem Vorrat zum Ausbuchen.</p></div>`;
    const rows = this.cooked
      .map((r, i) => `<div class="row"><b>${esc(short(r.name))}</b>
        <div class="line"><select id="ck${i}">
          <option value="consume" ${r.action === "consume" ? "selected" : ""}>aufgebraucht</option>
          <option value="open" ${r.action === "open" ? "selected" : ""}>angebrochen</option>
          <option value="none">nicht verwendet</option></select>
        <input id="cka${i}" type="number" min="1" max="20" inputmode="numeric" value="${Math.max(1, Math.round(r.amount))}" title="Anzahl"></div></div>`)
      .join("");
    return `<div class="card"><h3>Was ist aufgebraucht?</h3>${rows}
      <div class="acts"><button data-r="nocook">Abbrechen</button><button data-r="book" class="primary">Ausbuchen</button></div></div>`;
  }

  cookHtml() {
    if (this.recipeCheckActive()) return this.captureHtml(true);
    const favs = this.favorites.length
      ? `<h3>⭐ Gemerkte Rezepte</h3>${this.favorites
          .map((f) => `<div class="fav"><button class="link" data-fav="${f.id}">${esc(f.title)}</button><button class="x" data-del="${f.id}">✕</button></div>`)
          .join("")}`
      : "";
    return `
      <input id="wish" placeholder="Wunsch (optional), z. B. „mit Nudeln“ oder „schnell“">
      <label class="check"><input id="veggie" type="checkbox" ${this.veggie ? "checked" : ""}> 🥦 Ganz vegetarisch</label>
      <button id="suggest" class="primary wide">🍳 Was kann ich heute kochen?</button>
      ${this.cookBusy ? `<div class="center"><div class="spinner"></div><p>${esc(this.cookBusy)}</p></div>` : ""}
      ${this.cookError ? `<p class="err">⚠️ ${esc(this.cookError)}</p>` : ""}
      ${this.cooked ? this.cookedHtml() : this.recipe && !this.cookBusy ? this.recipeHtml(this.recipe) : ""}
      <label class="big third">📖 Rezept prüfen
        <input class="photo" data-mode="recipe" type="file" accept="image/*,application/pdf" hidden></label>
      <p class="hint center">Screenshot, Foto oder PDF der Zutatenliste (z. B. Thermomix) – was fehlt, und was passt als Ersatz?</p>
      ${favs}`;
  }

  // ---------------------------------------------------------------- capture

  async onPhoto(ev) {
    const file = ev.target.files && ev.target.files[0];
    ev.target.value = "";
    if (!file) return;
    this.mode = ev.target.dataset.mode || "receipt";
    this.state = "reading";
    this.render();
    try {
      const form = new FormData();
      const pdf = file.type === "application/pdf" || /\.pdf$/i.test(file.name);
      if (pdf) form.append("image", new Blob([file], { type: "application/pdf" }), "beleg.pdf");
      else form.append("image", await shrink(file), "foto.jpg");
      form.append("mode", this.mode);
      const result = await this.api("/receipt", { method: "POST", body: form });
      if (this.mode === "recipe") {
        this.check = result;
        this.recipe = result.recipe;
        this.state = "check";
      } else {
        this.receipt = result;
        this.receipt.items.forEach((it) => {
          it.choice = it.skip ? "skip" : it.product_id ? String(it.product_id) : "new";
        });
        this.state = "review";
      }
    } catch (e) {
      this.state = "error";
      this.message = e.message;
    }
    this.render();
  }

  collect() {
    const root = this.shadowRoot;
    const r = this.receipt;
    if (this.mode === "shelf") {
      r.location_id = root.querySelector("#loc").value;
    } else {
      r.store = root.querySelector("#store").value.trim();
      r.date = root.querySelector("#date").value;
    }
    r.items.forEach((it, i) => {
      it.choice = root.querySelector(`#p${i}`).value;
      const a = parseInt(root.querySelector(`#a${i}`).value, 10);
      it.amount = Number.isNaN(a) ? 1 : a;
      it.name = root.querySelector(`#n${i}`).value.trim() || it.name;
      const priceEl = root.querySelector(`#e${i}`);
      const price = priceEl ? priceEl.value.replace(",", ".") : "";
      it.unit_price = price === "" ? null : Number(price);
    });
  }

  async book() {
    this.collect();
    const r = this.receipt;
    if (this.mode === "shelf" && !r.location_id) {
      this.toast("Bitte oben wählen, wo fotografiert wurde");
      return;
    }
    const items = r.items
      .filter((it) => it.choice !== "skip")
      .map((it) => ({
        name: it.name,
        amount: it.amount,
        unit_price: it.unit_price,
        chilled: it.chilled,
        product_id: it.choice === "new" ? "new" : Number(it.choice),
      }));
    this.state = "booking";
    this.render();
    try {
      this.result = await this.api(`/receipt/${r.receipt_id}/book`, {
        json: this.mode === "shelf"
          ? { location_id: r.location_id ? Number(r.location_id) : null, items }
          : { store: r.store, date: r.date, items },
      });
      this.state = "done";
      this.stock = null;
    } catch (e) {
      this.state = "error";
      this.message = e.message;
    }
    this.render();
  }

  async discard() {
    if (this.receipt) {
      try {
        await this.api(`/receipt/${this.receipt.receipt_id}/discard`, { method: "POST" });
      } catch (e) {
        /* ignore */
      }
    }
    this.reset();
  }

  reset() {
    this.state = "start";
    this.receipt = null;
    this.result = null;
    this.check = null;
    this.message = "";
    this.render();
  }

  rowHtml(it, i, products) {
    const opts = [
      `<option value="new" ${it.choice === "new" ? "selected" : ""}>➕ Neues Produkt anlegen</option>`,
      `<option value="skip" ${it.choice === "skip" ? "selected" : ""}>✖ Nicht einbuchen</option>`,
      ...products.map((p) => `<option value="${p.id}" ${String(p.id) === it.choice ? "selected" : ""}>${esc(p.name)}</option>`),
    ].join("");
    return `
      <div class="row ${it.choice === "skip" ? "skipped" : ""}" data-i="${i}">
        <div class="text">${esc(it.text || it.name)}</div>
        <select id="p${i}" class="product">${opts}</select>
        <div class="line">
          <input id="n${i}" class="name" value="${esc(it.name)}" placeholder="Name für neues Produkt" ${it.choice === "new" ? "" : "hidden"}>
        </div>
        <div class="line">
          ${this.mode === "shelf"
            ? `<label>Anzahl jetzt <input id="a${i}" type="number" min="0" max="99" inputmode="numeric" value="${it.amount}"></label>
               <label>laut Vorrat <input value="${it.product_id ? Math.round(it.in_stock || 0) : "–"}" disabled></label>`
            : `<label>Menge <input id="a${i}" type="number" min="1" max="99" inputmode="numeric" value="${it.amount}"></label>
               <label>€/Stück <input id="e${i}" inputmode="decimal" value="${euro(it.unit_price)}"></label>`}
        </div>
      </div>`;
  }

  checkHtml() {
    const c = this.check;
    const icon = { have: "✅", low: "⚠️", missing: "❌" };
    const rows = c.items
      .map((it) => `<div class="row"><b>${icon[it.status]} ${esc(it.amount)} ${esc(it.name)}</b>
        ${it.product_name ? `<div class="hint">im Vorrat: ${esc(short(it.product_name))}</div>` : ""}
        ${it.substitute ? `<div>↪ Ersatz: <b>${esc(it.substitute.name)}</b></div>` : ""}
        ${it.note ? `<div class="hint">${esc(it.note)}</div>` : ""}</div>`)
      .join("");
    const missing = c.recipe.missing;
    return `<h2>${esc(c.recipe.title)}</h2>
      <p class="hint">${c.items.filter((i) => i.status === "have").length} von ${c.items.length} Zutaten da${missing.length ? `, ${missing.length} fehlen ohne Ersatz` : ""}.</p>
      ${rows}
      <div class="acts">
        ${missing.length ? `<button data-r="cartall">🛒 Fehlendes in den Warenkorb</button>` : ""}
        <button data-r="cooked" class="primary">✅ Gekocht</button>
      </div>
      <button id="again">Anderes Rezept prüfen</button>`;
  }

  scannerSwitchHtml() {
    const ent = this.config?.scanner_entity;
    const st = ent && this._hass?.states[ent];
    if (!st) return "";
    const on = st.state === "on";
    return `<button id="scanswitch" class="scanswitch ${on ? "on" : ""}">
        <span>${on ? "➕ Mülleimer-Scanner bucht ein" : "➖ Mülleimer-Scanner bucht aus"}</span>
        <span class="sw"><span></span></span></button>
      <p class="hint">${on ? "Jeder Scan an der Schublade zählt +1. Schaltet 2 Min. nach dem letzten Scan von selbst zurück." : "Einschalten, um Gekauftes am Scanner einzubuchen."}</p>`;
  }

  recipeCheckActive() {
    return this.mode === "recipe" && this.state !== "start";
  }

  captureHtml(recipe = false) {
    const s = this.recipeCheckActive() && !recipe ? "start" : this.state;
    if (s === "start") {
      return `<div class="center">
        ${this.scannerSwitchHtml()}
        <div class="scanbtns">
          <button class="scanbtn" data-scan="consume">📷 ➖ Verbraucht</button>
          <button class="scanbtn add" data-scan="add">📷 ➕ Eingekauft</button>
        </div>
        <p class="hint">Barcodes mit dem Handy scannen – jede Packung wird sofort −1 bzw. +1 gebucht.</p>
        <button class="big inv" id="invstart">📋 Inventur je Lagerort</button>
        <button class="big mv" id="mvstart">📦 Umlagern</button>
        <p class="hint">Mehrere Produkte auf einmal von einem Lagerort an einen anderen bringen, z. B. Küche → Keller.</p>
        <p class="hint">Ort wählen (z. B. Keller) und alles zählen – per Scan, − / + oder ✓. Am Ende wird der Bestand übernommen.</p>
        <label class="big">🧾 Kassenbon fotografieren
          <input class="photo" data-mode="receipt" type="file" accept="image/*" capture="environment" hidden></label>
        <p class="hint">Gekauftes einbuchen – Bon möglichst gerade und vollständig.</p>
        <label class="big alt">🧊 Fach oder Regal fotografieren
          <input class="photo" data-mode="shelf" type="file" accept="image/*" capture="environment" hidden></label>
        <p class="hint">Inventur: Was zu sehen ist, wird gezählt und als Bestand übernommen.</p>
        <label class="big pdf">📄 Kassenbon als PDF oder aus der Galerie
          <input class="photo" data-mode="receipt" type="file" accept="image/*,application/pdf" hidden></label>
        <p class="hint">Z. B. der digitale Bon aus der Supermarkt-App.</p>
      </div>`;
    }
    if (s === "reading" || s === "booking") {
      const what = { shelf: "Foto wird ausgewertet …", recipe: "Rezept wird geprüft …", receipt: "Bon wird gelesen …" }[this.mode];
      return `<div class="center"><div class="spinner"></div>
        <p>${s === "reading" ? `${what} das dauert ein paar Sekunden.` : "Wird eingebucht …"}</p></div>`;
    }
    if (s === "error") {
      return `<div class="center"><p class="err">⚠️ ${esc(this.message)}</p><button id="again" class="primary">Nochmal</button></div>`;
    }
    if (s === "check") return this.checkHtml();
    if (s === "done") {
      const r = this.result;
      const n = r.booked.reduce((sum, b) => sum + b.amount, 0);
      return `<div class="center">
        <p class="ok">✅ ${this.mode === "shelf" ? `${r.booked.length} Produkte im Bestand aktualisiert` : `${n} Artikel eingebucht`}${r.created.length ? `, ${r.created.length} neu angelegt` : ""}.</p>
        ${r.failed.length ? `<p class="err">Nicht geklappt: ${r.failed.map((f) => esc(f.name)).join(", ")}</p>` : ""}
        <button id="again" class="primary">${this.mode === "shelf" ? "Nächstes Fach" : "Nächster Bon"}</button></div>`;
    }
    const r = this.receipt;
    const sum = r.items.filter((it) => !it.skip).reduce((t, it) => t + (it.unit_price || 0) * it.amount, 0);
    const shelf = this.mode === "shelf";
    const head = shelf
      ? `<div class="head"><label>Wo fotografiert? <select id="loc">
           <option value="">– Lagerort wählen –</option>
           ${(r.locations || []).map((l) => `<option value="${l.id}" ${String(l.id) === String(r.location_id || "") ? "selected" : ""}>${esc(l.name)}</option>`).join("")}
         </select></label></div>
         <p class="hint">${r.items.length} Produkte erkannt. Die Anzahl wird als Bestand übernommen –
           was in einem anderen Fach noch liegt, dort mitzählen oder hier erhöhen.</p>`
      : `<div class="head">
          <label>Geschäft <input id="store" value="${esc(r.store || "")}"></label>
          <label>Datum <input id="date" type="date" value="${esc(r.date || new Date().toISOString().slice(0, 10))}"></label>
        </div>
        <p class="hint">${r.items.length} Zeilen gelesen${r.total ? ` · Bon-Summe ${euro(r.total)} €, erkannt ${euro(sum)} €` : ""}.
          Prüfe vor allem die Zuordnung.</p>`;
    return `${head}
      ${r.items.map((it, i) => this.rowHtml(it, i, r.products)).join("")}
      <div class="actions sticky">
        <button id="discard">Verwerfen</button>
        <button id="book" class="primary">${shelf ? "Bestand übernehmen" : "Einbuchen"}</button>
      </div>`;
  }

  // ---------------------------------------------------------------- render

  // ---------------------------------------------------------------- inventory
  // One location after the other: everything that should be there is listed with
  // its old amount; count it (− / + / "stimmt"), scan with the phone or take a
  // shelf photo. "Lagerort fertig" sets the counted amounts in Grocy; products
  // nobody counted are set to 0 only after asking.

  async startInventory() {
    this.detail = null;
    this.inv = { loc: null, counts: {}, extra: {}, notes: [], created: {}, first: false, review: false, busy: "", confirm: false, result: null, products: null };
    this.render();
    if (!this.stock || this.stock.error) {
      await this.loadStock();
      this.render();
    }
  }

  // Counts survive a reload of the page: one draft per location on this device.
  drafts() {
    try {
      return JSON.parse(localStorage.getItem(DRAFTS) || "{}") || {};
    } catch (e) {
      return {};
    }
  }

  saveDraft(remove = false) {
    const inv = this.inv;
    if (!inv || inv.loc == null || (inv.result && !remove)) return;
    const all = this.drafts();
    if (remove) delete all[inv.loc];
    else if (Object.keys(inv.counts).length || Object.keys(inv.created).length) {
      all[inv.loc] = { counts: inv.counts, extra: inv.extra, notes: inv.notes, created: inv.created, first: inv.first, time: Date.now() };
    } else if (all[inv.loc]) delete all[inv.loc];
    else return;
    try {
      localStorage.setItem(DRAFTS, JSON.stringify(all));
    } catch (e) {
      /* no storage */
    }
  }

  // New products of this inventory: fix names, merge duplicates.
  invReviewHtml() {
    const inv = this.inv;
    const list = Object.values(inv.created);
    const row = (p) => {
      const others = (inv.products || []).filter((o) => o.id !== p.id);
      const like = (p.suggestions || []).map((n) => others.find((o) => o.name === n)).filter(Boolean);
      const opt = (o) => `<option value="${o.id}">${esc(o.name)}</option>`;
      return `<div class="card">
        <label>Name<input data-newname="${p.id}" value="${esc(p.name)}"></label>
        <label>Doppelt? Zusammenführen mit
          <select data-newmerge="${p.id}"><option value="">– nein, ist neu –</option>
          ${like.length ? `<optgroup label="Ähnlich">${like.map(opt).join("")}</optgroup>` : ""}
          <optgroup label="Alle Produkte">${others.map(opt).join("")}</optgroup></select></label>
        ${like.length ? `<p class="hint">Ähnlich vorhanden: ${esc(like[0].name)}</p>` : ""}
        ${inv.result ? "" : `<button data-invdel="${p.id}">🗑 Löschen</button>`}
      </div>`;
    };
    return `<div class="sheet-bg"><div class="sheet" role="dialog">
      <h2>🆕 Neu angelegt (${list.length})</h2>
      <p class="hint">Namen antippen und ändern. Prüfen ist freiwillig.</p>
      ${inv.products ? list.map(row).join("") : `<div class="spinner"></div>`}
      <button id="invreviewclose" class="primary">Fertig</button>
    </div></div>`;
  }

  async invOpenReview() {
    this.inv.review = true;
    this.render();
    try {
      this.inv.products = await this.api("/products");
    } catch (e) {
      this.inv.products = [];
      this.toast(`⚠️ ${e.message}`);
    }
    this.render();
  }

  async invRename(id, name) {
    const inv = this.inv;
    const old = inv.created[id]?.name;
    name = name.trim();
    if (!name || name === old) return;
    try {
      await this.api(`/product/${id}/rename`, { json: { value: name } });
      inv.created[id].name = name;
      if (inv.extra[id]) inv.extra[id].name = name;
      this.saveDraft();
      this.toast("Name geändert");
    } catch (e) {
      this.toast(`⚠️ ${e.message}`);
    }
  }

  async invMerge(id, keepId) {
    const inv = this.inv;
    const keep = inv.products.find((p) => p.id === keepId);
    if (!keep || !confirm(`„${inv.created[id].name}“ mit „${keep.name}“ zusammenführen? Das lässt sich nicht rückgängig machen.`)) {
      this.render();
      return;
    }
    try {
      await this.api(`/product/${id}/merge`, { json: { value: keepId } });
      const n = inv.counts[id];
      if (n != null && !inv.result) this.invAddProduct(keepId, keep.name, 0, n);
      delete inv.counts[id];
      delete inv.extra[id];
      delete inv.created[id];
      inv.products = inv.products.filter((p) => p.id !== id);
      this.toast(`Zusammengeführt mit ${keep.name}`);
    } catch (e) {
      this.toast(`⚠️ ${e.message}`);
      this.render();
    }
  }

  invItems() {
    const inv = this.inv;
    const own = (this.stock?.products || []).filter((p) => String(p.location_id) === String(inv.loc));
    const ids = new Set(own.map((p) => p.id));
    const extra = Object.values(inv.extra).filter((p) => !ids.has(p.id));
    return [...own, ...extra];
  }

  invSet(id, amount) {
    this.inv.counts[id] = Math.max(0, Math.round(Number(amount) * 10) / 10);
  }

  invAddProduct(id, name, _before, add = 1) {
    // Counts are per location: a product that so far only lies elsewhere starts at 0 here.
    const inv = this.inv;
    const all = this.stock?.products || [];
    const here = all.find((p) => p.id === id && String(p.location_id) === String(inv.loc));
    if (!here && !inv.extra[id]) {
      const elsewhere = all.find((p) => p.id === id);
      inv.extra[id] = elsewhere
        ? { ...elsewhere, amount: 0, location_id: Number(inv.loc), extra: true }
        : { id, name: name || `Produkt ${id}`, amount: 0, emoji: "🛒", picture: false, extra: true };
    }
    const now = inv.counts[id];
    this.invSet(id, (now == null ? 0 : now) + add);
    return inv.counts[id];
  }

  invHtml() {
    const inv = this.inv;
    if (!this.stock) return `<div class="center"><div class="spinner"></div></div>`;
    if (inv.result) {
      const r = inv.result;
      const nextLocs = this.stock.locations.filter((l) => !inv.done?.includes(l.id));
      return `<div class="center">
        <p class="ok">✅ ${r.changed.length} Produkte angepasst, ${r.unchanged} stimmten schon.</p>
        ${r.changed.length ? `<ul class="invlist">${r.changed.map((c) => `<li>${esc(short(c.name))}: ${num(c.before)} → <b>${num(c.after)}</b></li>`).join("")}</ul>` : ""}
        ${r.failed.length ? `<p class="err">Nicht geklappt: ${r.failed.map((f) => esc(f.name)).join(", ")}</p>` : ""}
        ${nextLocs.length ? `<button id="invnext" class="primary wide">Nächster Lagerort</button>` : ""}
        ${Object.keys(inv.created).length ? `<button id="invreview" class="wide">🆕 Neu angelegt prüfen (${Object.keys(inv.created).length})</button>` : ""}
        <button id="invend" class="wide">Inventur beenden</button></div>${inv.review ? this.invReviewHtml() : ""}`;
    }
    if (inv.loc == null) {
      const all = this.stock.products;
      const drafts = this.drafts();
      const locs = this.stock.locations
        .map((l) => {
          const n = all.filter((p) => p.location_id === l.id).length;
          const done = drafts[l.id] ? ` · angefangen (${Object.keys(drafts[l.id].counts || {}).length})` : inv.done?.includes(l.id) ? " ✅" : "";
          return `<button class="wide" data-invloc="${l.id}">${esc(l.name)} <span class="hint">${n} Produkte${done}</span></button>`;
        })
        .join("");
      return `<h2>📋 Inventur</h2>
        <p class="hint">Wähle den Lagerort, den du jetzt durchzählst. Danach den nächsten.</p>
        ${locs}
        <button id="invcancel" class="wide">Abbrechen</button>`;
    }
    const loc = this.stock.locations.find((l) => String(l.id) === String(inv.loc));
    const items = this.invItems();
    const counted = items.filter((p) => inv.counts[p.id] != null).length;
    const rows = items
      .map((p) => {
        const c = inv.counts[p.id];
        const pic = this.pics.get(p.id);
        const img = p.picture && pic && pic.startsWith("blob:")
          ? `<img src="${pic}" alt="">`
          : p.picture && (!pic || pic === "loading")
          ? `<img data-pid="${p.id}" alt="">`
          : `<span class="emoji small-emoji">${p.emoji || "🛒"}</span>`;
        return `<div class="invrow ${c != null ? "done" : ""}">
          <div class="ipic">${img}</div>
          <div class="iname">${esc(short(p.name))}<div class="hint">bisher hier ${num(p.amount)}${p.extra ? " · neu hier" : ""}</div></div>
          <div class="icount">
            <button data-invminus="${p.id}">−</button>
            <input data-invval="${p.id}" type="number" inputmode="decimal" min="0" step="1" value="${c != null ? c : ""}" placeholder="${num(p.amount)}">
            <button data-invplus="${p.id}">+</button>
            ${p.extra || inv.created[p.id] ? `<button data-invdel="${p.id}" title="Entfernen" aria-label="Entfernen">🗑</button>` : c == null ? `<button class="ok-btn" data-invok="${p.id}" title="Menge stimmt">✓</button>` : `<button class="ok-btn undo" data-invundo="${p.id}" title="Zurücksetzen">↺</button>`}
          </div>
        </div>`;
      })
      .join("");
    const prodOpts = inv.products
      ? inv.products.map((p) => `<option value="${p.id}">${esc(p.name)}</option>`).join("")
      : "";
    return `<h2>📋 Inventur: ${esc(loc ? loc.name : "")}</h2>
      <p class="hint">${counted} von ${items.length} gezählt. ✓ = Menge stimmt. Gezählt wird nur, was hier liegt – andere Lagerorte bleiben, wie sie sind.</p>
      <div class="actions">
        <button data-scan="count">📷 Scannen</button>
        <label class="btn">🧊 Regal-Foto<input id="invphoto" type="file" accept="image/*" capture="environment" hidden></label>
        <button id="invaddbtn">➕ Produkt</button>
      </div>
      <button id="invfirst" class="scanswitch ${inv.first ? "on" : ""}" style="margin-top:10px">
        <span>⚡ Erstaufnahme</span><span class="sw"><span></span></span></button>
      <p class="hint">${inv.first ? "Unbekannte Barcodes werden beim Scannen sofort hier angelegt. Nur ohne gefundenen Namen hält der Scanner an." : "Einschalten, wenn viele Produkte noch unbekannt sind."}</p>
      ${Object.keys(inv.created).length ? `<button id="invreview" class="wide">🆕 Neu angelegt prüfen (${Object.keys(inv.created).length})</button>` : ""}
      ${inv.products && !inv.review ? `<div class="manual"><select id="invpick"><option value="">– Produkt wählen –</option>${prodOpts}</select><button id="invpickok">Dazu</button></div>` : ""}
      ${inv.busy ? `<div class="center"><div class="spinner"></div><p class="hint">${esc(inv.busy)}</p></div>` : ""}
      ${inv.notes.length ? `<p class="hint">Auf dem Foto, aber nicht zugeordnet: ${inv.notes.map(esc).join(", ")} – bitte scannen oder über „➕ Produkt“ zählen.</p>` : ""}
      ${rows || `<p class="hint center">Laut Vorrat liegt hier nichts. Scanne, was du findest.</p>`}
      <div class="actions sticky">
        <button id="invback">Zurück</button>
        <button id="invfinish" class="primary">Lagerort fertig</button>
      </div>
      ${inv.confirm ? this.invConfirmHtml(items) : ""}${inv.review ? this.invReviewHtml() : ""}`;
  }

  invConfirmHtml(items) {
    const open = items.filter((p) => this.inv.counts[p.id] == null);
    return `<div class="sheet-bg" id="invconfirmbg"><div class="sheet" role="dialog">
      <h2>${open.length} nicht gezählt</h2>
      <p>${open.map((p) => esc(short(p.name))).join(", ")}</p>
      <p class="hint">Sind die weg? Dann werden sie auf 0 gesetzt. Sonst bleibt ihre Menge, wie sie ist.</p>
      <div class="acts">
        <button data-invbook="zero" class="primary">Ja, auf 0 setzen</button>
        <button data-invbook="keep">Nein, so lassen</button>
        <button id="invconfirmback">Weiter zählen</button>
      </div>
    </div></div>`;
  }

  async invFinish(zeroOpen) {
    const inv = this.inv;
    const items = this.invItems();
    const counts = Object.entries(inv.counts).map(([id, amount]) => ({ product_id: Number(id), amount }));
    const zero = zeroOpen ? items.filter((p) => inv.counts[p.id] == null).map((p) => p.id) : [];
    inv.confirm = false;
    if (!counts.length && !zero.length) {
      this.toast("Nichts gezählt");
      return;
    }
    inv.busy = "Wird übernommen …";
    this.render();
    try {
      inv.result = await this.api("/inventory", { json: { location_id: inv.loc, counts, zero } });
      inv.done = [...(inv.done || []), Number(inv.loc)];
      this.saveDraft(true);
      await this.loadStock();
    } catch (e) {
      this.toast(`⚠️ ${e.message}`);
    } finally {
      inv.busy = "";
      this.render();
    }
  }

  // ------------------------------------------------------------ Umlagern
  async startMove() {
    this.mv = { from: null, to: "", sel: {}, busy: "", result: null };
    this.render();
    if (!this.stock || this.stock.error) {
      await this.loadStock();
      this.render();
    }
  }

  mvHtml() {
    const mv = this.mv;
    if (!this.stock) return `<div class="center"><div class="spinner"></div></div>`;
    const locs = this.stock.locations || [];
    const all = this.stock.products || [];
    const locName = (id) => (locs.find((l) => String(l.id) === String(id)) || {}).name || "";
    if (mv.result) {
      const r = mv.result;
      return `<div class="center">
        <p class="ok">✅ ${r.moved.length} Produkte nach ${esc(locName(mv.to))} umgelagert.</p>
        ${r.moved.length ? `<ul class="invlist">${r.moved.map((m) => `<li>${esc(short(m.name))}: ${num(m.amount)}</li>`).join("")}</ul>` : ""}
        ${r.failed.length ? `<p class="err">Nicht geklappt: ${r.failed.map((f) => `${esc(f.name)} (${esc(f.message)})`).join(", ")}</p>` : ""}
        <button id="mvagain" class="primary wide">Weitere umlagern</button>
        <button id="mvend" class="wide">Fertig</button></div>`;
    }
    if (mv.from == null) {
      const btns = locs
        .map((l) => {
          const n = all.filter((p) => p.location_id === l.id).length;
          return n ? `<button class="wide" data-mvfrom="${l.id}">${esc(l.name)} <span class="hint">${n} Produkte</span></button>` : "";
        })
        .join("");
      return `<h2>📦 Umlagern</h2>
        <p class="hint">Von wo sollen Sachen weg?</p>
        ${btns || `<p class="hint">Im Vorrat liegt nichts.</p>`}
        <button id="mvcancel" class="wide">Abbrechen</button>`;
    }
    const items = all.filter((p) => String(p.location_id) === String(mv.from)).sort((a, b) => a.name.localeCompare(b.name));
    const n = items.filter((p) => mv.sel[p.id]).length;
    const rows = items
      .map((p) => `<label class="mvrow"><input type="checkbox" data-mvsel="${p.id}" ${mv.sel[p.id] ? "checked" : ""}>
          <span class="emoji small-emoji">${p.emoji || "🛒"}</span>
          <span class="iname">${esc(short(p.name))}<span class="hint"> · ${num(p.amount)}</span></span></label>`)
      .join("");
    const targets = locs
      .filter((l) => String(l.id) !== String(mv.from))
      .map((l) => `<option value="${l.id}" ${String(l.id) === String(mv.to) ? "selected" : ""}>${esc(l.name)}</option>`)
      .join("");
    return `<h2>📦 Umlagern aus ${esc(locName(mv.from))}</h2>
      <p class="hint">Häkchen setzen bei allem, was woanders liegt. Es wird jeweils die ganze Menge von hier umgelagert.</p>
      <div class="actions"><button id="mvall">${n === items.length && n ? "Keine" : "Alle"} auswählen</button></div>
      ${rows}
      ${mv.busy ? `<div class="center"><div class="spinner"></div><p class="hint">${esc(mv.busy)}</p></div>` : ""}
      <div class="actions sticky">
        <label class="locsel">Nach <select id="mvto"><option value="">– Lagerort wählen –</option>${targets}</select></label>
        <button id="mvback">Zurück</button>
        <button id="mvgo" class="primary">${n} umlagern</button>
      </div>`;
  }

  async mvGo() {
    const mv = this.mv;
    const ids = Object.keys(mv.sel).filter((id) => mv.sel[id]).map(Number);
    if (!ids.length) return this.toast("Bitte Produkte auswählen");
    if (!mv.to) return this.toast("Bitte wählen, wohin");
    mv.busy = "Wird umgelagert …";
    this.render();
    try {
      mv.result = await this.api("/transfer", { json: { from: Number(mv.from), to: Number(mv.to), product_ids: ids } });
      await this.loadStock();
    } catch (e) {
      this.toast(`⚠️ ${e.message}`);
    } finally {
      mv.busy = "";
      this.render();
    }
  }

  bindMv() {
    const root = this.shadowRoot;
    root.querySelector("#mvstart")?.addEventListener("click", () => this.startMove());
    const mv = this.mv;
    if (!mv) return;
    const close = () => {
      this.mv = null;
      this.render();
    };
    root.querySelector("#mvcancel")?.addEventListener("click", close);
    root.querySelector("#mvend")?.addEventListener("click", close);
    root.querySelector("#mvagain")?.addEventListener("click", () => this.startMove());
    root.querySelector("#mvback")?.addEventListener("click", () => {
      mv.from = null;
      mv.sel = {};
      this.render();
    });
    root.querySelectorAll("[data-mvfrom]").forEach((b) =>
      b.addEventListener("click", () => {
        mv.from = Number(b.dataset.mvfrom);
        this.render();
      })
    );
    root.querySelectorAll("[data-mvsel]").forEach((c) =>
      c.addEventListener("change", () => {
        mv.sel[c.dataset.mvsel] = c.checked;
        const n = Object.values(mv.sel).filter(Boolean).length;
        const go = root.querySelector("#mvgo");
        if (go) go.textContent = `${n} umlagern`;
      })
    );
    root.querySelector("#mvto")?.addEventListener("change", (e) => {
      mv.to = e.target.value;
    });
    root.querySelector("#mvall")?.addEventListener("click", () => {
      const items = (this.stock?.products || []).filter((p) => String(p.location_id) === String(mv.from));
      const allOn = items.length && items.every((p) => mv.sel[p.id]);
      mv.sel = {};
      if (!allOn) items.forEach((p) => (mv.sel[p.id] = true));
      this.render();
    });
    root.querySelector("#mvgo")?.addEventListener("click", () => this.mvGo());
  }

  async invPhoto(ev) {
    const file = ev.target.files && ev.target.files[0];
    ev.target.value = "";
    if (!file || !this.inv) return;
    const inv = this.inv;
    inv.busy = "Foto wird ausgewertet …";
    this.render();
    try {
      const form = new FormData();
      form.append("image", await shrink(file), "regal.jpg");
      form.append("mode", "shelf");
      const r = await this.api("/receipt", { method: "POST", body: form });
      let n = 0;
      for (const it of r.items || []) {
        const amount = Math.max(0, Math.round(Number(it.amount) || 0));
        if (it.product_id && amount) {
          this.invAddProduct(Number(it.product_id), it.product_name, it.in_stock, amount);
          n += 1;
        } else if (!it.product_id && it.name) {
          inv.notes.push(it.name);
        }
      }
      this.api(`/receipt/${r.receipt_id}/discard`, { method: "POST" }).catch(() => {});
      this.toast(`🧊 ${n} Produkte vom Foto gezählt`);
    } catch (e) {
      this.toast(`⚠️ ${e.message}`);
    } finally {
      inv.busy = "";
      this.render();
    }
  }

  bindInv() {
    const root = this.shadowRoot;
    root.querySelector("#invstart")?.addEventListener("click", () => this.startInventory());
    const inv = this.inv;
    if (!inv) return;
    root.querySelector("#invcancel")?.addEventListener("click", () => {
      this.inv = null;
      this.render();
    });
    root.querySelectorAll("[data-invloc]").forEach((b) =>
      b.addEventListener("click", () => {
        inv.loc = Number(b.dataset.invloc);
        const draft = this.drafts()[inv.loc] || {};
        inv.counts = draft.counts || {};
        inv.extra = draft.extra || {};
        inv.notes = draft.notes || [];
        inv.created = draft.created || {};
        inv.first = !!draft.first;
        this.render();
        if (draft.time) {
          const t = new Date(draft.time);
          this.toast(`Zählung vom ${t.toLocaleDateString("de-DE")}, ${t.toLocaleTimeString("de-DE", { hour: "2-digit", minute: "2-digit" })} geladen`);
        }
      })
    );
    root.querySelector("#invback")?.addEventListener("click", () => {
      if (Object.keys(inv.counts).length && !confirm("Gezähltes verwerfen?")) return;
      this.saveDraft(true);
      inv.loc = null;
      this.render();
    });
    root.querySelector("#invfirst")?.addEventListener("click", () => {
      inv.first = !inv.first;
      this.render();
    });
    root.querySelector("#invreview")?.addEventListener("click", () => this.invOpenReview());
    root.querySelector("#invreviewclose")?.addEventListener("click", () => {
      inv.review = false;
      inv.products = null;
      this.render();
    });
    root.querySelectorAll("[data-invdel]").forEach((b) =>
      b.addEventListener("click", async () => {
        const id = Number(b.dataset.invdel);
        const name = inv.created[id]?.name || inv.extra[id]?.name || "Produkt";
        if (inv.created[id] && !confirm(`„${name}“ wieder löschen? Es wurde bei dieser Zählung neu angelegt.`)) return;
        try {
          await this.invRemove(id);
          this.toast(`Entfernt: ${name}`);
        } catch (e) {
          this.toast(`⚠️ ${e.message}`);
        }
      })
    );
    root.querySelectorAll("[data-newname]").forEach((el) =>
      el.addEventListener("change", () => this.invRename(Number(el.dataset.newname), el.value))
    );
    root.querySelectorAll("[data-newmerge]").forEach((el) =>
      el.addEventListener("change", () => el.value && this.invMerge(Number(el.dataset.newmerge), Number(el.value)))
    );
    const item = (id) => this.invItems().find((p) => p.id === Number(id));
    root.querySelectorAll("[data-invplus]").forEach((b) =>
      b.addEventListener("click", () => {
        const id = Number(b.dataset.invplus);
        const c = inv.counts[id];
        this.invSet(id, c == null ? item(id)?.amount + 1 || 1 : c + 1);
        this.render();
      })
    );
    root.querySelectorAll("[data-invminus]").forEach((b) =>
      b.addEventListener("click", () => {
        const id = Number(b.dataset.invminus);
        const c = inv.counts[id];
        this.invSet(id, (c == null ? item(id)?.amount || 0 : c) - 1);
        this.render();
      })
    );
    root.querySelectorAll("[data-invok]").forEach((b) =>
      b.addEventListener("click", () => {
        const id = Number(b.dataset.invok);
        this.invSet(id, item(id)?.amount || 0);
        this.render();
      })
    );
    root.querySelectorAll("[data-invundo]").forEach((b) =>
      b.addEventListener("click", () => {
        delete inv.counts[Number(b.dataset.invundo)];
        this.render();
      })
    );
    root.querySelectorAll("[data-invval]").forEach((el) =>
      el.addEventListener("change", () => {
        const id = Number(el.dataset.invval);
        if (el.value === "") delete inv.counts[id];
        else this.invSet(id, el.value.replace(",", "."));
        this.render();
      })
    );
    root.querySelector("#invphoto")?.addEventListener("change", (e) => this.invPhoto(e));
    root.querySelector("#invaddbtn")?.addEventListener("click", async () => {
      try {
        inv.products = await this.api("/products");
      } catch (e) {
        inv.products = [];
      }
      this.render();
    });
    root.querySelector("#invpickok")?.addEventListener("click", () => {
      const sel = root.querySelector("#invpick");
      const id = Number(sel?.value);
      if (!id) return this.toast("Bitte ein Produkt wählen");
      const p = inv.products.find((x) => x.id === id);
      this.invAddProduct(id, p?.name, 0, 1);
      inv.products = null;
      this.render();
    });
    root.querySelector("#invfinish")?.addEventListener("click", () => {
      const open = this.invItems().filter((p) => inv.counts[p.id] == null);
      if (open.length) {
        inv.confirm = true;
        this.render();
      } else this.invFinish(false);
    });
    root.querySelectorAll("[data-invbook]").forEach((b) =>
      b.addEventListener("click", () => this.invFinish(b.dataset.invbook === "zero"))
    );
    root.querySelector("#invconfirmback")?.addEventListener("click", () => {
      inv.confirm = false;
      this.render();
    });
    root.querySelector("#invnext")?.addEventListener("click", () => {
      inv.result = null;
      inv.loc = null;
      this.render();
    });
    root.querySelector("#invend")?.addEventListener("click", () => {
      this.inv = null;
      this.render();
    });
    this.loadPictures();
  }

  // ---- phone scanner ------------------------------------------------------
  // Native scanner of the HA companion app (external bus) if available,
  // otherwise the browser camera with BarcodeDetector, always manual entry.

  nativeScanner() {
    const ext = this._hass?.auth?.external;
    return ext && ext.config && ext.config.hasBarCodeScanner && typeof ext.fireMessage === "function" ? ext : null;
  }

  openScanner(mode) {
    this.detail = null;
    this.scanner = { mode, log: [], queue: [], unknown: null, busy: false, products: null, message: "" };
    this.render();
    this.startCamera();
  }

  closeScanner() {
    this.stopCamera();
    const counting = this.scanner?.mode === "count";
    this.scanner = null;
    if (!counting) this.loadStock();
    this.render();
  }

  scanCounted(res) {
    // Inventory scan: count the product in the open location.
    if (!this.inv) return `⚠️ ${res.text}: keine Inventur offen`;
    const n = this.invAddProduct(Number(res.product_id), res.name, res.amount, 1);
    return `✅ ${res.name}: gezählt ${num(n)}`;
  }

  scanTitle() {
    if (this.scanner.mode === "count") return "Inventur scannen";
    return this.scanner.mode === "add" ? "Eingekauft scannen" : "Verbraucht scannen";
  }

  startCamera() {
    const ext = this.nativeScanner();
    if (ext) {
      this.hookExternalBus();
      this.scanner.method = "native";
      this.nativeHeader();
      return;
    }
    if ("BarcodeDetector" in window && navigator.mediaDevices?.getUserMedia) {
      this.startBrowserCamera();
      return;
    }
    this.scanner.method = "manual";
    this.scanner.message = "Kamera-Scan geht in diesem Browser nicht – Barcode bitte eintippen.";
    this.render();
  }

  // Text over the camera of the app. Sending "scan" again only swaps the text there
  // (Android app 2026.11 and later); "notify" would open a dialog that needs an OK.
  nativeHeader(title, description) {
    const ext = this.nativeScanner();
    const sc = this.scanner;
    if (!ext || sc?.method !== "native") return;
    const n = sc.log.filter((l) => l.pid && !l.undone).length;
    const hint = sc.mode === "count" ? "Jede Packung zählt 1." : sc.mode === "add" ? "Jede Packung wird +1 gebucht." : "Jede Packung wird −1 gebucht.";
    ext.fireMessage({
      type: "bar_code/scan",
      payload: {
        title: title || this.scanTitle(),
        description: description || (n ? `${n} gescannt. Falsch? Über „Fertig“ entfernen.` : hint),
        alternative_option_label: "Fertig",
      },
    });
  }

  nativeLiveHeader() {
    const v = /^(\d{4})\.(\d+)/.exec(this.nativeScanner()?.config?.appVersion || "");
    return /Android/i.test(navigator.userAgent) && !!v && Number(v[1]) * 100 + Number(v[2]) >= 202611;
  }

  // Result of a scan: shown for a moment, never to be confirmed.
  flash(text, ok = true) {
    const sc = this.scanner;
    if (!sc) return;
    clearTimeout(this._flashTimer);
    const ext = this.nativeScanner();
    if (ext && sc.method === "native") {
      ext.fireMessage({ type: "haptic", payload: { hapticType: ok ? "success" : "failure" } });
      if (!this.nativeLiveHeader()) return;
      this.nativeHeader(text, " ");
      this._flashTimer = setTimeout(() => this.scanner === sc && this.nativeHeader(), ok ? FLASH_MS : FLASH_MS * 2);
      return;
    }
    if (navigator.vibrate) navigator.vibrate(ok ? 60 : [80, 60, 80]);
    sc.flash = { text, ok };
    this._flashTimer = setTimeout(() => {
      sc.flash = null;
      this.shadowRoot.querySelector("#scanflash")?.remove();
    }, ok ? FLASH_MS : FLASH_MS * 2);
  }

  hookExternalBus() {
    if (this._busHooked) return;
    const orig = window.externalBus;
    if (typeof orig !== "function") return;
    this._busHooked = orig;
    window.externalBus = (raw) => {
      try {
        const msg = typeof raw === "string" ? JSON.parse(raw) : raw;
        if (msg && msg.type === "command" && this.scanner) {
          if (msg.command === "bar_code/scan_result") this.onCode(msg.payload?.rawValue, true);
          if (msg.command === "bar_code/aborted") {
            clearTimeout(this._flashTimer); // the timer would open the camera again
            const done = msg.payload?.reason === "alternative_options";
            this.scanner.method = "paused";
            // "Fertig": first the list of scans, to take wrong ones out
            if (done && !this.scanner.busy && !this.scanner.log.length) setTimeout(() => this.closeScanner(), 0);
            else this.render();
          }
        }
      } catch (e) {
        /* ignore */
      }
      return orig(raw);
    };
  }

  unhookExternalBus() {
    if (this._busHooked) {
      window.externalBus = this._busHooked;
      this._busHooked = null;
    }
  }

  async startBrowserCamera() {
    try {
      const stream = await navigator.mediaDevices.getUserMedia({ video: { facingMode: "environment" } });
      const video = document.createElement("video");
      video.setAttribute("playsinline", "");
      video.muted = true;
      video.srcObject = stream;
      await video.play();
      this.scanVideo = video;
      this.scanner.method = "browser";
      const detector = new window.BarcodeDetector({ formats: ["ean_13", "ean_8", "upc_a", "upc_e", "code_128"] });
      this.scanTimer = setInterval(async () => {
        if (!this.scanner || this.scanner.busy || this.scanner.unknown || video.readyState < 2) return;
        try {
          const codes = await detector.detect(video);
          if (codes.length) this.onCode(codes[0].rawValue, false);
        } catch (e) {
          /* frame not ready */
        }
      }, 350);
      this.render();
    } catch (e) {
      this.scanner.method = "manual";
      this.scanner.message = `Kamera nicht verfügbar (${e.message || e}) – Barcode bitte eintippen.`;
      this.render();
    }
  }

  stopCamera() {
    clearTimeout(this._flashTimer);
    if (this.scanTimer) clearInterval(this.scanTimer);
    this.scanTimer = null;
    if (this.scanVideo) {
      this.scanVideo.srcObject?.getTracks().forEach((t) => t.stop());
      this.scanVideo = null;
    }
    const ext = this.nativeScanner();
    if (ext && this.scanner?.method === "native") ext.fireMessage({ type: "bar_code/close" });
    this.unhookExternalBus();
  }

  // One line in the list of scans; with a product it can be taken back.
  logScan(res, text) {
    this.scanner.log.unshift({
      text,
      pid: Number(res.product_id) || null,
      mode: res.mode || this.scanner.mode,
      created: !!res.created,
      tx: res.transaction_id || null,
    });
  }

  async scanUndo(index) {
    const sc = this.scanner;
    const e = sc?.log[index];
    if (!e || !e.pid || e.undone || sc.busy) return;
    sc.busy = true;
    this.render();
    try {
      if (e.mode === "count") {
        await this.invTakeBack(e.pid);
      } else {
        await this.api("/scan/undo", {
          json: {
            product_id: e.pid,
            transaction_id: e.tx,
            remove_new: sc.log.some((l) => l.pid === e.pid && l.created),
          },
        });
      }
      e.undone = true;
    } catch (err) {
      this.toast(`⚠️ ${err.message}`);
    } finally {
      sc.busy = false;
      this.render();
    }
  }

  // Inventory: one package less; at 0 the product counts as not counted again.
  async invTakeBack(id) {
    const inv = this.inv;
    if (!inv) return;
    const left = (inv.counts[id] || 0) - 1;
    if (left > 0) this.invSet(id, left);
    else await this.invRemove(id);
  }

  // Take a product out of the counting; one created by this inventory is deleted again.
  async invRemove(id) {
    const inv = this.inv;
    if (inv.created[id]) await this.api(`/product/${id}/remove_new`, { json: {} });
    delete inv.created[id];
    delete inv.counts[id];
    delete inv.extra[id];
    if (inv.products) inv.products = inv.products.filter((p) => p.id !== id);
  }

  async onCode(code, native) {
    code = String(code || "").trim();
    const sc = this.scanner;
    if (!sc || !code || sc.unknown) return;
    if (sc.busy) {
      // still looking up the last one: remember the next package
      if (code === sc.lastCode) sc.lastTime = Date.now();
      else if (!sc.queue.includes(code)) sc.queue.push(code);
      return;
    }
    const now = Date.now();
    if (code === sc.lastCode && now - sc.lastTime < AGAIN_MS) {
      sc.lastTime = now; // still in view: not another package
      return;
    }
    sc.lastCode = code;
    sc.lastTime = now;
    sc.busy = true;
    try {
      const res = await this.api("/scan/lookup", { json: { barcode: code, mode: sc.mode } });
      if (res.status === "unknown" && sc.mode === "count" && this.inv?.first && res.name) {
        // first intake: the databases know the name, create it here without asking
        const made = await this.api("/scan/assign", {
          json: { barcode: code, mode: sc.mode, name: res.name, location_id: Number(this.inv.loc) },
        });
        this.invCreated(made, res);
        const text = `🆕 ${this.scanCounted(made).replace(/^✅ /, "")}`;
        this.logScan(made, text);
        this.flash(text);
      } else if (res.status === "unknown") {
        if (native) {
          this.stopCamera();
          sc.method = "paused";
          sc.resume = true; // open the camera again afterwards
        }
        sc.unknown = res;
        if (!this.stock || this.stock.error) await this.loadStock(); // for the locations
        if (navigator.vibrate) navigator.vibrate([80, 60, 80]);
      } else {
        const text = res.status === "found" ? this.scanCounted(res) : `✅ ${res.text}`;
        this.logScan(res, text);
        this.flash(text);
      }
    } catch (e) {
      sc.log.unshift({ text: `⚠️ ${code}: ${e.message}` });
      this.flash(`⚠️ Nicht erfasst: ${e.message}`, false);
    } finally {
      sc.busy = false;
      sc.lastTime = Date.now(); // a slow lookup must not count the same package twice
      this.render();
      this.nextQueued(native);
    }
  }

  nextQueued(native) {
    const sc = this.scanner;
    if (sc && !sc.unknown && !sc.busy && sc.queue.length) this.onCode(sc.queue.shift(), native);
  }

  invCreated(res, info) {
    if (!this.inv || !res.created) return;
    this.inv.created[res.product_id] = {
      id: Number(res.product_id),
      name: res.name,
      suggestions: info.recent ? [] : info.suggestions || [],
    };
  }

  scanResume() {
    // unknown barcode settled: on with the camera without another tap
    const sc = this.scanner;
    if (!sc) return;
    const native = !!sc.resume;
    if (sc.resume) {
      sc.resume = false;
      this.startCamera();
      this.render();
    }
    this.nextQueued(native);
  }

  async scanPhoto(ev) {
    const file = ev.target.files && ev.target.files[0];
    const sc = this.scanner;
    const u = sc?.unknown;
    if (!file || !u) return;
    sc.busy = true;
    this.render();
    try {
      u.photo = await shrink(file, 1000);
      const form = new FormData();
      form.append("image", u.photo, "produkt.jpg");
      const r = await this.api("/scan/name", { method: "POST", body: form });
      if (r.name) u.name = r.name;
      else this.toast("Name nicht lesbar – bitte eintippen");
    } catch (e) {
      this.toast(`⚠️ ${e.message}`);
    } finally {
      sc.busy = false;
      this.render();
    }
  }

  // Storage location for new products: the last chosen one is preselected (per device).
  lastLocation() {
    let id = this._lastLoc;
    try {
      id = id || localStorage.getItem(LAST_LOC);
    } catch (e) {
      /* no storage */
    }
    return (this.stock?.locations || []).some((l) => String(l.id) === String(id)) ? String(id) : "";
  }

  rememberLocation(id) {
    this._lastLoc = String(id);
    try {
      localStorage.setItem(LAST_LOC, this._lastLoc);
    } catch (e) {
      /* no storage */
    }
  }

  scanLocationHtml() {
    const locs = this.stock?.locations || [];
    if (!locs.length) return "";
    if (this.scanner.mode === "count" && this.inv) {
      const here = locs.find((l) => String(l.id) === String(this.inv.loc));
      return here ? `<p class="hint">Lagerort: <b>${esc(here.name)}</b> (aus der Inventur)</p>` : "";
    }
    const sel = this.scanner.unknown.location ?? this.lastLocation();
    return `<label>Lagerort<select id="scanloc"><option value="">– Lagerort wählen –</option>${locs
      .map((l) => `<option value="${l.id}" ${String(l.id) === String(sel) ? "selected" : ""}>${esc(l.name)}</option>`)
      .join("")}</select></label>`;
  }

  async scanAssign(productId, name, locationId) {
    const sc = this.scanner;
    const u = sc?.unknown;
    if (!u) return;
    sc.busy = true;
    this.render();
    try {
      const res = await this.api("/scan/assign", {
        json: { barcode: u.barcode, mode: sc.mode, product_id: productId || null, name: name || null, location_id: locationId || null },
      });
      if (sc.mode === "count") this.invCreated(res, u);
      this.logScan(res, res.status === "found" ? this.scanCounted(res) : `✅ ${res.text}`);
      sc.unknown = null;
      if (u.photo && res.created) {
        const form = new FormData();
        form.append("image", u.photo, "produkt.jpg");
        this.api(`/product/${res.product_id}/picture`, { method: "POST", body: form }).catch(() => {});
      }
    } catch (e) {
      this.toast(`⚠️ ${e.message}`);
    } finally {
      sc.busy = false;
      this.render();
      if (!sc.unknown) this.scanResume();
    }
  }

  async loadAllProducts() {
    try {
      this.scanner.products = await this.api("/products");
    } catch (e) {
      this.scanner.products = [];
    }
    this.render();
  }

  scanHtml() {
    const sc = this.scanner;
    const modeBtn = (m, label) => `<button data-smode="${m}" class="${sc.mode === m ? "on" : ""}">${label}</button>`;
    let body;
    if (sc.unknown) {
      const u = sc.unknown;
      const names = sc.products ? sc.products.map((p) => p.name) : u.suggestions;
      const byName = new Map((sc.products || []).map((p) => [p.name, p.id]));
      const opts = names.map((n) => `<option value="${esc(byName.get(n) ?? n)}">${esc(n)}</option>`).join("");
      body = `
        <div class="card">
          <p><b>Unbekannter Barcode</b> <span class="hint">${esc(u.barcode)}</span></p>
          <label>Neues Produkt<input id="scanname" value="${esc(u.name)}" placeholder="Name eintippen"></label>
          <label class="btn" style="display:block;margin:8px 0">📷 Name vom Foto lesen<input id="scanphoto" type="file" accept="image/*" capture="environment" hidden></label>
          ${this.scanLocationHtml()}
          <button class="primary" id="scannew" ${sc.busy ? "disabled" : ""}>Neu anlegen</button>
          <p class="hint" style="margin-top:14px">…oder schon im Vorrat?${u.recent && !sc.products ? " (zuletzt gekauft)" : ""}</p>
          <select id="scanpick"><option value="">– Produkt wählen –</option>${opts}</select>
          <button id="scanpickok" ${sc.busy ? "disabled" : ""}>Zuordnen</button>
          ${sc.products ? "" : `<span class="small" id="scanall">Alle Produkte zeigen</span>`}
          <span class="small" id="scanskip">Überspringen</span>
        </div>`;
    } else {
      const cam =
        sc.method === "browser"
          ? `<div id="videoslot"></div><p class="hint center">Barcode ins Bild halten</p>`
          : sc.method === "native"
          ? `<p class="hint center">Die Scan-Kamera der App ist offen.</p><button class="big" id="scanagain">📷 Kamera wieder öffnen</button>`
          : sc.method === "paused"
          ? `<button class="big" id="scanagain">📷 Weiter scannen</button>`
          : "";
      body = `${cam}
        ${sc.message ? `<p class="hint">${esc(sc.message)}</p>` : ""}
        <div class="manual"><input id="scanmanual" inputmode="numeric" placeholder="Barcode eintippen"><button id="scanmanualok">OK</button></div>`;
    }
    return `<div class="sheet-bg" id="scanbg"><div class="sheet" role="dialog">
      <h2>📷 ${esc(this.scanTitle())}</h2>
      ${sc.mode === "count" ? "" : `<div class="modes">${modeBtn("consume", "➖ Verbraucht")}${modeBtn("add", "➕ Eingekauft")}</div>`}
      ${body}
      ${sc.busy ? `<div class="spinner"></div>` : ""}
      ${sc.flash ? `<div id="scanflash" class="scanflash ${sc.flash.ok ? "" : "bad"}">${esc(sc.flash.text)}</div>` : ""}
      <button id="scanclose" class="primary" style="width:100%;margin-top:10px">Fertig</button>
      ${sc.log.length ? `<h3>Gescannt</h3>` : ""}
      <ul class="scanlog">${sc.log
        .map((l, i) => `<li class="${l.undone ? "undone" : ""}"><span>${esc(l.text)}</span>${
          l.undone ? `<span class="hint">entfernt</span>` : l.pid && (l.mode === "count" || l.tx || l.created) ? `<button data-scanundo="${i}" ${sc.busy ? "disabled" : ""}>Entfernen</button>` : ""}</li>`)
        .join("")}</ul>
    </div></div>`;
  }

  bindScanner() {
    const root = this.shadowRoot;
    const sc = this.scanner;
    if (!sc) return;
    const slot = root.querySelector("#videoslot");
    if (slot && this.scanVideo) slot.appendChild(this.scanVideo);
    root.querySelector("#scanclose")?.addEventListener("click", () => this.closeScanner());
    root.querySelectorAll("[data-smode]").forEach((b) =>
      b.addEventListener("click", () => {
        sc.mode = b.dataset.smode;
        this.render();
      })
    );
    root.querySelectorAll("[data-scanundo]").forEach((b) => b.addEventListener("click", () => this.scanUndo(Number(b.dataset.scanundo))));
    const manual = root.querySelector("#scanmanual");
    const sendManual = () => manual?.value && this.onCode(manual.value, false);
    root.querySelector("#scanmanualok")?.addEventListener("click", sendManual);
    manual?.addEventListener("keydown", (e) => e.key === "Enter" && sendManual());
    root.querySelector("#scanagain")?.addEventListener("click", () => this.startCamera());
    root.querySelector("#scannew")?.addEventListener("click", () => {
      const name = root.querySelector("#scanname")?.value.trim();
      if (!name) return this.toast("Bitte einen Namen eintragen");
      const select = root.querySelector("#scanloc");
      if (select && !select.value) return this.toast("Bitte einen Lagerort wählen");
      if (select) this.rememberLocation(select.value);
      const loc = select ? select.value : sc.mode === "count" ? this.inv?.loc : null;
      this.scanAssign(null, name, loc ? Number(loc) : null);
    });
    // keep the input when the sheet is drawn again
    root.querySelector("#scanname")?.addEventListener("input", (e) => (sc.unknown.name = e.target.value));
    root.querySelector("#scanloc")?.addEventListener("change", (e) => (sc.unknown.location = e.target.value));
    root.querySelector("#scanpickok")?.addEventListener("click", async () => {
      const v = root.querySelector("#scanpick")?.value;
      if (!v) return this.toast("Bitte ein Produkt wählen");
      if (/^\d+$/.test(v)) return this.scanAssign(Number(v), null);
      // a suggestion name: look up its id
      if (!sc.products) sc.products = await this.api("/products");
      const hit = sc.products.find((p) => p.name === v);
      if (hit) this.scanAssign(hit.id, null);
    });
    root.querySelector("#scanall")?.addEventListener("click", () => this.loadAllProducts());
    root.querySelector("#scanskip")?.addEventListener("click", () => {
      sc.log.unshift({ text: `⏭ ${sc.unknown.barcode} übersprungen` });
      sc.unknown = null;
      this.render();
      this.scanResume();
    });
    root.querySelector("#scanphoto")?.addEventListener("change", (e) => this.scanPhoto(e));
  }

  render() {
    if (!this._hass) return;
    this.saveDraft();
    const body = this.tab === "pantry" ? this.pantryHtml() : this.tab === "cook" ? this.cookHtml() : this.inv ? this.invHtml() : this.mv ? this.mvHtml() : this.captureHtml();
    const tabBtn = (id, label) => `<button class="tab ${this.tab === id ? "on" : ""}" data-tab="${id}">${label}</button>`;
    this.shadowRoot.innerHTML = `
      <style>
        :host { display:block; background: var(--primary-background-color); min-height:${this.embedded ? "60vh" : "100vh"};
          color: var(--primary-text-color); font-family: var(--paper-font-body1_-_font-family, Roboto, sans-serif); }
        .toolbar { display:flex; align-items:center; height:56px; padding:0 4px; gap:4px;
          background: var(--app-header-background-color, var(--primary-color)); color: var(--app-header-text-color, #fff); font-size:20px; }
        .tabs { display:flex; background: var(--app-header-background-color, var(--primary-color)); position:sticky; top:0; z-index:2; }
        .tab { flex:1; border:none; border-radius:0; background:transparent; color: var(--app-header-text-color, #fff);
          opacity:.75; padding:12px 4px; font-size:16px; border-bottom:3px solid transparent; }
        .tab.on { opacity:1; border-bottom-color: var(--app-header-text-color, #fff); font-weight:600; }
        .content { max-width:760px; margin:0 auto; padding:12px 12px 90px; }
        .center { text-align:center; padding:24px 8px; }
        .big { display:block; width:100%; box-sizing:border-box; border:none; text-align:center;
          margin:18px auto 8px; padding:20px; border-radius:16px; font-size:21px; cursor:pointer;
          background: var(--primary-color); color: var(--text-primary-color, #fff); }
        .big.alt { background: var(--accent-color, #ff9800); }
        .big.third { background: #5c6bc0; }
        .big.pdf { background: #00897b; }
        .small { display:inline-block; color: var(--primary-color); cursor:pointer; padding:8px; }
        .head { display:flex; gap:12px; flex-wrap:wrap; } .head label { flex:1 1 140px; }
        label { font-size:13px; color: var(--secondary-text-color); }
        input, select { width:100%; box-sizing:border-box; font-size:16px; padding:9px; margin-top:4px;
          border:1px solid var(--divider-color); border-radius:10px; background: var(--card-background-color); color: var(--primary-text-color); }
        .row, .card { background: var(--card-background-color); border-radius:12px; padding:12px; margin:10px 0;
          box-shadow: var(--ha-card-box-shadow, 0 1px 3px rgba(0,0,0,.2)); }
        .row.skipped { opacity:.45; }
        .text { font-family: monospace; font-size:13px; color: var(--secondary-text-color); margin-bottom:6px; }
        .line { display:flex; gap:10px; } .line label, .line select { flex:1; } .line input[type=number] { width:80px; flex:0 0 80px; }
        .hint { color: var(--secondary-text-color); font-size:14px; }
        .veggie { background: rgba(76,175,80,.12); border-left: 3px solid #4caf50; padding: 6px 10px; border-radius: 6px; }
        h2 { margin:6px 0; font-size:21px; } h3 { margin:18px 0 6px; font-size:16px; }
        .actions, .acts { display:flex; gap:10px; flex-wrap:wrap; margin-top:10px; }
        .sticky { position:sticky; bottom:0; padding:12px 0; background: var(--primary-background-color); }
        button, .btn { flex:1 1 auto; font-size:16px; padding:12px; border-radius:12px; border:1px solid var(--divider-color);
          background: var(--card-background-color); color: var(--primary-text-color); cursor:pointer; text-align:center; }
        button.primary { background: var(--primary-color); color: var(--text-primary-color, #fff); border:none; }
        .wide { display:block; width:100%; margin:10px 0; font-size:18px; padding:16px; }
        .err { color: var(--error-color, #c00); } .ok { font-size:18px; }
        .red { color: var(--error-color, #d32f2f); font-weight:600; } .orange { color: #ef6c00; font-weight:600; }
        .chips { display:flex; gap:8px; overflow-x:auto; padding:10px 0 4px; }
        .chip { flex:0 0 auto; padding:7px 14px; border-radius:18px; font-size:14px; }
        .big.inv { background: #8d6e63; border:none; }
        .invrow { display:flex; align-items:center; gap:10px; background: var(--card-background-color); border-radius:12px;
          padding:8px; margin:8px 0; box-shadow: var(--ha-card-box-shadow, 0 1px 3px rgba(0,0,0,.2)); }
        .invrow.done { outline:2px solid #43a047; }
        .ipic { flex:0 0 48px; height:48px; display:flex; align-items:center; justify-content:center; }
        .ipic img { max-width:48px; max-height:48px; object-fit:contain; border-radius:6px; }
        .small-emoji { font-size:30px; }
        .iname { flex:1; font-size:15px; min-width:0; }
        .icount { display:flex; align-items:center; gap:4px; flex:0 0 auto; }
        .icount button { flex:0 0 40px; padding:8px 0; font-size:20px; }
        .icount input { width:58px; margin:0; text-align:center; padding:8px 4px; }
        .icount .ok-btn { color:#43a047; font-weight:700; } .icount .undo { color: var(--secondary-text-color); }
        .big.mv { background: #6d4c41; border:none; }
        .mvrow { display:flex; align-items:center; gap:10px; padding:10px; margin:6px 0; border-radius:12px; cursor:pointer;
          background: var(--card-background-color); box-shadow: var(--ha-card-box-shadow, 0 1px 3px rgba(0,0,0,.2)); }
        .mvrow input { width:22px; height:22px; flex:0 0 22px; } .mvrow .iname { flex:1; }
        .invlist { text-align:left; max-width:420px; margin:8px auto; }
        .chip.on { background: var(--primary-color); color: var(--text-primary-color, #fff); border-color: transparent; }
        .grid { display:grid; grid-template-columns: repeat(auto-fill, minmax(104px, 1fr)); gap:10px; }
        .tile { display:flex; flex-direction:column; align-items:stretch; padding:8px; border-radius:14px; text-align:left;
          background: var(--card-background-color); box-shadow: var(--ha-card-box-shadow, 0 1px 3px rgba(0,0,0,.2)); }
        .pic { height:78px; display:flex; align-items:center; justify-content:center; }
        .pic img { max-width:100%; max-height:78px; object-fit:contain; border-radius:8px; }
        .emoji { font-size:44px; } .big-emoji { font-size:90px; }
        .tname { font-size:13px; line-height:1.25; margin-top:6px; height:2.5em; overflow:hidden; }
        .tmeta { font-size:12px; color: var(--secondary-text-color); margin-top:2px; }
        .tmeta span { display:block; }
        .sheet-bg { position:fixed; inset:0; background: rgba(0,0,0,.45); z-index:10; display:flex; align-items:flex-end; justify-content:center; }
        .sheet { background: var(--card-background-color); width:100%; max-width:560px; border-radius:18px 18px 0 0;
          padding:16px; max-height:88vh; overflow:auto; }
        .dpic { text-align:center; } .dpic img { max-height:180px; max-width:100%; object-fit:contain; }
        .sheet .acts > * { flex:1 1 45%; }
        .locsel { flex:1 1 100% !important; }
        .fav { display:flex; gap:6px; } .fav .link { text-align:left; } .fav .x { flex:0 0 44px; }
        ul, ol { padding-left:22px; margin:4px 0; } li { margin:3px 0; }
        .check { color: var(--primary-text-color); font-size:15px; } .check input { width:auto; margin-right:6px; }
        .scanswitch { display:flex; align-items:center; justify-content:space-between; width:100%; margin-bottom:4px; font-size:17px; }
        .scanswitch.on { background:#ef6c00; color:#fff; border-color:transparent; font-weight:600; }
        .scanswitch .sw { flex:0 0 44px; height:24px; border-radius:12px; background: var(--divider-color); position:relative; }
        .scanswitch .sw span { position:absolute; top:3px; left:3px; width:18px; height:18px; border-radius:50%; background:#fff; transition:left .2s; }
        .scanswitch.on .sw { background: rgba(255,255,255,.45); } .scanswitch.on .sw span { left:23px; }
        .scanbtns { display:flex; gap:8px; margin-bottom:10px; }
        .scanbtn { flex:1; padding:14px 6px; font-size:16px; border:none; border-radius:12px; cursor:pointer;
          background: var(--primary-color); color: var(--text-primary-color, #fff); }
        .scanbtn.add { background: #43a047; }
        .modes { display:flex; gap:8px; margin:8px 0; }
        .modes button { flex:1; padding:10px; border-radius:10px; border:2px solid var(--divider-color);
          background: var(--card-background-color); color: var(--primary-text-color); font-size:15px; }
        .modes button.on { border-color: var(--primary-color); font-weight:600; }
        #videoslot video { width:100%; max-height:42vh; object-fit:cover; border-radius:12px; background:#000; }
        .scanlog { list-style:none; padding:0; margin:8px 0 0; font-size:15px; }
        .scanlog li { display:flex; align-items:center; gap:8px; min-height:44px; padding:4px 0; border-bottom:1px solid var(--divider-color); }
        .scanlog li span:first-child { flex:1; min-width:0; }
        .scanlog li.undone span:first-child { text-decoration:line-through; opacity:.6; }
        .scanlog button { flex:0 0 auto; font-size:14px; padding:9px 12px; }
        .scanflash { margin:8px 0; padding:14px; border-radius:12px; background:#2e7d32; color:#fff; font-size:17px; font-weight:600; text-align:center; }
        .scanflash.bad { background:#c62828; }
        .manual { display:flex; gap:8px; } .manual input { flex:1; } .manual button { flex:0 0 auto; }
        .toast { position:fixed; left:50%; bottom:20px; transform:translateX(-50%); z-index:20; max-width:90%;
          background: var(--primary-text-color); color: var(--primary-background-color); padding:12px 18px; border-radius:12px; font-size:15px; }
        .spinner { width:42px; height:42px; margin:20px auto; border-radius:50%;
          border:4px solid var(--divider-color); border-top-color: var(--primary-color); animation: spin 1s linear infinite; }
        @keyframes spin { to { transform: rotate(360deg); } }
      </style>
      ${this.embedded ? "" : '<div class="toolbar"><ha-menu-button></ha-menu-button><span>Speisekammer</span></div>'}
      <div class="tabs">${tabBtn("pantry", "🧺 Vorrat")}${tabBtn("cook", "🍳 Kochen")}${tabBtn("capture", "📷 Erfassen")}</div>
      <div class="content">${body}</div>
      ${this.tab === "pantry" ? this.detailHtml() : ""}
      ${this.scanner ? this.scanHtml() : ""}
      ${this.toastText ? `<div class="toast">${esc(this.toastText)}</div>` : ""}`;
    this.bind();
  }

  bind() {
    const root = this.shadowRoot;
    const menu = root.querySelector("ha-menu-button");
    if (menu) {
      menu.hass = this._hass;
      menu.narrow = this._narrow;
    }
    root.querySelectorAll("[data-tab]").forEach((b) => b.addEventListener("click", () => this.openTab(b.dataset.tab)));
    // pantry
    const search = root.querySelector("#search");
    if (search) {
      search.addEventListener("input", () => {
        this.search = search.value;
        root.querySelector("#list").innerHTML = this.listHtml();
        this.bindTiles();
      });
    }
    root.querySelectorAll("[data-loc]").forEach((b) =>
      b.addEventListener("click", () => {
        this.loc = b.dataset.loc;
        this.render();
      })
    );
    this.bindTiles();
    root.querySelector("#sheetbg")?.addEventListener("click", (e) => {
      if (e.target.id === "sheetbg") {
        this.detail = null;
        this.render();
      }
    });
    root.querySelector("#close")?.addEventListener("click", () => {
      this.detail = null;
      this.render();
    });
    root.querySelectorAll("[data-act]").forEach((b) => b.addEventListener("click", () => this.productAction(b.dataset.act)));
    root.querySelectorAll("[data-scan]").forEach((b) => b.addEventListener("click", () => this.openScanner(b.dataset.scan)));
    this.bindScanner();
    this.bindInv();
    this.bindMv();
    root.querySelector("#pmove")?.addEventListener("change", (e) => this.productAction("move", Number(e.target.value)));
    root.querySelector("#ppic")?.addEventListener("change", (e) => this.productPhoto(e));
    // cook
    root.querySelector("#suggest")?.addEventListener("click", () => this.suggest(false));
    root.querySelectorAll("[data-r]").forEach((b) =>
      b.addEventListener("click", () => {
        const r = b.dataset.r;
        if (r === "another") this.suggest(true);
        else if (r === "nocook") {
          this.cooked = null;
          this.render();
        } else if (r === "cartall") {
          this.recipeAction("cart");
        } else this.recipeAction(r);
      })
    );
    root.querySelectorAll("[data-fav]").forEach((b) => b.addEventListener("click", () => this.favorite(b.dataset.fav, false)));
    root.querySelectorAll("[data-del]").forEach((b) => b.addEventListener("click", () => this.favorite(b.dataset.del, true)));
    // capture
    root.querySelectorAll("input.photo").forEach((el) => el.addEventListener("change", (e) => this.onPhoto(e)));
    root.querySelector("#scanswitch")?.addEventListener("click", () =>
      this._hass.callService("input_boolean", "toggle", { entity_id: this.config.scanner_entity })
    );
    root.querySelector("#again")?.addEventListener("click", () => this.reset());
    root.querySelector("#book")?.addEventListener("click", () => this.book());
    root.querySelector("#discard")?.addEventListener("click", () => this.discard());
    root.querySelectorAll("select.product").forEach((sel) =>
      sel.addEventListener("change", () => {
        const row = sel.closest(".row");
        row.classList.toggle("skipped", sel.value === "skip");
        row.querySelector("input.name").hidden = sel.value !== "new";
      })
    );
  }

  bindTiles() {
    this.shadowRoot.querySelectorAll(".tile").forEach((t) =>
      t.addEventListener("click", () => {
        this.detail = this.stock.products.find(
          (p) => p.id === Number(t.dataset.id) && String(p.location_id) === t.dataset.l
        ) || null;
        this.render();
      })
    );
    this.loadPictures();
  }
}

if (!customElements.get("picnic-grocy-receipt")) {
  customElements.define("picnic-grocy-receipt", PicnicGrocyReceipt);
}

// The same screen as a dashboard card: type: custom:speisekammer-card (optional tab: vorrat | kochen | erfassen,
// optional scanner_entity: input_boolean that switches a fixed barcode scanner to "add" – shown as a switch under Erfassen)
class SpeisekammerCard extends PicnicGrocyReceipt {
  constructor() {
    super();
    this.embedded = true;
  }

  setConfig(config) {
    this.config = config || {};
    this.tab = TABS[this.config.tab] || "pantry";
  }

  getCardSize() {
    return 12;
  }

  getGridOptions() {
    return { columns: "full", rows: "auto" };
  }

  static getStubConfig() {
    return { tab: "vorrat" };
  }
}

if (!customElements.get("speisekammer-card")) {
  customElements.define("speisekammer-card", SpeisekammerCard);
  window.customCards = window.customCards || [];
  window.customCards.push({
    type: "speisekammer-card",
    name: "Speisekammer",
    description: "Vorrat mit Bildern, Kochideen und Erfassen – wie die Seite Speisekammer.",
  });
}
