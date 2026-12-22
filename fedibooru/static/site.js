// Everything works without this. It suggests tags, shows pictures before they're uploaded and sends several, and lets the arrow keys turn pages.
"use strict";

function suggestTags(field) {
  const list = document.createElement("ul");
  list.className = "suggestions";
  list.id = "tags-" + Math.random().toString(36).slice(2);
  list.setAttribute("role", "listbox");
  list.hidden = true;
  const holder = document.createElement("span");
  holder.className = "holder";
  if (field.dataset.tags === "list") {
    field.before(holder);
    holder.append(field);
    Object.assign(field.style, { display: "block", width: "100%" });
  }
  field.after(list);
  field.setAttribute("role", "combobox");
  field.setAttribute("aria-autocomplete", "list");
  field.setAttribute("aria-controls", list.id);
  field.setAttribute("aria-expanded", "false");
  let timer, asked = 0, chosen = -1;

  // The tag being typed: where it starts, its text, and the - or ~ or artist: before it.
  function word() {
    const start = field.value.slice(0, field.selectionStart).search(/\S*$/);
    const text = field.value.slice(start, field.selectionStart);
    const before = text.match(/^[-~]?((artist|character|series|general|meta):)?/)[0];
    return { start: start + before.length, text: text.slice(before.length) };
  }
  function close() {
    list.hidden = true;
    chosen = -1;
    field.setAttribute("aria-expanded", "false");
    field.removeAttribute("aria-activedescendant");
  }
  function mark(n) {
    chosen = (n + list.children.length) % list.children.length;
    [...list.children].forEach((li, i) => li.setAttribute("aria-selected", i === chosen));
    field.setAttribute("aria-activedescendant", list.children[chosen].id);
  }
  function take(li) {
    const { start } = word(), rest = field.value.slice(field.selectionStart).replace(/^\S*\s?/, "");
    const head = field.value.slice(0, start) + li.dataset.name + " ";
    field.value = head + rest;
    field.setSelectionRange(head.length, head.length);
    close();
    field.focus();
  }
  async function ask() {
    const { text } = word(), mine = ++asked;
    if (text.length < 2 || text.includes(":")) return close();
    let found = [];
    try {
      const answer = await fetch("/api/tags?" + new URLSearchParams({ q: text, booru: field.dataset.booru || "" }));
      if (answer.ok) found = await answer.json();
    } catch { /* no suggestions, then */ }
    if (mine !== asked) return;
    if (!found.length || document.activeElement !== field) return close();
    list.replaceChildren(...found.map((tag, i) => {
      const li = document.createElement("li"), name = document.createElement("span"), count = document.createElement("span");
      li.id = `${list.id}-${i}`;
      li.setAttribute("role", "option");
      li.dataset.name = tag.name;
      name.className = "tag-" + tag.type;
      name.textContent = (tag.alias ? tag.alias.replaceAll("_", " ") + " → " : "") + tag.name.replaceAll("_", " ");
      count.className = "n";
      count.textContent = tag.count;
      li.append(name, count);
      li.addEventListener("mousedown", (e) => { e.preventDefault(); take(li); });
      return li;
    }));
    chosen = -1;
    list.style.top = field.offsetTop + field.offsetHeight + "px";
    list.style.left = field.offsetLeft + "px";
    list.hidden = false;
    field.setAttribute("aria-expanded", "true");
  }
  field.addEventListener("input", () => { clearTimeout(timer); timer = setTimeout(ask, 150); });
  field.addEventListener("blur", () => { asked++; close(); });
  field.addEventListener("keydown", (e) => {
    if (list.hidden) return;
    if (e.key === "ArrowDown") mark(chosen + 1);
    else if (e.key === "ArrowUp") mark(chosen < 0 ? -1 : chosen - 1);
    else if ((e.key === "Enter" || e.key === "Tab") && chosen >= 0) take(list.children[chosen]);
    else if (e.key === "Escape") close();
    else return;
    e.preventDefault();
  });
}
document.querySelectorAll("[data-tags]").forEach(suggestTags);

