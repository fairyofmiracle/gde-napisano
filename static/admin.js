"use strict";
const $ = (id) => document.getElementById(id);
let token = sessionStorage.getItem("adminToken") || "";

function td(...xs) { return xs.map(x => { const c = document.createElement("td"); if (x instanceof Node) c.append(x); else c.textContent = x ?? ""; return c; }); }
function tr(cells) { const r = document.createElement("tr"); r.append(...cells); return r; }

async function api(path, opts = {}) {
  const r = await fetch(path, { ...opts, headers: { ...(opts.headers || {}), "X-Admin-Token": token } });
  const data = await r.json().catch(() => ({}));
  if (!r.ok) { const err = new Error(data.detail || `Ошибка ${r.status}`); err.status = r.status; throw err; }
  return data;
}

function statusMark(d) {
  const el = document.createElement("span");
  if (d.status === "ok") { el.className = "plaque plaque-ok"; el.textContent = "ok"; }
  else { el.className = "plaque plaque-warn"; el.textContent = `ошибка: ${d.error || d.status}`; }
  return el;
}

async function load() {
  const [docs, stats, inbox] = await Promise.all([api("/api/admin/documents"), api("/api/admin/stats"), api("/api/operator/inbox")]);
  $("stats").textContent = `· документов ${stats.documents}, пунктов ${stats.clauses}, ответов ${stats.tokens.answers}, токенов ${stats.tokens.prompt + stats.tokens.completion}`;
  $("docs").replaceChildren(...docs.map(d => {
    const del = document.createElement("button");
    del.textContent = "Удалить"; del.type = "button"; del.className = "none";
    del.onclick = async () => { if (!confirm(`Удалить ${d.rel_path}?`)) return; await api(`/api/admin/documents/${d.doc_id}`, { method: "DELETE" }); load(); };
    return tr(td(d.rel_path, d.box, d.n_clauses, statusMark(d), d.indexed_at, del));
  }));
  $("practice").replaceChildren(...inbox.practice.map(p => {
    const sel = document.createElement("select");
    for (const s of ["new", "approved", "hidden"]) { const o = document.createElement("option"); o.value = s; o.textContent = { new: "новый", approved: "одобрен", hidden: "скрыт" }[s]; o.selected = s === p.status; sel.append(o); }
    sel.onchange = () => api(`/api/operator/practice/${p.id}`, { method: "POST", headers: { "Content-Type": "application/json" }, body: JSON.stringify({ status: sel.value }) });
    return tr(td(p.question, [p.doc_title, p.clause_no].filter(Boolean).join(", п. "), p.text, sel));
  }));
  $("nf").replaceChildren(...inbox.not_found.map(a => tr(td(a.created_at, a.question, a.boxes))));
  await loadQuality();
  $("neg").replaceChildren(...inbox.negative_feedback.map(a => tr(td(a.created_at, a.question, [a.doc_title, a.clause_no].filter(Boolean).join(", п. ")))));
}

const STATUS = { open: "ждёт ответа", clarification: "эксперт уточняет", answered: "отвечено" };
const OUTCOME = { not_found: "нет в документах", uncertain: "варианты", by_division: "по подразделениям", answer: "ответ", quote_only: "только цитата", faq: "разъяснение", clarify: "уточнение", offtopic: "вне базы", refused: "отклонён" };

async function openEml(name) {
  const r = await fetch(`/api/operator/outbox/${encodeURIComponent(name)}`, { headers: { "X-Admin-Token": token } });
  if (!r.ok) { alert("Письмо не найдено"); return; }
  const url = URL.createObjectURL(await r.blob());
  const a = document.createElement("a"); a.href = url; a.download = name; a.click();
  setTimeout(() => URL.revokeObjectURL(url), 5000);
}

function answerCell(e) {
  if (e.status === "answered") return e.expert_answer;
  const wrap = document.createElement("div"); wrap.className = "answer-form";
  const ta = document.createElement("textarea"); ta.placeholder = "Ответ эксперта (как в письме)"; ta.maxLength = 8000;
  if (e.expert_answer) ta.value = e.expert_answer;
  const btn = document.createElement("button"); btn.type = "button"; btn.textContent = "Сохранить как ответ";
  btn.onclick = async () => {
    if (ta.value.trim().length < 2) return;
    btn.disabled = true;
    try { const r = await api(`/api/operator/escalations/${e.id}/answer`, { method: "POST", headers: { "Content-Type": "application/json" }, body: JSON.stringify({ text: ta.value, expert: "служба качества (форма)" }) });
      $("qa-msg").textContent = r.final ? `ГН-${e.id}: ответ добавлен в базу разъяснений${similarNote(r)}` : `ГН-${e.id}: сохранено как уточнение`; loadQuality(); }
    catch (err) { btn.disabled = false; alert(err.message); }
  };
  wrap.append(ta, btn);
  return wrap;
}

