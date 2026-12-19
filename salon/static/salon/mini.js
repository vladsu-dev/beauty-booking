"use strict";

const demo = document.body.dataset.mode === "demo";
const tg = window.Telegram?.WebApp;
const view = document.querySelector("#view");
const status = document.querySelector("#status");
const nav = document.querySelector("nav");
const headerActions = document.querySelectorAll("header button");
const op = action => action.replace(/^r:-?\d+:/, "").split(":")[0];
let pending = false;

function element(tag, text, cls) {
  const node = document.createElement(tag);
  node.textContent = text;
  if (cls) node.className = cls;
  return node;
}

function navigation(locked, action) {
  nav.hidden = locked;
  const link = document.querySelector("#public-docs");
  if (link) link.hidden = true;
  for (const control of headerActions) control.hidden = locked;
  if (locked) return;
  const active = ["mine", "ask", "check", "cancel"].includes(op(action)) ? "mine" : "book";
  for (const tab of nav.querySelectorAll("button")) {
    const selected = tab.dataset.action === active && !["prefs", "on", "off", "legal"].includes(action);
    tab.setAttribute("aria-pressed", String(selected));
  }
}

function button(item) {
  const b = element("button", item.label);
  b.dataset.action = item.action;
  b.disabled = item.action === "noop";
  return b;
}

function documents(fragment, message, rows) {
  const [title, ...body] = message.split("\n");
  fragment.append(element("h1", title));
  if (body.length) fragment.append(element("p", body.join("\n").trim(), "detail"));
  for (const row of rows) {
    const line = element("div", "", "line");
    for (const item of row) {
      const b = button(item);
      if (["allow", "agree"].includes(op(item.action))) b.classList.add("primary");
      line.append(b);
    }
    fragment.append(line);
  }
}

function booking(fragment, message, rows) {
  const calendar = rows.some(row => row.length === 7);
  const lines = message.split("\n").filter(Boolean);
  if (lines[0]?.startsWith("Перенос · ")) fragment.append(element("p", lines.shift(), "moving"));
  const heading = lines.shift();
  fragment.append(element("h1", heading));
  if (calendar) fragment.append(element("h2", lines.shift()));
  const details = lines.filter(line => ![
    "Доступные дни отмечены числами.", "Выберите время.", "Выберите процедуру"
  ].includes(line));
  if (details.length) fragment.append(element("p", details.join("\n"), "detail"));

  let week = 0;
  let day = 0;
  for (const row of rows) {
    if (row.length === 1 && row[0].action === "home" && rows.length > 1) continue;
    const line = element("div", "", "line");
    if (row.length === 7) line.classList.add(week++ ? "week" : "labels");
    for (const item of row) {
      const kind = op(item.action);
      const b = button(item);
      if (line.classList.contains("week")) {
        if (item.label === "–") b.textContent = "";
        else {
          day++;
          if (b.disabled) b.textContent = String(day);
        }
      }
      if (["confirm", "on"].includes(kind) || (item.action.startsWith("r:") && kind === "book")) {
        b.classList.add("primary");
      }
      if (["cancel", "check", "off"].includes(kind)) b.classList.add("warn");
      if (["s", "ask"].includes(kind) && row.length === 1 && item.label.includes(" · ")) {
        const [name, ...rest] = item.label.split(" · ");
        b.classList.add("offer");
        b.replaceChildren(element("strong", name), element("small", rest.join(" · ")));
      }
      line.append(b);
    }
    fragment.append(line);
  }
}

function focusView() {
  const target = view.querySelector("h1") || view.querySelector("p");
  if (!target) return;
  target.tabIndex = -1;
  target.focus({preventScroll: true});
  window.scrollTo(0, 0);
}

function render(data, action, moveFocus) {
  const locked = data.gate === true;
  const fragment = document.createDocumentFragment();
  const reading = locked || ["terms", "privacy", "consent", "ads", "legal"].includes(op(action));
  const build = reading ? documents : booking;
  view.classList.toggle("terms", reading);
  build(fragment, data.message, data.rows);
  navigation(locked, reading ? "legal" : action);
  view.replaceChildren(fragment);
  status.textContent = "";
  if (moveFocus) focusView();
  if (demo) {
    const note = document.querySelector("#demo");
    note.hidden = locked;
    note.textContent = locked ? "" : "Пробные записи не занимают время в салоне.";
  }
}

async function run(action, {moveFocus = true} = {}) {
  if (pending) return;
  if (!demo && !tg?.initData) {
    view.replaceChildren(element("p", "Откройте приложение из чата с ботом."));
    status.textContent = "Откройте приложение из чата с ботом.";
    return;
  }
  pending = true;
  view.setAttribute("aria-busy", "true");
  status.textContent = "Загружаем…";
  try {
    const body = new URLSearchParams({action});
    if (demo) body.set("csrfmiddlewaretoken", document.querySelector("[name=csrfmiddlewaretoken]").value);
    else body.set("initData", tg.initData);
    const res = await fetch(demo ? location.pathname : "/app/api/", {
      method: "POST", body, credentials: demo ? "same-origin" : "omit"
    });
    if (res.status === 403) {
      navigation(true);
      view.replaceChildren(element("p", "Сеанс истёк. Откройте приложение заново."));
      status.textContent = "Сеанс истёк. Откройте приложение заново.";
      return;
    }
    if (res.status === 429) {
      const wait = Number(res.headers.get("Retry-After"));
      const text = wait > 0 ? `Слишком много действий. Повторите через ${wait} с.` :
        "Слишком много действий. Повторите позже.";
      const retry = {action: "book", label: "Повторить"};
      view.replaceChildren(element("p", text), button(retry));
      status.textContent = text;
      focusView();
      return;
    }
    if (!res.ok) throw new Error();
    render(await res.json(), action, moveFocus);
  } catch {
    const check = !nav.hidden && ["confirm", "cancel"].includes(op(action));
    const retry = check ? {action: "mine", label: "Проверить мои записи"} :
      {action: "book", label: "Обновить"};
    view.replaceChildren(element("p", "Не удалось загрузить данные."), button(retry));
    status.textContent = "Не удалось загрузить данные.";
    focusView();
  } finally {
    pending = false;
    view.removeAttribute("aria-busy");
  }
}

document.addEventListener("click", event => {
  const b = event.target.closest("button[data-action]");
  if (b && !b.disabled && !b.closest("[hidden]")) run(b.dataset.action);
});
tg?.ready();
tg?.expand();
run("book", {moveFocus: false});