// 8, 9, 10 and 12 as 8-10,12.
function ranges(numbers) {
  const runs = [];
  for (const n of [...numbers].sort((a, b) => a - b)) {
    if (runs.length && runs.at(-1)[1] === n - 1) runs.at(-1)[1] = n;
    else runs.push([n, n]);
  }
  return runs.map(([a, b]) => (a === b ? `${a}` : `${a}-${b}`)).join(",");
}

// Uploads: pictures chosen, dropped anywhere on the page or pasted are shown first, then sent one at a time, so that
// each can be as big as the server takes and says for itself how it went.
function uploader(form) {
  const input = form.querySelector("input[type=file]"), list = form.querySelector(".chosen"), drop = form.querySelector(".drop");
  const button = form.querySelector("button:not([type])"), progress = form.querySelector("[data-progress]");
  const most = Number(form.dataset.most), kinds = input.accept.split(",");
  const usable = (file) => kinds.includes(file.type) || /\.(mp3|mp4|webm)$/i.test(file.name);
  // What shows a chosen file: the picture, the start of the video, or a music note for sound.
  function preview(file) {
    if (/^video\/|\.(mp4|webm)$/i.test(file.type || file.name)) {
      const video = document.createElement("video");
      Object.assign(video, { muted: true, preload: "metadata", src: URL.createObjectURL(file) });
      return video;
    }
    if (/^audio\/|\.mp3$/i.test(file.type || file.name)) {
      const tile = document.createElement("span");
      tile.className = "sound-tile";
      tile.textContent = "♪ MP3";
      return tile;
    }
    const img = document.createElement("img");
    img.alt = "";
    if (usable(file)) img.src = URL.createObjectURL(file);
    return img;
  }
  let chosen = [], finished = [], busy = false;
  input.required = false;

  const size = (n) => (n >= 1e6 ? (n / 1e6).toFixed(1) + " MB" : Math.ceil(n / 1e3) + " kB");
  function say(entry, text, bad) {
    entry.status.textContent = text;
    entry.item.classList.toggle("bad", !!bad);
  }
  function show() {
    const ready = chosen.filter((c) => !c.bad).length;
    list.hidden = !chosen.length && !finished.length;
    button.textContent = ready > 1 ? `Upload ${ready} pictures` : "Upload";
  }
  function forget(entry) {
    if (entry.img.src) URL.revokeObjectURL(entry.img.src);   // a picture's or a video's
    entry.item.remove();
    chosen = chosen.filter((c) => c !== entry);
    finished = finished.filter((c) => c !== entry);
  }
  function add(files) {
    if (busy) return;
    finished.forEach(forget);
    for (const file of files) {
      if (chosen.some((c) => c.file.name === file.name && c.file.size === file.size && c.file.lastModified === file.lastModified)) continue;
      const item = document.createElement("li"), img = preview(file), about = document.createElement("div");
      const name = document.createElement("span"), status = document.createElement("span"), more = document.createElement("input");
      const remove = document.createElement("button");
      const entry = { file, item, img, more, status, remove, bad: false };
      name.className = "name";
      name.textContent = `${file.name} · ${size(file.size)}`;
      status.className = "state";
      Object.assign(more, { type: "text", placeholder: "More tags for this one", autocapitalize: "off", spellcheck: false });
      more.setAttribute("aria-label", `More tags for ${file.name}`);
      Object.assign(more.dataset, { tags: "list", booru: form.dataset.booru });
      Object.assign(remove, { type: "button", className: "plain small", textContent: "Remove" });
      remove.setAttribute("aria-label", `Remove ${file.name}`);
      remove.addEventListener("click", () => { forget(entry); show(); });
      about.append(name, more, status);
      item.append(img, about, remove);
      list.append(item);
      suggestTags(more);
      chosen.push(entry);
      entry.bad = !usable(file) || file.size > most;
      if (!usable(file)) say(entry, "This isn't a picture, MP3, MP4 or WebM file.", true);
      else if (file.size > most) say(entry, `This is bigger than ${size(most)}.`, true);
      else check(entry);
    }
    show();
  }
  // Whether the booru has this file already, found by its fingerprint before it's sent, rather than refused after.
  async function check(entry) {
    if (!("local" in form.dataset) || !window.crypto?.subtle) return;
    try {
      const digest = await crypto.subtle.digest("SHA-256", await entry.file.arrayBuffer());
      const sha256 = [...new Uint8Array(digest)].map((b) => b.toString(16).padStart(2, "0")).join("");
      const got = await (await fetch("/api/seen?" + new URLSearchParams({ sha256, booru: form.dataset.booru }))).json();
      if (!chosen.includes(entry) || busy || !(got.path || got.held)) return;
      entry.bad = true;
      if (got.path) {
        const link = document.createElement("a");
        link.href = got.path;
        link.textContent = `post ${got.number}`;
        entry.status.replaceChildren("This is here already, as ", link, ". It won't be sent.");
        entry.item.classList.add("bad");
      } else say(entry, "This is here already, waiting for a moderator. It won't be sent.", true);
      show();
    } catch { /* the server checks again when it's sent */ }
  }

  input.addEventListener("change", () => { add(input.files); input.value = ""; });
  let depth = 0;
  const carriesFiles = (e) => [...(e.dataTransfer?.types || [])].includes("Files");
  document.addEventListener("dragenter", (e) => { if (carriesFiles(e)) { depth++; drop.classList.add("over"); } });
  document.addEventListener("dragleave", (e) => { if (carriesFiles(e) && --depth <= 0) { depth = 0; drop.classList.remove("over"); } });
  document.addEventListener("dragover", (e) => { if (carriesFiles(e)) e.preventDefault(); });
  document.addEventListener("drop", (e) => {
    if (!carriesFiles(e)) return;
    e.preventDefault();
    depth = 0;
    drop.classList.remove("over");
    add(e.dataTransfer.files);
  });
  document.addEventListener("paste", (e) => {
    const files = [...(e.clipboardData?.files || [])];
    if (files.length) { e.preventDefault(); add(files); }
  });

  async function send(entry, shared, alone) {
    const body = new FormData();
    for (const [key, value] of shared) body.append(key, value);
    body.append("picture", entry.file, entry.file.name);
    body.append("each", entry.more.value);
    if (alone) body.append("alone", "1");
    try {
      const answer = await fetch(location.href, { method: "POST", body, headers: { Accept: "application/json" } });
      const text = await answer.text();
      let got = {};
      try { got = JSON.parse(text); } catch { got = { problem: text.trim().slice(0, 300) }; }
      if (answer.ok && got.go) return got;
      return { problem: got.problem || got.detail || `The server answered ${answer.status}.`, stop: answer.status === 429 || answer.status === 403 };
    } catch {
      return { problem: "The connection broke. Try again.", stop: true };
    }
  }

  form.addEventListener("submit", async (e) => {
    e.preventDefault();
    if (busy || !form.reportValidity()) return;
    const ready = chosen.filter((c) => !c.bad);
    if (!ready.length) {
      input.setCustomValidity(chosen.length ? "None of these can be sent." : "Choose a picture first.");
      input.reportValidity();
      input.setCustomValidity("");
      return;
    }
    busy = true;
    button.disabled = true;
    const shared = new FormData(form);
    shared.delete("picture");
    const alone = ready.length === 1 && chosen.length === 1 && !finished.length;
    let added = 0, failed = 0;
    for (const [i, entry] of ready.entries()) {
      progress.textContent = `Sending ${i + 1} of ${ready.length}…`;
      say(entry, "Sending…");
      const got = await send(entry, shared, alone);
      if (got.go && alone) { location.href = got.go; return; }
      if (got.go) {
        added++;
        const link = document.createElement("a");
        link.href = got.go;
        link.textContent = got.number ? `Added as post ${got.number}` : "Sent";
        entry.status.replaceChildren(link, got.note ? ". " + got.note : "");
        entry.item.classList.add("done");
        Object.assign(entry, { go: got.go, number: got.number });
        entry.more.disabled = true;
        entry.remove.hidden = true;
        chosen = chosen.filter((c) => c !== entry);
        finished.push(entry);
      } else {
        failed++;
        say(entry, got.problem, true);
        if (got.stop) break;
      }
    }
    if (!failed) {                                          // on to what was added: a page of just those
      const numbers = finished.map((c) => c.number);
      location.href = finished.length === 1 || !numbers.every(Boolean) ? finished[0].go
        : location.pathname.replace(/upload$/, "posts/") + ranges(numbers);
      return;
    }
    const left = ready.length - added - failed;
    progress.textContent = [added && `${added} added.`, failed && `${failed} couldn't be.`, left && `${left} still to send.`]
      .filter(Boolean).join(" ");
    busy = false;
    button.disabled = false;
    show();
  });
}
document.querySelectorAll("form[data-upload]").forEach(uploader);

