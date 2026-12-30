"use strict";
const $ = (s, root = document) => root.querySelector(s);
const $$ = (s, root = document) => [...root.querySelectorAll(s)];
const plain = s => s.normalize("NFD").replace(/[\u0300-\u036f]/g, "").replace(/đ/gi, "dj").toLowerCase();
const num = s => parseFloat(String(s).replace(",", "."));

/* Filters: search, club, position, turn, affordable and sorting over the rows of one table. */
$$("[data-filters]").forEach(box => {
  const body = $(`#${box.dataset.filters} tbody`), rows = $$("tr[data-code]", body);
  const count = $("[data-count]", box);
  const apply = () => {
    const words = plain($("[name=q]", box).value).split(/\s+/).filter(Boolean);
    const want = { team: $("[name=club]", box).value };
    $$(".seg", box).forEach(s => { want[s.dataset.key] = $("[aria-pressed=true]", s).value; });
    const cheap = $("[name=afford]", box)?.checked, bank = num($("#bank")?.value ?? "");
    let shown = 0;
    rows.forEach(r => {
      const name = plain(r.dataset.name), d = r.dataset;
      const ok = words.every(w => name.includes(w))
        && Object.entries(want).every(([k, v]) => !v || d[k] === v)
        && (!cheap || num(d.price) <= bank + 1e-9);
      r.hidden = !ok;
      shown += ok;
    });
    count.textContent = shown ? `${shown} players` : "No players match. Clear a filter.";
  };
  box.addEventListener("input", apply);
  box.addEventListener("click", e => {
    const b = e.target.closest(".seg button");
    if (!b) return;
    $$("button", b.parentNode).forEach(x => x.setAttribute("aria-pressed", x === b));
    apply();
  });
  $("[name=sort]", box)?.addEventListener("change", e => {
    const k = e.target.value;
    const val = r => k === "value" ? num(r.dataset.points) / num(r.dataset.price) : num(r.dataset[k]);
    rows.sort((a, b) => (val(b) || -99) - (val(a) || -99)).forEach(r => body.append(r));
  });
  box.refresh = apply;
  box.setPosition = pos => $(`.seg[data-key=pos] button[value="${pos}"]`, box)?.click();
  apply();
});

/* My team: tiles on the court, players from the market, credits follow every change. */
const editor = $("#team-editor");
if (editor) {
  const slots = JSON.parse(editor.dataset.slots), bank = $("#bank"), box = $("[data-filters]");
  const row = code => $(`tr[data-code="${CSS.escape(code)}"]`);
  const start = JSON.parse(editor.dataset.players);
  let team = [...start], added = "";
  const dirty = () => { $("#unsaved").hidden = false; };
  const pay = (code, sign) => {
    const price = num(row(code)?.dataset.price), now = num(bank.value) || 0;
    if (price) bank.value = (now + sign * price).toFixed(1);
  };
  const draw = () => {
    for (const [pos, size] of Object.entries(slots)) {
      const line = $(`.line[data-pos="${pos}"]`), mine = team.filter(p => row(p)?.dataset.pos === pos);
      line.replaceChildren(...mine.map(code => {
        const d = row(code).dataset, t = $("#tile").content.firstElementChild.cloneNode(true);
        t.classList.toggle("new", code === added);
        const set = (k, v) => { $(`[data-f=${k}]`, t).textContent = v; };
        set("turn", d.turn ? `T${d.turn}` : "–");
        if (d.turn) $("[data-f=turn]", t).classList.add(`t${d.turn}`);
        set("name", d.last); set("game", d.game || d.team);
        set("points", `${num(d.points).toFixed(0)} pts`); set("price", d.price ? `${d.price} cr` : "no price");
        $("b", t).title = d.name;
        const x = $(".x", t);
        x.setAttribute("aria-label", `Remove ${d.name}`);
        x.onclick = () => {
          team = team.filter(p => p !== code); pay(code, 1); dirty(); draw(); box.setPosition(pos);
        };
        return t;
      }), ...Array.from({ length: Math.max(0, size - mine.length) }, () => {
        const b = document.createElement("button");
        b.type = "button"; b.className = "tile empty"; b.textContent = `Add a ${pos.toLowerCase()}`;
        b.onclick = () => { box.setPosition(pos); $("[name=q]", box).focus(); };
        return b;
      }));
    }
    $("#chosen").replaceChildren(...team.map(p => {
      const i = document.createElement("input");
      i.type = "hidden"; i.name = "player"; i.value = p;
      return i;
    }));
    const size = pos => team.filter(p => row(p)?.dataset.pos === pos).length;
    $$("tr[data-code]").forEach(r => {
      const b = $("button", r), own = team.includes(r.dataset.code), full = size(r.dataset.pos) >= slots[r.dataset.pos];
      b.disabled = own || full;
      b.textContent = own ? "In team" : full ? "Full" : "Add";
      b.title = full && !own ? `Remove a ${r.dataset.pos.toLowerCase()} first` : "";
    });
    const total = team.reduce((s, p) => s + (num(row(p)?.dataset.points) || 0), 0);
    $("#sum").textContent = total.toFixed(0);
    money();
  };
  const money = () => {
    const over = num(bank.value) < -1e-9;
    $("#over").hidden = !over; $("#save").disabled = over; box.refresh();
  };
  $("#market").addEventListener("click", e => {
    const b = e.target.closest("tr[data-code] button");
    if (!b) return;
    added = b.closest("tr").dataset.code;
    team.push(added); pay(added, -1); dirty(); draw(); added = "";
  });
  editor.addEventListener("change", e => {
    if (e.target.name === "coach") {
      const price = o => num(o?.dataset.price) || 0;
      const old = $(`option[value="${editor.dataset.coach}"]`, e.target);
      if (price(old) && price(e.target.selectedOptions[0])) {
        bank.value = (num(bank.value) + price(old) - price(e.target.selectedOptions[0])).toFixed(1);
      }
      editor.dataset.coach = e.target.value;
    }
    dirty(); money();
  });
  draw();
}

