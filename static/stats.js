"use strict";
const $ = (id) => document.getElementById(id);
let token = sessionStorage.getItem("adminToken") || "";

function td(...xs) { return xs.map(x => { const c = document.createElement("td"); if (x instanceof Node) c.append(x); else c.textContent = x ?? ""; return c; }); }
function tr(cells) { const r = document.createElement("tr"); r.append(...cells); return r; }
function empty(text, cols) { const c = document.createElement("td"); c.colSpan = cols; c.className = "muted"; c.textContent = text; const r = document.createElement("tr"); r.append(c); return r; }
function kpi(label, value) { const d = document.createElement("div"); d.className = "kpi"; const b = document.createElement("b"); b.textContent = value; d.append(b, label); return d; }
const sec = (ms) => `${(ms / 1000).toFixed(1)} с`;
const hrs = (h) => (h < 0.1 ? "меньше 6 мин" : h < 1 ? `${Math.round(h * 60)} мин` : `${h} ч`);
const day = (s) => (s || "").slice(0, 10).split("-").reverse().join(".");

async function api(path) {
  const r = await fetch(path, { headers: { "X-Admin-Token": token } });
  const data = await r.json().catch(() => ({}));
  if (!r.ok) { const err = new Error(data.detail || `Ошибка ${r.status}`); err.status = r.status; throw err; }
  return data;
}

function rows(id, items, map, cols, none) {
  $(id).replaceChildren(...(items.length ? items.map(x => tr(td(...map(x)))) : [empty(none, cols)]));
}

async function load() {
  const d = await api(`/api/operator/stats?days=${$("days").value}&include_tests=${$("tests").checked}`);
  const q = d.questions, sh = q.share, e = d.escalations, lat = d.bot_latency_ms;
  $("since").textContent = d.data_since.answers ? `данные с ${day(d.data_since.answers)}` : "данных пока нет";
  $("kpis").replaceChildren(
    kpi("вопросов за период", q.total),
    kpi("из них по теме регламентов", q.asked),
    kpi("веб / Telegram", `${q.by_channel.web || 0} / ${q.by_channel.telegram || 0}`),
    kpi("время ответа бота, медиана", lat.n ? sec(lat.median) : "нет данных"),
    kpi("время ответа бота, p90", lat.n ? sec(lat.p90) : "нет данных"));
  $("shares").replaceChildren(
    kpi("уверенный ответ с цитатой", `${sh.confident}%`),
    kpi("ответ из разъяснений", `${sh.faq}%`),
    kpi("частичный: варианты или уточнение", `${sh.partial}%`),
    kpi("нет в регламентах", `${sh.not_found}%`),
    kpi("ушло в заявку", `${sh.escalated}%`));
  const st = e.by_status || {};
  const eh = e.expert_hours;
  $("esc-kpis").replaceChildren(
    kpi("заявок за период", e.total),
    kpi("открыто", st.open || 0),
    kpi("закрыто ответом эксперта", st.answered || 0),
    kpi("эксперт уточняет", st.clarification || 0),
    kpi("закрыто ответом на похожую", e.closed_by_similar),
    kpi("время ответа эксперта, медиана", eh.n ? hrs(eh.median) : "нет ответов"),
    kpi("время ответа эксперта, среднее", eh.n ? hrs(eh.avg) : "нет ответов"),
    kpi("самая старая открытая", e.open_age_days.max != null ? `${e.open_age_days.max} дн.` : "нет"));
  const simSince = d.data_since.similar_logging_started ? ` (учёт с ${day(d.data_since.similar_logging_started)})` : "";
  rows("similar", d.similar_open, s => [`ГН-${s.similar_id}`, s.question, `ГН-${s.source_id}: ${s.source_question}`,
    `вектор ${Number(s.similarity).toFixed(2)}` + (s.rerank != null ? `, реранкер ${Number(s.rerank).toFixed(2)}` : "")], 4,
    "Похожих открытых заявок нет" + simSince);
  rows("topics", d.gap_topics, t => [t.question, t.count, t.examples.join("; ")], 3, "Заявок за период нет");
  rows("gapdocs", d.gap_docs, g => [g.doc_title, g.count], 2, "Заявок за период нет");
  rows("frequent", d.frequent_questions, f => [f.question, f.count, f.examples.join("; ")], 3, "Повторяющихся вопросов нет");
  rows("faq", d.faq, f => [f.id, f.question, f.hits, f.last_hit_at ? day(f.last_hit_at) : "ещё не выдавалось"], 4, "Разъяснений пока нет");
  rows("popular", d.popular_clauses, p => [p.doc_title, p.clause_no, p.count], 3, "Ответов с цитатами за период нет");
}

async function login() {
  token = $("token").value.trim() || token;
  try {
    await load();
    sessionStorage.setItem("adminToken", token);
    $("auth").hidden = true; $("secured").hidden = false;
  } catch (e) {
    $("auth-msg").textContent = e.message; $("auth-msg").className = "err"; $("secured").hidden = true;
  }
}

$("login").onclick = login;
$("token").addEventListener("keydown", (e) => { if (e.key === "Enter") login(); });
$("days").onchange = () => load().catch(err => { $("since").textContent = err.message; });
$("tests").onchange = $("days").onchange;
if (token) login();