// Changing tags on several posts: while it's open, a click on a picture ticks it, and a shift-click ticks all from the last.
const bulk = document.querySelector("details.bulk");
if (bulk) {
  const picks = [...document.querySelectorAll(".grid .pick")], count = bulk.querySelector("[data-ticked]");
  const all = bulk.querySelector("[data-tick-all]");
  let last = null;
  const tally = () => {
    const n = picks.filter((p) => p.checked).length;
    count.textContent = n ? `(${n} ticked)` : "";
    all.textContent = n === picks.length ? "Untick all" : "Tick all on this page";
  };
  const tick = (pick, on, range) => {
    const to = picks.indexOf(pick), from = range && last !== null ? last : to;
    picks.slice(Math.min(from, to), Math.max(from, to) + 1).forEach((p) => { p.checked = on; });
    last = to;
    tally();
  };
  all.hidden = false;
  all.addEventListener("click", () => { const on = !picks.every((p) => p.checked); picks.forEach((p) => { p.checked = on; }); tally(); });
  picks.forEach((pick) => {
    pick.addEventListener("click", (e) => tick(pick, pick.checked, e.shiftKey));
    pick.nextElementSibling.addEventListener("click", (e) => {
      if (!bulk.open || e.ctrlKey || e.metaKey) return;
      e.preventDefault();
      tick(pick, !pick.checked, e.shiftKey);
    });
  });
  tally();
}

