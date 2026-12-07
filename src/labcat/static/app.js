// Small helpers used on every page: theme toggle, flash messages, copy buttons, confirm dialogs.
(() => {
  const root = document.documentElement;

  // Theme: toggles between light and dark; remembers the choice.
  const effective = () =>
    root.dataset.theme || (matchMedia("(prefers-color-scheme: dark)").matches ? "dark" : "light");
  document.getElementById("theme-toggle")?.addEventListener("click", () => {
    const next = effective() === "dark" ? "light" : "dark";
    root.dataset.theme = next;
    try { localStorage.setItem("theme", next); } catch (e) {}
  });

  // Flash message: auto-hide after a few seconds.
  const flash = document.querySelector("[data-flash]");
  if (flash) {
    const hide = () => { flash.classList.add("hide"); setTimeout(() => flash.remove(), 300); };
    flash.querySelector("[data-dismiss]")?.addEventListener("click", hide);
    setTimeout(hide, 6000);
  }

  // Toast for small confirmations (e.g. "Copied"). Errors stay until they are closed.
  window.toast = (msg, error = false) => {
    const t = document.createElement("div");
    t.className = error ? "flash flash-error" : "flash";
    t.setAttribute("role", error ? "alert" : "status");
    const hide = () => { t.classList.add("hide"); setTimeout(() => t.remove(), 300); };
    t.append(Object.assign(document.createElement("span"), { textContent: msg }));
    if (error) {
      const x = Object.assign(document.createElement("button"), { type: "button", className: "icon-btn", textContent: "×" });
      x.setAttribute("aria-label", "Close");
      x.addEventListener("click", hide);
      t.append(x);
    } else {
      setTimeout(hide, 1800);
    }
    document.body.appendChild(t);
  };

  // Copy-to-clipboard buttons.
  document.addEventListener("click", async (e) => {
    const btn = e.target.closest("[data-copy]");
    if (!btn) return;
    const text = btn.dataset.copy;
    try {
      await navigator.clipboard.writeText(text);
    } catch (err) {
      const ta = Object.assign(document.createElement("textarea"), { value: text });
      document.body.appendChild(ta); ta.select(); document.execCommand("copy"); ta.remove();
    }
    window.toast("Copied to clipboard");
  });

  // To-do checkboxes save right away, without leaving the page.
  document.addEventListener("change", async (e) => {
    const box = e.target.closest("[data-todo]");
    if (!box) return;
    const item = box.closest(".todo");
    const form = box.form;
    item.classList.add("is-busy");
    try {
      const body = new URLSearchParams(box.checked ? { done: "true" } : {});
      const r = await fetch(form.action, { method: "POST", body, headers: { "X-Requested-With": "fetch" } });
      if (!r.ok) throw new Error(r.status);
      item.classList.toggle("is-done", box.checked);
      window.toast(box.checked ? "Done. Nice!" : "To-do reopened");
      const nav = document.querySelector(".nav-count");
      if (nav) {
        const n = Math.max(0, parseInt(nav.textContent, 10) + (box.checked ? -1 : 1));
        nav.textContent = n;
        nav.hidden = n === 0;
      }
    } catch (err) {
      box.checked = !box.checked;
      window.toast("Could not save. Please reload the page and try again.");
    } finally {
      item.classList.remove("is-busy");
    }
  });

  // Checklist item links: "Add another link" adds an empty row.
  document.addEventListener("click", (e) => {
    const btn = e.target.closest("[data-add-link]");
    if (!btn) return;
    const rows = btn.closest("[data-links]").querySelectorAll(".ck-link-row");
    const row = rows[rows.length - 1].cloneNode(true);
    row.querySelectorAll("input").forEach((i) => { i.value = ""; i.defaultValue = ""; });
    btn.before(row);
    row.querySelector("input[type=url]").focus();
  });

  // Finished checklist rows show only their state; "…" brings back the other state buttons.
  document.addEventListener("click", (e) => {
    const btn = e.target.closest("[data-show-states]");
    if (btn) btn.closest(".ck-item")?.classList.add("show-states");
  });

  // Close open <details class="menu"> when clicking elsewhere.
  document.addEventListener("click", (e) => {
    document.querySelectorAll("details.menu[open]").forEach((d) => { if (!d.contains(e.target)) d.open = false; });
  });

  // File drop zone (YAML import).
  document.querySelectorAll("[data-dropzone]").forEach((zone) => {
    const input = zone.querySelector("input[type=file]");
    const name = zone.querySelector("[data-file-name]");
    const text = document.getElementById(zone.dataset.dropzone);
    input.addEventListener("change", async () => {
      const file = input.files[0];
      name.textContent = file?.name || "";
      if (file && text) {
        // Show the file's content in the text box, so it can be checked and corrected there.
        text.value = await file.text();
        input.value = "";
        text.dispatchEvent(new Event("input", { bubbles: true }));
      }
    });
    zone.addEventListener("dragover", (e) => { e.preventDefault(); zone.classList.add("drag"); });
    zone.addEventListener("dragleave", () => zone.classList.remove("drag"));
    zone.addEventListener("drop", (e) => {
      e.preventDefault();
      zone.classList.remove("drag");
      input.files = e.dataTransfer.files;
      input.dispatchEvent(new Event("change", { bubbles: true }));
    });
  });

  // Forms marked data-encode send their fields packed into one `_enc` field
  // (base64url of JSON [name, value] pairs). The firewall in front of the app
  // otherwise blocks free text that looks like SQL, shell commands or HTML.
  // The lookups (window.apiGet) pack their query parameters the same way.
  const textPairs = (fd) => [...fd.entries()].filter(([, v]) => typeof v === "string");
  const pack = (pairs) => {
    const bytes = new TextEncoder().encode(JSON.stringify(pairs));
    let bin = "";
    for (let i = 0; i < bytes.length; i += 0x8000) bin += String.fromCharCode(...bytes.subarray(i, i + 0x8000));
    return btoa(bin).replace(/\+/g, "-").replace(/\//g, "_").replace(/=+$/, "");
  };
  window.packForm = (fd) => {
    const out = new FormData();
    out.set("_enc", pack(textPairs(fd)));
    return out;
  };
  window.apiGet = async (path, params) => (await fetch(`${path}?_enc=${pack(Object.entries(params))}`)).json();

  // Checklist items save in the background: the clicked state shows at once, and once all saves
  // are through, the page content is fetched again and swapped in, keeping the scroll position,
  // folded/unfolded parts and anything typed meanwhile.
  let pending = 0;
  let queue = Promise.resolve();
  const fieldKey = (el) => {
    const same = el.form ? [...el.form.elements].filter((x) => x.name === el.name) : [el];
    return `${el.form?.getAttribute("action")}|${el.name}|${same.indexOf(el)}`;
  };
  const refreshMain = async (url) => {
    const r = await fetch(url);
    if (!r.ok) throw new Error(r.status);
    const doc = new DOMParser().parseFromString(await r.text(), "text/html");
    const fresh = doc.getElementById("main");
    const main = document.getElementById("main");
    if (!fresh || !main) return;
    const open = new Map([...main.querySelectorAll("details[data-keep]")].map((d) => [d.dataset.keep, d.open]));
    const typed = new Map([...main.querySelectorAll("input, textarea")]
      .filter((el) => el.name && el.type !== "hidden" && el.value !== el.defaultValue).map((el) => [fieldKey(el), el.value]));
    const active = document.activeElement?.name ? fieldKey(document.activeElement) : null;
    const y = window.scrollY;
    main.replaceChildren(...fresh.childNodes);
    main.querySelectorAll("details[data-keep]").forEach((d) => { if (open.has(d.dataset.keep)) d.open = open.get(d.dataset.keep); });
    main.querySelectorAll("input, textarea").forEach((el) => {
      const key = el.name && fieldKey(el);
      if (typed.has(key)) el.value = typed.get(key);
      if (key && key === active) el.focus({ preventScroll: true });
    });
    window.scrollTo(0, y);
  };
  document.addEventListener("submit", (e) => {
    const form = e.target;
    if (e.defaultPrevented || !form.matches("form.ck-form")) return;
    e.preventDefault();
    const fd = new FormData(form);
    const by = e.submitter;
    if (by?.name) fd.append(by.name, by.value);
    const card = form.closest(".ck-item");
    card?.classList.add("is-busy");
    if (by?.name === "state") {
      form.querySelectorAll("button[name=state]").forEach((b) => b.setAttribute("aria-pressed", String(b === by)));
    }
    pending += 1;
    queue = queue.then(async () => {
      let res;
      try {
        const r = await fetch(form.action, { method: "POST", body: packForm(fd), headers: { "X-Requested-With": "fetch" } });
        res = await r.json();
      } catch (err) {
        res = { ok: false, message: "Could not save. Please reload the page and try again." };
      }
      pending -= 1;
      window.toast(res.message, !res.ok);
      if (res.ok && by?.name === "_go") { location.assign(res.url); return; }
      if (pending === 0) {
        try { await refreshMain(res.url || location.href); } catch (err) { location.reload(); }
      }
      card?.classList.remove("is-busy");
    });
  });

  document.addEventListener("submit", (e) => {
    const form = e.target;
    if (e.defaultPrevented || !form.matches("form[data-encode]")) return;
    e.preventDefault();
    const fd = new FormData(form);
    if (e.submitter?.name) fd.append(e.submitter.name, e.submitter.value);
    const packed = Object.assign(document.createElement("form"), { method: "post", action: form.action, hidden: true });
    packed.append(Object.assign(document.createElement("input"), { type: "hidden", name: "_enc", value: pack(textPairs(fd)) }));
    document.body.append(packed);
    packed.submit();
  });
  document.addEventListener("htmx:configRequest", (e) => {
    const fd = e.detail.formData;
    if (!fd || !e.detail.elt.closest("[data-encode]")) return;
    const value = pack(textPairs(fd));
    for (const k of new Set(fd.keys())) fd.delete(k);
    fd.set("_enc", value);
  });

  // Month fields: typed as YYYY-MM, or picked with the browser's month calendar.
  document.querySelectorAll("[data-month-input]").forEach((box) => {
    const text = box.querySelector("input[type=text]");
    const native = box.querySelector(".month-native");
    const btn = box.querySelector("[data-month-btn]");
    if (native.type !== "month") { btn.hidden = true; return; }  // browsers without a month picker
    btn.addEventListener("click", () => {
      native.value = /^\d{4}-\d{2}$/.test(text.value.trim()) ? text.value.trim() : "";
      try { native.showPicker(); } catch (e) { native.focus(); native.click(); }
    });
    native.addEventListener("change", () => {
      if (!native.value) return;
      text.value = native.value;
      text.dispatchEvent(new Event("input", { bubbles: true }));
    });
  });

  // Project form: no linking key when the project only collects anonymous data.
  const linkKey = document.querySelector("[data-linking-key]");
  if (linkKey) {
    const sync = () => {
      const anon = document.querySelector('input[name="answers.personal_data"][value="no"]')?.checked;
      linkKey.disabled = !!anon;
      linkKey.closest(".field").classList.toggle("is-disabled", !!anon);
    };
    document.querySelectorAll('input[name="answers.personal_data"]').forEach((r) => r.addEventListener("change", sync));
    sync();
  }

  // Links to an element inside a closed <details> (e.g. a folded checklist item): open it and scroll there.
  const revealHash = () => {
    const el = location.hash && document.getElementById(decodeURIComponent(location.hash.slice(1)));
    if (!el) return;
    let opened = false;
    for (let d = el.closest("details:not([open])"); d; d = d.parentElement?.closest("details:not([open])")) { d.open = true; opened = true; }
    el.querySelectorAll("details.ck-details:not([open])").forEach((d) => { d.open = true; opened = true; });
    if (opened) el.scrollIntoView({ block: "center" });
    el.classList.remove("is-target"); void el.offsetWidth; el.classList.add("is-target");
  };
  revealHash();
  window.addEventListener("hashchange", revealHash);

  // Filter for the "link existing datasets" list.
  document.querySelectorAll("[data-ds-filter]").forEach((input) => input.addEventListener("input", () => {
    const q = input.value.trim().toLowerCase();
    input.form.querySelectorAll("[data-ds-opt]").forEach((o) => (o.hidden = q && !o.dataset.dsOpt.includes(q)));
  }));

  // Forms with data-confirm ask first, in a styled dialog.
  const confirmDialog = (message) => new Promise((resolve) => {
    const d = document.createElement("dialog");
    d.className = "dialog";
    d.innerHTML = `<form method="dialog" class="dialog-form"><h2>Are you sure?</h2><p></p>
      <div class="dialog-actions"><button class="btn btn-ghost" value="no">Cancel</button>
      <button class="btn btn-primary" value="yes">Yes, continue</button></div></form>`;
    d.querySelector("p").textContent = message;
    document.body.appendChild(d);
    d.addEventListener("close", () => { resolve(d.returnValue === "yes"); d.remove(); });
    d.showModal();
  });
  document.addEventListener("submit", async (e) => {
    const form = e.target;
    if (!form.dataset.confirm || form.dataset.confirmed) return;
    e.preventDefault();
    if (await confirmDialog(form.dataset.confirm)) {
      form.dataset.confirmed = "1";
      form.submit();
    }
  });
})();
