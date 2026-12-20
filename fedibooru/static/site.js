// Everything works without this. It suggests tags, previews an upload, and lets the arrow keys turn pages.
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
      name.textContent = tag.name.replaceAll("_", " ");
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

const file = document.querySelector("[data-preview]"), preview = document.getElementById("preview");
file?.addEventListener("change", () => {
  if (preview.src) URL.revokeObjectURL(preview.src);
  preview.hidden = !file.files.length;
  if (file.files.length) preview.src = URL.createObjectURL(file.files[0]);
});

document.addEventListener("keydown", (e) => {
  if (e.ctrlKey || e.altKey || e.metaKey || e.shiftKey || e.target.closest("input, textarea, select, summary")) return;
  const way = { ArrowLeft: "prev", ArrowRight: "next" }[e.key];
  if (way) document.querySelector(`a[rel="${way}"]`)?.click();
});

document.addEventListener("click", (e) => {
  document.querySelectorAll("details.menu[open]").forEach((menu) => { if (!menu.contains(e.target)) menu.open = false; });
});

// A picture that's on its way twice would be refused the second time.
document.querySelectorAll("form[enctype]").forEach((form) => form.addEventListener("submit", () => {
  const button = form.querySelector("button:not([type])");
  setTimeout(() => { button.disabled = true; });
}));
window.addEventListener("pageshow", () => document.querySelectorAll("form[enctype] button").forEach((b) => { b.disabled = false; }));