function similarNote(r) {
  const c = (r.similar_closed || []).map(n => `ГН-${n}`), s = (r.similar_suggested || []).map(n => `ГН-${n}`);
  let out = "";
  if (c.length) out += `; этим же ответом закрыты похожие: ${c.join(", ")}`;
  if (s.length) out += `; похожие на проверку: ${s.join(", ")}`;
  return out;
}

function similarRow(it) {
  const act = document.createElement("div"); act.className = "row";
  const yes = document.createElement("button"); yes.type = "button"; yes.textContent = "Закрыть этим ответом";
  const no = document.createElement("button"); no.type = "button"; no.className = "none"; no.textContent = "Другой вопрос";
  const run = async (what) => {
    yes.disabled = no.disabled = true;
    try { await api(`/api/operator/escalations/${it.source_id}/similar/${it.similar_id}/${what}`, { method: "POST" });
      $("qa-msg").textContent = what === "close" ? `ГН-${it.similar_id}: закрыта ответом на ГН-${it.source_id}` : `ГН-${it.similar_id}: оставлена открытой`; loadQuality(); }
    catch (err) { yes.disabled = no.disabled = false; alert(err.message); }
  };
  yes.onclick = () => run("close"); no.onclick = () => run("dismiss");
  act.append(yes, no);
  const score = `вектор ${Number(it.similarity).toFixed(2)}` + (it.rerank != null ? `, реранкер ${Number(it.rerank).toFixed(2)}` : "") + (it.entities_agree ? "" : ", сущности/предмет расходятся");
  return tr(td(`ГН-${it.similar_id}`, it.question, `ГН-${it.source_id}: ${it.source_question}`, it.answer, score, act));
}

async function loadQuality() {
  const [esc, faq, an, sim] = await Promise.all([api("/api/operator/escalations"), api("/api/operator/faq"), api("/api/admin/analytics"), api("/api/operator/similar").catch(() => ({ items: [] }))]);
  $("similar").replaceChildren(...(sim.items.length ? sim.items.map(similarRow) : [tr(td("Похожих открытых заявок нет"))]));
  $("esc").replaceChildren(...esc.map(e => {
    const who = document.createElement("div");
    who.append(`${e.to} / ${e.cc}`);
    if (e.eml) { const a = document.createElement("a"); a.href = "#"; a.textContent = e.delivery === "smtp" ? " · копия письма" : " · .eml в исходящих"; a.onclick = (ev) => { ev.preventDefault(); openEml(e.eml); }; who.append(a); }
    const st = (STATUS[e.status] || e.status) + (e.closed_by ? ` (ответом на ГН-${e.closed_by})` : "");
    return tr(td(`ГН-${e.id}`, e.created_at, e.question, e.reason_text, who, st, answerCell(e)));
  }));
  const want = new URLSearchParams(location.search).get("esc");
  if (want) {
    const row = [...$("esc").children].find(r => r.firstChild && r.firstChild.textContent === `ГН-${want}`);
    if (row) { row.classList.add("esc-target"); row.scrollIntoView({ block: "center" }); const ta = row.querySelector("textarea"); if (ta) ta.focus(); }
  }
  $("faq").replaceChildren(...faq.map(f => tr(td(f.question, f.answer, [f.doc_title, f.clause_no].filter(Boolean).join(", п. "), f.hits))));
  const lat = an.latency_ms, cost = an.cost;
  const kpi = (label, value) => { const d = document.createElement("div"); d.className = "kpi"; const b = document.createElement("b"); b.textContent = value; d.append(b, label); return d; };
  $("kpis").replaceChildren(
    kpi("вопросов", an.total),
    kpi("без ответа", (an.by_outcome.not_found || 0) + (an.by_outcome.uncertain || 0)),
    kpi("в службу качества", an.escalations.total),
    kpi("ответов из разъяснений", an.by_outcome.faq || 0),
    kpi("время ответа, медиана", `${(lat.p50 / 1000).toFixed(1)} с`),
    kpi("время ответа, p95", `${(lat.p95 / 1000).toFixed(1)} с`),
    kpi("токенов на вопрос", Math.round(cost.avg_tokens)),
    kpi("стоимость вопроса", cost.price_per_1k_tokens ? `${cost.per_question_cloud_rub.toFixed(3)} ₽` : (cost.stand_cost_per_hour ? `${cost.per_question_local_rub.toFixed(3)} ₽` : "цена не задана")));
  $("review").replaceChildren(...an.review_signals.map(r => tr(td(r.question, r.count, r.text))));
  $("failed").replaceChildren(...an.failed.map(f => tr(td(f.created_at, f.question, OUTCOME[f.outcome] || f.outcome, f.escalated ? "да" : ""))));
  $("repeats").replaceChildren(...an.repeats.map(r => tr(td(r.question, r.count, Object.entries(r.outcomes).map(([k, v]) => `${OUTCOME[k] || k}: ${v}`).join(", ")))));
  $("popular").replaceChildren(...an.popular_clauses.map(p => tr(td(p.doc_title, p.clause_no, p.count))));
}