document.addEventListener("keydown", (e) => {
  if (e.ctrlKey || e.altKey || e.metaKey || e.shiftKey || e.target.closest("input, textarea, select, summary")) return;
  const way = { ArrowLeft: "prev", ArrowRight: "next" }[e.key];
  if (way) document.querySelector(`a[rel="${way}"]`)?.click();
});

document.addEventListener("click", (e) => {
  document.querySelectorAll("details.menu[open]").forEach((menu) => { if (!menu.contains(e.target)) menu.open = false; });
  // The phone menu unfolds the header's links below it: a click anywhere but the header folds them away.
  document.querySelectorAll("details.nav-toggle[open]").forEach((menu) => { if (!menu.closest("header").contains(e.target)) menu.open = false; });
});

// Opening the search on a phone puts the cursor in it.
document.querySelector("details.find-toggle")?.addEventListener("toggle", (e) => {
  if (e.target.open) e.target.closest("header").querySelector(".find input")?.focus();
});

// On a phone, opening the menu shows the account's links at once, rather than one more thing to tap.
document.querySelector("details.nav-toggle")?.addEventListener("toggle", (e) => {
  const account = e.target.closest("header").querySelector("nav details.menu");
  if (account) account.open = e.target.open;
});

// A picture that's on its way twice would be refused the second time.
document.querySelectorAll("form[enctype]:not([data-upload])").forEach((form) => form.addEventListener("submit", () => {
  const button = form.querySelector("button:not([type])");
  setTimeout(() => { button.disabled = true; });
}));
window.addEventListener("pageshow", () => document.querySelectorAll("form[enctype] button").forEach((b) => { b.disabled = false; }));