/* Simulation: who might leave, and who comes in with option A and option B. */
const sim = $("#simulation");
if (sim) {
  const pick = JSON.parse(sim.dataset.state), row = c => $(`tr[data-code="${CSS.escape(c)}"]`);
  const box = $("[data-filters]"), count = list => {
    const n = {};
    list.forEach(p => { const k = row(p).dataset.pos; n[k] = (n[k] || 0) + 1; });
    return n;
  };
  const draw = () => {
    $$(".tile", sim).forEach(t => t.setAttribute("aria-pressed", pick.out.includes(t.value)));
    const need = count(pick.out);
    for (const side of ["a", "b"]) {
      const have = count(pick[side]), missing = Object.entries(need)
        .flatMap(([k, n]) => n > (have[k] || 0) ? [`${n - (have[k] || 0)} ${k.toLowerCase()}`] : []);
      $(`#list-${side}`).replaceChildren(...pick[side].map(p => {
        const d = row(p).dataset, li = document.createElement("div"), b = document.createElement("button");
        const label = document.createElement("span");
        li.className = "chip"; label.textContent = `${d.name}, ${num(d.points).toFixed(0)} pts`;
        b.type = "button"; b.textContent = "Remove"; b.setAttribute("aria-label", `Remove ${d.name}`);
        b.onclick = () => { pick[side] = pick[side].filter(x => x !== p); draw(); };
        li.append(label, b);
        return li;
      }));
      const free = pick.out.length - pick[side].length;
      $(`#need-${side}`).textContent = !pick.out.length ? "Choose who might leave first."
        : missing.length ? `Still needed: ${missing.join(", ")}.` : "Complete.";
      $$(`button[data-side=${side}]`).forEach(b => {
        const d = b.closest("tr").dataset, staying = $(`.tile[value="${CSS.escape(d.code)}"]`, sim) && !pick.out.includes(d.code);
        b.disabled = free <= 0 || pick[side].includes(d.code) || staying || (have[d.pos] || 0) >= (need[d.pos] || 0);
      });
      $(`#keep-${side}`).disabled = !pick.out.length;
    }
    $("#fields").replaceChildren(...Object.entries(pick).flatMap(([k, v]) => v.map(p => {
      const i = document.createElement("input");
      i.type = "hidden"; i.name = k; i.value = p;
      return i;
    })));
    $("#run").disabled = !pick.out.length || pick.a.length !== pick.out.length || pick.b.length !== pick.out.length;
  };
  sim.addEventListener("click", e => {
    const t = e.target.closest(".tile"), side = e.target.dataset.side, keep = e.target.dataset.keep;
    if (t) {
      const p = t.value, was = pick.out.includes(p), kept = pick.a.every(x => pick.out.includes(x));
      pick.out = was ? pick.out.filter(x => x !== p) : [...pick.out, p];
      if (kept) pick.a = [...pick.out]; // by default option A keeps the current players
      else if (was) pick.a = pick.a.filter(x => x !== p);
      if (was) pick.b = pick.b.filter(x => x !== p);
      else box.setPosition(row(p).dataset.pos);
    } else if (side) pick[side].push(e.target.closest("tr").dataset.code);
    else if (keep) pick[keep] = [...pick.out];
    else return;
    draw();
  });
  draw();
}
