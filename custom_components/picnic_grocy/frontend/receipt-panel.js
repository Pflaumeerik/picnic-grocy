// Kassenbon-Panel: Foto → KI liest den Bon → kontrollieren → in Grocy einbuchen.
// Plain web component, no build step. Uses the logged-in HA user (hass.fetchWithAuth).

const API = "/api/picnic_grocy";
const MAX_SIDE = 2000;

const esc = (s) =>
  String(s ?? "").replace(/[&<>"']/g, (c) => ({ "&": "&amp;", "<": "&lt;", ">": "&gt;", '"': "&quot;", "'": "&#39;" })[c]);
const euro = (v) => (v == null || v === "" ? "" : Number(v).toFixed(2).replace(".", ","));

async function shrink(file) {
  // Phones take 10+ MB photos; 2000 px JPEG is plenty for a receipt.
  const url = URL.createObjectURL(file);
  try {
    const img = await new Promise((ok, fail) => {
      const i = new Image();
      i.onload = () => ok(i);
      i.onerror = fail;
      i.src = url;
    });
    const scale = Math.min(1, MAX_SIDE / Math.max(img.naturalWidth, img.naturalHeight));
    const canvas = document.createElement("canvas");
    canvas.width = Math.round(img.naturalWidth * scale);
    canvas.height = Math.round(img.naturalHeight * scale);
    canvas.getContext("2d").drawImage(img, 0, 0, canvas.width, canvas.height);
    return await new Promise((ok) => canvas.toBlob(ok, "image/jpeg", 0.85));
  } catch (e) {
    return file; // unknown format: send as is
  } finally {
    URL.revokeObjectURL(url);
  }
}

class PicnicGrocyReceipt extends HTMLElement {
  constructor() {
    super();
    this.attachShadow({ mode: "open" });
    this.state = "start"; // start | reading | review | booking | done | error
    this.receipt = null;
    this.result = null;
    this.message = "";
  }

  set hass(hass) {
    const first = !this._hass;
    this._hass = hass;
    if (first) this.render();
    const menu = this.shadowRoot.querySelector("ha-menu-button");
    if (menu) menu.hass = hass;
  }

  set narrow(narrow) {
    this._narrow = narrow;
    const menu = this.shadowRoot.querySelector("ha-menu-button");
    if (menu) menu.narrow = narrow;
  }

  async api(path, options = {}) {
    const resp = await this._hass.fetchWithAuth(API + path, options);
    let data = {};
    try {
      data = await resp.json();
    } catch (e) {
      /* empty */
    }
    if (!resp.ok) throw new Error(data.message || `Fehler ${resp.status}`);
    return data;
  }

  async onPhoto(ev) {
    const file = ev.target.files && ev.target.files[0];
    ev.target.value = "";
    if (!file) return;
    this.state = "reading";
    this.render();
    try {
      const blob = await shrink(file);
      const form = new FormData();
      form.append("image", blob, "bon.jpg");
      this.receipt = await this.api("/receipt", { method: "POST", body: form });
      this.receipt.items.forEach((it) => {
        it.choice = it.skip ? "skip" : it.product_id ? String(it.product_id) : "new";
      });
      this.state = "review";
    } catch (e) {
      this.state = "error";
      this.message = e.message;
    }
    this.render();
  }

  collect() {
    const root = this.shadowRoot;
    const r = this.receipt;
    r.store = root.querySelector("#store").value.trim();
    r.date = root.querySelector("#date").value;
    r.items.forEach((it, i) => {
      it.choice = root.querySelector(`#p${i}`).value;
      it.amount = parseInt(root.querySelector(`#a${i}`).value, 10) || 1;
      it.name = root.querySelector(`#n${i}`).value.trim() || it.name;
      const price = root.querySelector(`#e${i}`).value.replace(",", ".");
      it.unit_price = price === "" ? null : Number(price);
    });
  }

  async book() {
    this.collect();
    const r = this.receipt;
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
        method: "POST",
        headers: { "Content-Type": "application/json" },
        body: JSON.stringify({ store: r.store, date: r.date, items }),
      });
      this.state = "done";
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
    this.message = "";
    this.render();
  }

  rowHtml(it, i, products) {
    const opts = [
      `<option value="new" ${it.choice === "new" ? "selected" : ""}>➕ Neues Produkt anlegen</option>`,
      `<option value="skip" ${it.choice === "skip" ? "selected" : ""}>✖ Nicht einbuchen</option>`,
      ...products.map(
        (p) => `<option value="${p.id}" ${String(p.id) === it.choice ? "selected" : ""}>${esc(p.name)}</option>`
      ),
    ].join("");
    return `
      <div class="row ${it.choice === "skip" ? "skipped" : ""}" data-i="${i}">
        <div class="text">${esc(it.text || it.name)}</div>
        <select id="p${i}" class="product">${opts}</select>
        <div class="line">
          <input id="n${i}" class="name" value="${esc(it.name)}" placeholder="Name für neues Produkt"
            ${it.choice === "new" ? "" : "hidden"}>
        </div>
        <div class="line">
          <label>Menge <input id="a${i}" type="number" min="1" max="99" inputmode="numeric" value="${it.amount}"></label>
          <label>€/Stück <input id="e${i}" inputmode="decimal" value="${euro(it.unit_price)}"></label>
        </div>
      </div>`;
  }

  render() {
    if (!this._hass) return;
    const s = this.state;
    let body = "";
    if (s === "start") {
      body = `
        <div class="center">
          <p>Fotografiere den Kassenbon möglichst gerade und vollständig.</p>
          <label class="big">📷 Bon fotografieren
            <input id="cam" type="file" accept="image/*" capture="environment" hidden>
          </label>
          <label class="small">oder Foto aus der Galerie wählen
            <input id="gal" type="file" accept="image/*" hidden>
          </label>
        </div>`;
    } else if (s === "reading" || s === "booking") {
      body = `<div class="center"><div class="spinner"></div>
        <p>${s === "reading" ? "Bon wird gelesen … das dauert ein paar Sekunden." : "Wird eingebucht …"}</p></div>`;
    } else if (s === "error") {
      body = `<div class="center"><p class="err">⚠️ ${esc(this.message)}</p>
        <button id="again" class="primary">Nochmal</button></div>`;
    } else if (s === "done") {
      const r = this.result;
      const n = r.booked.reduce((sum, b) => sum + b.amount, 0);
      body = `<div class="center">
        <p class="ok">✅ ${n} Artikel eingebucht${r.created.length ? `, ${r.created.length} neu angelegt` : ""}.</p>
        ${r.failed.length ? `<p class="err">Nicht geklappt: ${r.failed.map((f) => esc(f.name)).join(", ")}</p>` : ""}
        <button id="again" class="primary">Nächster Bon</button></div>`;
    } else if (s === "review") {
      const r = this.receipt;
      const sum = r.items.filter((it) => !it.skip).reduce((t, it) => t + (it.unit_price || 0) * it.amount, 0);
      body = `
        <div class="head">
          <label>Geschäft <input id="store" value="${esc(r.store || "")}"></label>
          <label>Datum <input id="date" type="date" value="${esc(r.date || new Date().toISOString().slice(0, 10))}"></label>
        </div>
        <p class="hint">${r.items.length} Zeilen gelesen${r.total ? ` · Bon-Summe ${euro(r.total)} €, erkannt ${euro(sum)} €` : ""}.
          Prüfe vor allem die Zuordnung.</p>
        ${r.items.map((it, i) => this.rowHtml(it, i, r.products)).join("")}
        <div class="actions">
          <button id="discard">Verwerfen</button>
          <button id="book" class="primary">Einbuchen</button>
        </div>`;
    }

    this.shadowRoot.innerHTML = `
      <style>
        :host { display:block; background: var(--primary-background-color); min-height:100vh;
          color: var(--primary-text-color); font-family: var(--paper-font-body1_-_font-family, Roboto, sans-serif); }
        .toolbar { display:flex; align-items:center; height:56px; padding:0 4px; gap:4px;
          background: var(--app-header-background-color, var(--primary-color)); color: var(--app-header-text-color, #fff);
          font-size:20px; }
        .content { max-width:640px; margin:0 auto; padding:16px; }
        .center { text-align:center; padding:32px 8px; }
        .big { display:block; margin:24px auto 12px; padding:22px; border-radius:16px; font-size:22px; cursor:pointer;
          background: var(--primary-color); color: var(--text-primary-color, #fff); }
        .small { display:inline-block; color: var(--primary-color); cursor:pointer; padding:8px; }
        .head { display:flex; gap:12px; flex-wrap:wrap; }
        .head label { flex:1 1 140px; }
        label { font-size:13px; color: var(--secondary-text-color); }
        input, select { width:100%; box-sizing:border-box; font-size:16px; padding:8px; margin-top:4px;
          border:1px solid var(--divider-color); border-radius:8px;
          background: var(--card-background-color); color: var(--primary-text-color); }
        .row { background: var(--card-background-color); border-radius:12px; padding:12px; margin:10px 0;
          box-shadow: var(--ha-card-box-shadow, 0 1px 3px rgba(0,0,0,.2)); }
        .row.skipped { opacity:.45; }
        .text { font-family: monospace; font-size:13px; color: var(--secondary-text-color); margin-bottom:6px; }
        .line { display:flex; gap:10px; }
        .line label { flex:1; }
        .hint { color: var(--secondary-text-color); font-size:14px; }
        .actions { display:flex; gap:12px; position:sticky; bottom:0; padding:12px 0;
          background: var(--primary-background-color); }
        button { flex:1; font-size:17px; padding:14px; border-radius:12px; border:1px solid var(--divider-color);
          background: var(--card-background-color); color: var(--primary-text-color); cursor:pointer; }
        button.primary { background: var(--primary-color); color: var(--text-primary-color, #fff); border:none; }
        .err { color: var(--error-color, #c00); } .ok { font-size:18px; }
        .spinner { width:42px; height:42px; margin:24px auto; border-radius:50%;
          border:4px solid var(--divider-color); border-top-color: var(--primary-color); animation: spin 1s linear infinite; }
        @keyframes spin { to { transform: rotate(360deg); } }
      </style>
      <div class="toolbar"><ha-menu-button></ha-menu-button><span>Kassenbon</span></div>
      <div class="content">${body}</div>`;

    const root = this.shadowRoot;
    const menu = root.querySelector("ha-menu-button");
    if (menu) {
      menu.hass = this._hass;
      menu.narrow = this._narrow;
    }
    root.querySelectorAll("#cam, #gal").forEach((el) => el.addEventListener("change", (e) => this.onPhoto(e)));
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
}

customElements.define("picnic-grocy-receipt", PicnicGrocyReceipt);
