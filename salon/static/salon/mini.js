"use strict";
const demo = document.body.dataset.mode === "demo";
const tg = window.Telegram?.WebApp;
const view = document.querySelector("#view");
const op = action => action.replace(/^r:-?\d+:/, "").split(":")[0];
let pending = false;
function element(tag, text, cls) {
  const node = document.createElement(tag);
  node.textContent = text;
  if (cls) node.className = cls;
  return node;
}
function render(data, action) {
  const rows = data.rows;
  const calendar = rows.some(row => row.length === 7);
  const title = data.message.split("\n");
  const fragment = document.createDocumentFragment();
  if (title[0].startsWith("Перенос · ")) fragment.append(element("p",title.shift(),"moving"));
  const heading = title.shift();
  if(calendar && title[2]?.startsWith("Доступные дни")) title[2]="Свободные даты выделены цветом.";
  fragment.append(element("h1", heading));
  if (calendar) {
    title.shift();
    fragment.append(element("h2", title.shift()));
  }
  if (title.join("").trim()) fragment.append(element("p",title.join("\n").trim(),"detail"));
  let week = 0;
  let day = 0;
  for (const row of rows) {
    if (row.length === 1 && row[0].action === "home" && rows.length > 1) continue;
    const line = element("div","","line");
    if (row.length === 7) line.classList.add(week++ ? "week" : "labels");
    for (const item of row) {
      const kind = op(item.action);
      const b = element("button",item.label);
      b.dataset.action = item.action;
      b.disabled = kind === "noop";
      if (line.classList.contains("week")) {
        if (item.label === "–") b.textContent = "";
        else {
          day++;
          if (b.disabled) b.textContent = String(day);
        }
      }
      if (["confirm","on","r"].includes(kind) || item.action.startsWith("r:") && kind==="book") b.classList.add("primary");
      if (["cancel","check","off"].includes(kind)) b.classList.add("warn");
      if (["s","ask"].includes(kind) && row.length === 1 && item.label.includes(" · ")) {
        const [name,...rest] = item.label.split(" · ");
        b.classList.add("offer");
        b.replaceChildren(element("strong",name),element("small",rest.join(" · ")));
      }
      line.append(b);
    }
    fragment.append(line);
  }
  view.replaceChildren(fragment);
  const active = ["mine","ask","check","cancel"].includes(op(action)) ? "mine" : "book";
  for (const tab of document.querySelectorAll("nav button")) tab.setAttribute("aria-pressed", String(tab.dataset.action === active && !["prefs","on","off"].includes(action)));
  if (demo) document.querySelector("#demo").textContent = data.sample ? "Демонстрация с примерами услуг. Записи видны только вам." : "Проверка расписания. Время клиентов останется свободным.";
}
async function run(action) {
  if (pending) return;
  if (!demo && !tg?.initData) {
    view.replaceChildren(element("p","Откройте приложение из личного чата с ботом."));
    return;
  }
  pending = true;
  view.setAttribute("aria-busy","true");
  try {
    const body = new URLSearchParams({action});
    if (demo) body.set("csrfmiddlewaretoken", document.querySelector("[name=csrfmiddlewaretoken]").value);
    else body.set("initData", tg.initData);
    const res = await fetch(demo ? location.pathname : "/app/api/", {method:"POST",body,credentials:demo?"same-origin":"omit"});
    if (res.status === 403) {
      view.replaceChildren(element("p","Сеанс истёк. Откройте приложение заново."));
      return;
    }
    if (!res.ok) throw new Error();
    render(await res.json(),action);
    window.scrollTo(0,0);
  } catch {
    view.replaceChildren(element("p","Не удалось обновить страницу. Проверьте раздел «Мои записи», прежде чем повторять запись."));
  } finally {
    pending=false;
    view.removeAttribute("aria-busy");
  }
}
document.addEventListener("click", event => {
  const button = event.target.closest("button[data-action]");
  if (button && !button.disabled) run(button.dataset.action);
});
tg?.ready();
tg?.expand();
run("book");