// Click to copy, as on a booru's address.
document.querySelectorAll("[data-copy]").forEach((text) => {
  text.tabIndex = 0;
  text.setAttribute("role", "button");
  text.setAttribute("aria-label", "Copy " + text.textContent);
  const copy = async () => {
    let done = false;
    try {
      await navigator.clipboard.writeText(text.textContent);
      done = true;
    } catch {
      getSelection().selectAllChildren(text);                          // the older way, or by hand
      done = document.execCommand("copy");
      if (done) getSelection().removeAllRanges();
    }
    text.classList.toggle("copied", done);
    text.title = done ? "Copied" : "Press Ctrl+C to copy";
    setTimeout(() => { text.classList.remove("copied"); text.title = "Click to copy"; }, 2000);
  };
  text.addEventListener("click", copy);
  text.addEventListener("keydown", (e) => { if (e.key === "Enter" || e.key === " ") { e.preventDefault(); copy(); } });
});

// Under a post's tag box: tags often used with those already typed. A click adds one.
document.querySelectorAll('textarea[name="tags"][data-booru]').forEach((box) => {
  const shelf = document.createElement("p");
  shelf.className = "related hint";
  shelf.hidden = true;
  (box.closest("label") || box).after(shelf);
  let asked = "", timer;
  const show = async () => {
    const typed = box.value.trim().split(/\s+/).filter((t) => t && !t.startsWith("-"));
    const key = typed.slice(-3).join(" ");
    if (!key || key === asked) return;
    asked = key;
    try {
      const found = await (await fetch(`/api/related?booru=${encodeURIComponent(box.dataset.booru)}&tags=${encodeURIComponent(key)}`)).json();
      const have = new Set(typed.map((t) => t.split(":").pop().toLowerCase()));
      const fresh = found.filter((t) => !have.has(t.name)).slice(0, 12);
      shelf.replaceChildren("Often used with these: ");
      fresh.forEach((t) => {
        const add = document.createElement("button");
        add.type = "button";
        add.className = "chip-tag plain tag-" + t.type;
        add.textContent = t.name.replaceAll("_", " ");
        add.addEventListener("click", () => {
          box.value = box.value.replace(/\s*$/, " ") + t.name + " ";
          add.remove();
          box.focus();
        });
        shelf.append(add, " ");
      });
      shelf.hidden = !fresh.length;
    } catch { /* suggestions are a help, not a need */ }
  };
  box.addEventListener("input", () => { clearTimeout(timer); timer = setTimeout(show, 500); });
  show();
});

// Under a tag box, each tag typed as a chip in its kind's colour, with a × to take it out. A tag the booru doesn't
// have yet is marked new, which catches a misspelling; one that's another name for a tag says which.
document.querySelectorAll('textarea[name="tags"][data-booru]').forEach((box) => {
  const shelf = document.createElement("div");
  shelf.className = "tag-chips";
  shelf.hidden = true;
  (box.closest("label") || box).after(shelf);
  const known = new Map();
  let timer;
  const parse = (token) => {
    const m = token.match(/^(-?)(?:(artist|character|series|general|meta):)?(.*)$/i);
    return { kind: m[2]?.toLowerCase(), name: m[3].toLowerCase() };
  };
  async function draw() {
    let list = box.value.split(/\s+/).filter(Boolean);
    // The tag still being typed waits until it's finished.
    if (document.activeElement === box && !/\s$/.test(box.value) && box.selectionStart === box.value.length) list = list.slice(0, -1);
    const ask = [...new Set(list.map((t) => parse(t).name))].filter((n) => n && !known.has(n));
    if (ask.length) {
      try {
        const got = await (await fetch("/api/kinds?" + new URLSearchParams({ booru: box.dataset.booru, names: ask.join(" ") }))).json();
        ask.forEach((n) => known.set(n, got[n] || null));
      } catch { ask.forEach((n) => known.set(n, undefined)); }
    }
    shelf.replaceChildren(...list.map((token, i) => {
      const { kind, name } = parse(token), about = known.get(name), chip = document.createElement("span");
      const words = name.replaceAll("_", " "), take = document.createElement("button");
      chip.className = `tag-chip tag-${kind || about?.type || "general"}`;
      if (about?.alias) chip.append(`${words} → ${about.alias.replaceAll("_", " ")}`);
      else chip.append(words);
      if (about === null && !kind) {
        chip.classList.add("new");
        chip.title = "No post here has this tag yet. Check the spelling.";
        const mark = document.createElement("span");
        mark.className = "mark";
        mark.textContent = "new";
        chip.append(" ", mark);
      }
      Object.assign(take, { type: "button", className: "plain", textContent: "×" });
      take.setAttribute("aria-label", `Take out ${words}`);
      take.addEventListener("click", () => {
        const all = box.value.split(/\s+/).filter(Boolean);
        all.splice(i, 1);
        box.value = all.length ? all.join(" ") + " " : "";
        box.dispatchEvent(new Event("input"));
        draw();
      });
      chip.append(take);
      return chip;
    }));
    shelf.hidden = !list.length;
  }
  box.addEventListener("input", () => { clearTimeout(timer); timer = setTimeout(draw, 300); });
  box.addEventListener("blur", draw);
  draw();
});