async function login() {
  token = $("token").value.trim() || token;
  try {
    await load();
    sessionStorage.setItem("adminToken", token);
    $("auth-msg").textContent = "вход выполнен";
    $("auth-msg").className = "muted";
    $("secured").hidden = false;
    const boxes = await fetch("/api/boxes").then(r => r.json());
    $("box").replaceChildren(new Option("Общие документы", "general"), ...boxes.map(b => new Option(b.name, b.box)));
  } catch (e) {
    $("auth-msg").textContent = e.message; $("auth-msg").className = "err"; $("secured").hidden = true;
  }
}

function showFileNames() {
  const names = $("file-names");
  if (!names) return;
  const files = [...($("file").files || [])].map(f => f.name);
  names.textContent = files.join(", ");
}

function bindDropzone() {
  const dz = $("dropzone");
  const input = $("file");
  if (!dz || !input) return;
  ["dragenter", "dragover"].forEach(ev => dz.addEventListener(ev, e => { e.preventDefault(); dz.classList.add("is-over"); }));
  ["dragleave", "drop"].forEach(ev => dz.addEventListener(ev, e => { e.preventDefault(); dz.classList.remove("is-over"); }));
  dz.addEventListener("drop", e => {
    if (!e.dataTransfer || !e.dataTransfer.files.length) return;
    const dt = new DataTransfer();
    for (const f of e.dataTransfer.files) dt.items.add(f);
    input.files = dt.files;
    showFileNames();
  });
  input.addEventListener("change", showFileNames);
}

$("login").onclick = login;
$("upload").onsubmit = async (e) => {
  e.preventDefault();
  const log = $("upload-log");
  for (const f of $("file").files) {
    const send = (replace) => {
      const fd = new FormData(); fd.append("file", f); fd.append("box", $("box").value);
      if (replace) fd.append("replace", "true");
      return api("/api/admin/upload", { method: "POST", body: fd });
    };
    log.textContent += `${f.name}: загружаю…\n`;
    try {
      let r;
      try { r = await send(false); }
      catch (err) {
        // файл с таким именем уже есть: заменяем только после явного согласия
        if (err.status !== 409 || !confirm(`${err.message}\n\nЗаменить прежнюю редакцию?`)) throw err;
        r = await send(true);
      }
      const s = r.stats;
      log.textContent += `  ${r.file}: добавлено пунктов ${s.clauses_added}, удалено ${s.clauses_removed}, без изменений ${s.clauses_kept}${s.errors.length ? "; " + s.errors.join("; ") : ""}\n`;
      if (r.warning) log.textContent += `  ${r.warning}\n`;
    } catch (err) { log.textContent += `  ошибка: ${err.message}\n`; }
  }
  load();
};
$("reindex").onclick = async () => {
  const log = $("upload-log");
  try { const s = await api("/api/admin/reindex", { method: "POST" });
    log.textContent += `Пересканировано: новых ${s.added}, изменённых ${s.updated}, удалённых ${s.removed}, без изменений ${s.unchanged}${s.errors.length ? "; ошибки: " + s.errors.join("; ") : ""}\n`; load(); }
  catch (err) { log.textContent += `ошибка: ${err.message}\n`; }
};
$("eml").onchange = async () => {
  const f = $("eml").files[0]; if (!f) return;
  const fd = new FormData(); fd.append("file", f);
  try { const r = await api("/api/operator/escalations/import-eml", { method: "POST", body: fd });
    $("qa-msg").textContent = r.final ? `ГН-${r.id}: ответ добавлен в базу разъяснений` : `ГН-${r.id}: эксперт уточняет вопрос`; loadQuality(); }
  catch (err) { $("qa-msg").textContent = err.message; }
  $("eml").value = "";
};
$("poll").onclick = async () => {
  try { const r = await api("/api/operator/mail/poll", { method: "POST" });
    $("qa-msg").textContent = `Обработано писем: ${r.processed.length}, пропущено: ${r.skipped}`; loadQuality(); }
  catch (err) { $("qa-msg").textContent = err.message; }
};
bindDropzone();
if (token) { $("token").value = ""; login(); }


// Имитация ролей из входа на главной странице: роль только меняет набор разделов, токен по-прежнему обязателен
(function applyRole() {
  let role = "";
  try { role = (JSON.parse(localStorage.getItem("gnUser") || "null") || {}).role || ""; } catch (e) { role = ""; }
  if (role === "expert") {
    document.querySelectorAll("[data-min-role='admin']").forEach(el => { el.hidden = true; });
  } else if (role === "employee") {
    const sec = document.getElementById("secured");
    if (sec) sec.remove();
    const msg = document.createElement("section");
    msg.className = "panel";
    msg.textContent = "Этот раздел для службы качества и администратора. Войдите под другой ролью на главной странице.";
    document.body.append(msg);
  }
})();