// A box that ticks every box belonging to one form, as on the review queue and the list of flags.
document.querySelectorAll("input[type=checkbox][data-tick-all]").forEach((all) => {
  const boxes = () => [...document.querySelectorAll(`input[type=checkbox][form="${all.dataset.tickAll}"]`)];
  all.closest("label").hidden = false;
  all.addEventListener("change", () => boxes().forEach((b) => { b.checked = all.checked; }));
});

// A post's picture: a tap shows it at full size, in place, when it's shown smaller; another tap fits it again. On a
// phone, a swipe goes to the next or previous post, as the arrow keys do.
document.querySelectorAll("a[data-zoom]").forEach((link) => {
  const img = link.querySelector("img");
  link.addEventListener("click", (e) => {
    if (link.classList.contains("zoomed") || img.naturalWidth > img.clientWidth + 2 || img.naturalHeight > img.clientHeight + 2) {
      e.preventDefault();
      link.classList.toggle("zoomed");
      link.title = link.classList.contains("zoomed") ? "Tap to fit it to the screen" : "Tap to see it at full size";
    }
  });
  let start = null;
  link.addEventListener("touchstart", (e) => { start = e.touches.length === 1 ? [e.touches[0].clientX, e.touches[0].clientY] : null; }, { passive: true });
  link.addEventListener("touchend", (e) => {
    if (!start || link.classList.contains("zoomed")) return;
    const dx = e.changedTouches[0].clientX - start[0], dy = e.changedTouches[0].clientY - start[1];
    if (Math.abs(dx) > 70 && Math.abs(dy) < 50) document.querySelector(`a[rel="${dx < 0 ? "next" : "prev"}"]`)?.click();
  });
});

// The review page from the keyboard: J and K go from one waiting picture to the next, A approves it, a number turns
// it down with that reason, X ticks it. Each one done leaves the page, so the next is first when it comes back.
const cards = [...document.querySelectorAll("[data-card]")];
if (cards.length) {
  let at = 0;
  const show = (n, scroll) => {
    at = Math.max(0, Math.min(cards.length - 1, n));
    cards.forEach((c, i) => c.classList.toggle("current", i === at));
    if (scroll) cards[at].scrollIntoView({ block: "nearest", behavior: "smooth" });
  };
  document.querySelector("p.keys").hidden = false;
  show(0);
  cards.forEach((card, i) => card.addEventListener("focusin", () => show(i)));
  document.addEventListener("keydown", (e) => {
    if (e.ctrlKey || e.altKey || e.metaKey || e.target.closest("input, textarea, select")) return;
    const card = cards[at], key = e.key.toLowerCase();
    if (key === "j") show(at + 1, true);
    else if (key === "k") show(at - 1, true);
    else if (key === "a") card.querySelector("[data-approve]").click();
    else if (key === "x") card.querySelector("input[type=checkbox]").click();
    else if (/^[1-9]$/.test(key) && card.querySelector(`[data-key="${key}"]`)) card.querySelector(`[data-key="${key}"]`).click();
    else return;
    e.preventDefault();
  });
}
