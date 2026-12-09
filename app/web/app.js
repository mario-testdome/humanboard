/* HumanBoard widget: overview of games + game screen with the analysis drawn on the board.
   Data: GET /api/state, GET /api/game/{key}, and one SSE stream /events (snapshot, game, analysis, broadcast). */
import { Chessground } from "./vendor/chessground/chessground.min.js";
import { Chess, normalizeMove, castlingSide } from "./vendor/chessops/chess.js";
import { parseFen, makeFen } from "./vendor/chessops/fen.js";
import { chessgroundDests } from "./vendor/chessops/compat.js";
import { makeSan } from "./vendor/chessops/san.js";
import { parseUci, parseSquare } from "./vendor/chessops/util.js";
// viewer's preferences (keys hb.*)
const pref = (k) => localStorage.getItem("hb." + k);
const setPref = (k, v) => localStorage.setItem("hb." + k, v);
// "Computer" switch under the board: engine (Stockfish) marks in the board view, off by default; storage may be
// unavailable (private mode, blocked iframe storage), then it simply stays off
function loadComputer() {
  try { return localStorage.getItem("hb.computer") === "1"; } catch (e) { return false; }
}
function saveComputer(on) {
  try { localStorage.setItem("hb.computer", on ? "1" : "0"); } catch (e) { /* not kept: off after a reload */ }
}

const $ = (id) => document.getElementById(id);
const G = {
  games: {},          // key -> summary (meta + latest eval/chances)
  full: {},           // key -> full game (moves, fens, analysis) for games the viewer opened
  cfg: { glow: 0.25, engineClose: 0.03, engineMax: 3 },
  broadcasts: [],
  group: pref("group") || null,
  followP: new Set(JSON.parse(pref("followP") || "[]")),  // followed players (FIDE id or name)
  lang: "en", T: {}, EN: {},  // interface language and its texts (web/i18n/<code>.json)
  query: "",
  ctx: [],            // keys for the ‹ › game arrows (list the viewer came from)
  cur: null,          // open game key
  view: null,         // viewed ply; null = follow live
  vari: null,         // the viewer's own line from a game position (see onUserMove)
  skew: 0,            // server time minus browser time (s)
  clockRunning: false,
  tab: pref("tab") === "rating" ? "rating" : "coach",  // panel under the board
  coachNote: {},      // fen -> note while the AI coach text is not available
  coachReq: {},       // fen -> true while the AI coach text is requested
  loading: {},        // key -> events held while the game is being loaded
  explain: {},        // "fen|uci" -> {text} / {note} / {pending}: AI explanations of tapped moves
  flipped: false,
  arrows: true,       // arrows are always shown (the on/off switch was removed)
  computer: loadComputer(),  // engine arrows, eval tick, eval number, blue best move in "by rating" (board view only)
};

/* ---------- languages ---------- */
// web/i18n/<code>.json: texts by key; the server lists the available files in <html data-langs>. Adding a
// language = adding a file (keys missing there fall back to English).
const LANGS = (() => { try { return JSON.parse(document.documentElement.dataset.langs || "{}"); } catch (e) { return {}; } })();
function tx(k, vars) {
  let s = G.T[k] ?? G.EN[k] ?? k;
  if (vars) for (const [a, b] of Object.entries(vars)) s = s.split("{" + a + "}").join(b);
  return s;
}
// The viewer's own choice, else the event's default language (settings: [website] language), else the browser's.
function pickLang() {
  const saved = pref("lang");
  if (saved && LANGS[saved]) return saved;
  const dflt = document.documentElement.dataset.lang;
  if (dflt && LANGS[dflt]) return dflt;
  for (const l of navigator.languages || [navigator.language]) {
    const c = (l || "").slice(0, 2).toLowerCase();
    if (LANGS[c]) return c;
  }
  return LANGS.en || !Object.keys(LANGS).length ? "en" : Object.keys(LANGS)[0];
}
async function loadLang(code) {
  const get = async (c) => { try { const r = await fetch(`/static/i18n/${c}.json`); return r.ok ? await r.json() : {}; } catch (e) { return {}; } };
  if (!Object.keys(G.EN).length) G.EN = await get("en");
  G.T = code === "en" ? G.EN : await get(code);
  G.lang = code;
  document.documentElement.lang = code;
  G.explain = {}; G.coachReq = {}; G.coachNote = {};
  for (const el of document.querySelectorAll("[data-i18n]")) el.textContent = tx(el.dataset.i18n);
  for (const el of document.querySelectorAll("[data-i18n-html]")) el.innerHTML = tx(el.dataset.i18nHtml);
  for (const el of document.querySelectorAll("[data-i18n-ph]")) el.placeholder = tx(el.dataset.i18nPh);
  for (const el of document.querySelectorAll("[data-i18n-title]")) el.title = tx(el.dataset.i18nTitle);
  for (const el of document.querySelectorAll("[data-i18n-aria]")) el.setAttribute("aria-label", tx(el.dataset.i18nAria));
  const codes = Object.keys(LANGS);
  $("langs").innerHTML = codes.length > 1 ? codes.map((c) => `<button data-l="${esc(c)}" class="${c === code ? "on" : ""}">${esc(LANGS[c])}</button>`).join("") : "";
  $("langs").setAttribute("aria-label", tx("language"));
  scheduleRender();
}
const llmKey = () => (G.lang === "en" ? "llm" : "llm_" + G.lang);        // coach text of the position, per language
const explKey = (uci) => (G.lang === "en" ? uci : uci + "|" + G.lang);  // stored explanations, per language

/* ---------- helpers ---------- */
// Replace innerHTML only when it changed, so taps on list rows are not lost to re-renders.
function setHtml(id, html) { const el = $(id); if (el._html !== html) { el.innerHTML = html; el._html = html; } }
const norm = (s) => (s || "").replace(/[đĐ]/g, "d").normalize("NFD").replace(/[̀-ͯ]/g, "").toLowerCase();
const esc = (s) => String(s ?? "").replace(/[&<>"]/g, (c) => ({ "&": "&amp;", "<": "&lt;", ">": "&gt;", '"': "&quot;" }[c]));
const pct = (x) => `${Math.round(x * 100)}%`;
function fmtClock(s) {
  if (s == null) return "–";
  s = Math.max(0, Math.round(s));
  const h = Math.floor(s / 3600), m = Math.floor((s % 3600) / 60), x = s % 60;
  return h ? `${h}:${String(m).padStart(2, "0")}:${String(x).padStart(2, "0")}` : `${m}:${String(x).padStart(2, "0")}`;
}
function fmtEval(sf) {
  if (!sf) return "";
  if (sf.mate != null) return (sf.mate > 0 ? "#" : "#-") + Math.abs(sf.mate);
  const v = sf.cp / 100;  // as on Lichess: pawns, one decimal
  return (v > 0 ? "+" : "") + v.toFixed(1);
}
// Moves named in AI text in bold, for easier skimming: piece moves, captures, castling and numbered moves
// (14.Na4, 14...d5). A bare pawn move such as "e4" stays plain: it cannot be told apart from a square name.
const SAN_RE = /(^|[\s(“"'])((?:\d+\.(?:\.\.)?\s?(?:O-O(?:-O)?|[KQRBN][a-h]?[1-8]?x?[a-h][1-8]|[a-h]x[a-h][1-8](?:=[QRBN])?|[a-h][1-8](?:=[QRBN])?)|O-O(?:-O)?|[KQRBN][a-h]?[1-8]?x?[a-h][1-8]|[a-h]x[a-h][1-8](?:=[QRBN])?)[+#]?)(?=[\s,.;:!?)”"']|$)/g;
// Moves are kept in standard (English) SAN everywhere and only shown in the viewer's language: the language file's
// "_pieces" gives the letters for K Q R B N (Croatian "KDTLS"). Every move on screen goes through ps().
const PIECES = "KQRBN";
const ps = (san) => {
  const p = G.T._pieces;
  return !p || p === PIECES ? san : String(san).replace(/[KQRBN]/g, (c) => p[PIECES.indexOf(c)] || c);
};
const sanBold = (html) => html.replace(SAN_RE, (_, pre, mv) => `${pre}<b class="san">${ps(mv)}</b>`);
// AI text: the first sentence (the coach's headline, or the verdict of a tap) in bold, moves in bold everywhere
// ("3...a6" is not a sentence end: a full stop ends a sentence only before a space)
function aiHtml(text) {
  const m = text.match(/^([\s\S]+?[.!?])\s+([\s\S]+)$/);
  return m ? `<strong class="ai-lead">${sanBold(esc(m[1]))}</strong> ${sanBold(esc(m[2]))}` : sanBold(esc(text));
}
// a player is followed by FIDE id (same person across rounds and boards), or by name without one
const pid = (p) => (p.fideId ? "f" + p.fideId : "n" + norm(p.name));
const followed = (p) => !!p && G.followP.has(pid(p));
// Long names in narrow places (list rows): the full name if it fits, else surname with initials, else the surname
// alone. "Silva Honores, Luciana" -> "Silva Honores, L." -> "Silva Honores"; without a comma the last word is the
// surname: "John Veny Akkarakaran" -> "J. V. Akkarakaran" -> "Akkarakaran". A one-letter surname ("B, Adhiban")
// is never used alone.
const textW = (() => {  // width of text in px (canvas), for fitting names into list rows
  const ctx = document.createElement("canvas").getContext("2d");
  const ff = getComputedStyle(document.documentElement).fontFamily || "Arial, sans-serif";
  return (text, font) => { ctx.font = `${font} ${ff}`; return ctx.measureText(text).width; };
})();
function nameFits(name, roomPx) {
  name = (name || "").trim();
  const fits = (x) => textW(x, "14px") <= roomPx;
  if (fits(name)) return name;
  const c = name.indexOf(",");
  let sur, others;
  if (c >= 0) {
    sur = name.slice(0, c).trim();
    others = name.slice(c + 1).trim().split(/\s+/).filter(Boolean);
  } else {
    // "First Middle Last"; initials at the end ("Harshavardhan G B", "Visakh N R") are not the surname
    const w = name.split(/\s+/), core = w.filter((x) => x.replace(/\./g, "").length > 1);
    sur = core.pop() || name;
    others = core;
  }
  if (sur.replace(/\./g, "").length <= 1) return name;
  const ini = others.map((w) => w[0].toUpperCase() + ".").join(" ");
  const withIni = !ini ? sur : c >= 0 ? `${sur}, ${ini}` : `${ini} ${sur}`;
  return fits(withIni) ? withIni : sur;
}
// width of a list row's name line in px (measured once rows exist; estimated before)
// the list of games stays beside the game (third column): same rule as style.css
const listBeside = () => window.innerWidth >= 1100 && window.innerHeight > 540;
function nameRoom() {
  const el = document.querySelector("#list .names");
  const list = listBeside() ? 280 : Math.min(window.innerWidth, 560);
  return el && el.clientWidth ? el.clientWidth : list - 138;
}
function playerHtml(p, star, compact) {
  if (!p) return "";
  const ti = p.title ? `<b class="title">${esc(p.title)}</b> ` : "";
  const r = p.elo ? p.elo : `<span title="${esc(tx("unrTitle", { elo: p.elo_eff }))}">${esc(tx("unr"))}</span>`;
  const on = followed(p);
  const st = star ? `<button class="pstar${on ? " on" : ""}" data-pid="${esc(pid(p))}" title="${esc(tx(on ? "unfollow" : "follow", { name: p.name }))}">${on ? "&#9733;" : "&#9734;"}</button>`
    : on ? `<span class="pfol">&#9733;</span>` : "";
  // room for the name: the line minus title and rating
  const fixed = (p.title ? textW(p.title + " ", "700 14px") : 0) + textW(" " + (p.elo || tx("unr")), "11.7px") + 2;
  const nm = compact ? `<span title="${esc(p.name)}">${esc(nameFits(p.name, compact - fixed))}</span>` : esc(p.name);
  return `${st}${ti}${nm} <small>${r}</small>`;
}
function followedKeys() {
  return gameKeysSorted().filter((k) => followed(G.games[k].white) || followed(G.games[k].black));
}
function clocksBefore(game, ply) {
  let w = game.tc ? game.tc[0] : 5400, b = w;
  for (let p = 0; p < Math.min(ply, game.moves.length); p++) {
    const c = game.moves[p].clk;
    if (c == null) continue;
    if (p % 2 === 0) w = c; else b = c;
  }
  return [w, b];
}
function gameKeysSorted() {
  return Object.values(G.games).sort((a, b) => a.group.localeCompare(b.group) || a.board - b.board).map((g) => g.key);
}

/* ---------- move quality (arrows, tags) ---------- */
// Mark of the move played from ply p (the move leading to ply p+1), on the scale of practical chances, computed by
// the server (features.grade): ?! ? ?? by how much of the expected score the move gives away compared with the
// best option the player had; ! for a move clearly better than what players of this rating usually manage here,
// which few of them choose. Never from Stockfish.
const MARK = { inaccuracy: "?!", mistake: "?", blunder: "??", find: "!" };
const MARK_ICON = { blunder: "😱", mistake: "😬", find: "💡" };  // key moments only; an inaccuracy stays calm
function playedTag(game, p) {
  const a = game.analysis[p], mv = game.moves[p];
  if (!a || !a.toby || !mv) return null;
  // once the next position is analysed, the move is valued from Toby's chances there (toby.played); until then
  // from its value in Toby's list of moves from this position, if it is there
  const pl = a.toby.played;
  const m = pl && pl.uci === mv.uci ? pl : a.toby.moves.find((x) => x.uci === mv.uci);
  if (m && m.drop != null) return m.mark || (m.find ? "find" : null);
  return null;
}

/* ---------- SSE ---------- */
let es = null;
function connect() {
  es = new EventSource("/events");
  es.addEventListener("open", () => setConn("ok", "live"));
  es.addEventListener("error", () => setConn("bad", "reconnecting"));
  es.addEventListener("snapshot", (e) => {
    const d = JSON.parse(e.data);
    G.games = {};
    for (const g of d.games) G.games[g.key] = g;
    G.broadcasts = d.broadcasts || [];
    if (d.serverTime) G.skew = d.serverTime - Date.now() / 1000;  // server clock minus ours, for running clocks
    if (d.cfg) G.cfg = { ...G.cfg, ...d.cfg };
    G.full = {};
    if (G.cur) openGame(G.cur, false);
    else if (listBeside() && !G.autoOpened && d.games.length) {
      // wide screens show the list beside the board: open the first game of the first group rather than leave
      // the board empty (once; the address stays without a game, so going back still shows the list alone)
      G.autoOpened = true;
      openGame(gameKeysSorted()[0], false);
    }
    scheduleRender();
  });
  es.addEventListener("broadcast", (e) => {
    const b = JSON.parse(e.data);
    G.broadcasts[b.idx] = b;
    scheduleRender();
  });
  es.addEventListener("hello", (e) => { sseId = JSON.parse(e.data).id; syncSub(true); });
  es.addEventListener("game", (e) => onGame(JSON.parse(e.data)));
  es.addEventListener("analysis", (e) => onAnalysis(JSON.parse(e.data)));
  es.addEventListener("row", (e) => onGame(JSON.parse(e.data)));      // list row only (no moves)
  es.addEventListener("rowa", (e) => onRowAnalysis(JSON.parse(e.data)));
}
// The server sends each client only what its screen shows: rows of the listed group (all while searching),
// followed games, and everything about the open game. Sent again whenever that changes.
let sseId = null, subSig = "";
function subscription() {
  const listShown = !G.cur || listBeside();
  const rows = !listShown ? [] : G.query || !G.group ? ["*"] : [G.group];
  // view: the ply on the board (null = the game's current position): analysed next if it is not yet
  return { rows, follow: followedKeys(), game: G.cur, view: G.cur ? G.view : null };
}
function syncSub(force) {
  if (sseId == null) return;
  const sub = subscription(), sig = JSON.stringify(sub);
  if (!force && sig === subSig) return;
  subSig = sig;
  fetch("/api/sub", { method: "POST", headers: { "Content-Type": "application/json" }, body: JSON.stringify({ id: sseId, ...sub }) })
    .catch(() => {});
}
let connState = ["", "connecting"];
function setConn(cls, key) {
  connState = [cls, key];
  $("conn").className = "conn " + cls;
  $("conn-text").textContent = tx(key);
}

function onGame(d) {
  if (d.moves && !G.full[d.key] && G.loading[d.key]) { G.loading[d.key].push(["game", d]); return; }
  const old = G.games[d.key] || {};
  const s = Object.assign({}, old, d);
  delete s.moves; delete s.fens; delete s.from;
  if (old.eval && old.eval.ply > d.ply) s.eval = null;
  if (old.chances && old.chances.ply > d.ply) s.chances = null;
  G.games[d.key] = s;
  const f = d.moves && G.full[d.key];
  if (f) {
    if (f.moves.length < d.from || f.lichessId !== d.lichessId) {
      openGame(d.key, false);  // out of step: reload this game
    } else {
      let diverge = null;
      d.moves.forEach((m, i) => { const o = f.moves[d.from + i]; if (diverge == null && o && o.uci !== m.uci) diverge = d.from + i; });
      if (diverge == null && f.moves.length > d.from + d.moves.length) diverge = d.from + d.moves.length;
      f.moves = f.moves.slice(0, d.from).concat(d.moves);
      f.fens = f.fens.slice(0, d.from + 1).concat(d.fens);
      if (diverge != null) for (const k of Object.keys(f.analysis)) if (+k > diverge) delete f.analysis[k];
      for (const k of ["white", "black", "result", "ply", "fen", "lastMove", "clock", "tc", "rev", "moveAt", "clockRate", "url"]) f[k] = d[k];
      if (G.view != null && G.view > f.moves.length) G.view = null;
    }
  }
  scheduleRender();
}

function onRowAnalysis(d) {  // eval or chances of a game's current position, for its row in the list
  const s = G.games[d.key];
  if (!s) return;
  if (d.stage === "sf" && (!s.eval || s.eval.ply <= d.ply)) s.eval = { ply: d.ply, ...d.data };
  if (d.stage === "toby" && (!s.chances || s.chances.ply <= d.ply)) s.chances = { ply: d.ply, wdl: d.data.wdl };
  scheduleRender();
}
function onAnalysis(d) {
  if (!G.full[d.key] && G.loading[d.key]) { G.loading[d.key].push(["analysis", d]); return; }
  const s = G.games[d.key];
  if (s && d.ply === s.ply && d.fen === s.fen) {
    if (d.stage === "sf") s.eval = { ply: d.ply, wp: d.data.wp, cp: d.data.cp, mate: d.data.mate };
    if (d.stage === "toby") s.chances = { ply: d.ply, wdl: d.data.wdl };
  } else if (s) {
    if (d.stage === "sf" && (!s.eval || s.eval.ply <= d.ply)) s.eval = { ply: d.ply, wp: d.data.wp, cp: d.data.cp, mate: d.data.mate };
    if (d.stage === "toby" && (!s.chances || s.chances.ply <= d.ply)) s.chances = { ply: d.ply, wdl: d.data.wdl };
  }
  const f = G.full[d.key];
  if (f && f.fens[d.ply] === d.fen) {
    const a = f.analysis[d.ply] && f.analysis[d.ply].fen === d.fen ? f.analysis[d.ply] : (f.analysis[d.ply] = { fen: d.fen });
    a[d.stage] = d.data;
  }
  scheduleRender();
}

let renderQueued = false;
function scheduleRender() {
  if (renderQueued) return;
  renderQueued = true;
  requestAnimationFrame(() => { renderQueued = false; render(); });
}

/* ---------- overview ---------- */
function groups() {
  return [...new Set(Object.values(G.games).map((g) => g.group))].sort();
}
function renderOverview() {
  const gs = groups();
  if (!G.group || !gs.includes(G.group)) G.group = gs[0] || null;
  setHtml("groups", gs.map((g) => `<button data-g="${esc(g)}" class="${g === G.group ? "on" : ""}">${esc(groupLabel(g))}</button>`).join(""));
  const b = G.broadcasts.find((x) => x && x.round);
  const live = G.broadcasts.some((x) => x && x.status === "live");
  $("round").textContent = b ? `${b.round}${live ? "" : b.status === "finished" ? " · " + tx("finished") : ""}` : "";

  let keys;
  if (G.query) {
    const q = norm(G.query);
    keys = gameKeysSorted().filter((k) => { const g = G.games[k]; return norm(g.white.name).includes(q) || norm(g.black.name).includes(q); });
  } else {
    keys = gameKeysSorted().filter((k) => G.games[k].group === G.group);
  }
  G.listKeys = keys;
  const room = nameRoom();
  setHtml("list", keys.map((k) => rowHtml(G.games[k], !!G.query, room)).join(""));
  if (nameRoom() !== room) scheduleRender();  // first rows or a new width: names measured again
  $("empty").classList.toggle("hidden", Object.keys(G.games).length > 0);
  $("empty").textContent = tx(G.broadcasts.length ? "roundNotStarted" : "connectingDots");
  $("conn-text").textContent = tx(connState[1]);

  // games of the followed players (tap ☆ next to a name on the game screen)
  const favs = followedKeys();
  $("favs").classList.toggle("hidden", favs.length === 0);
  const nm = (p) => (followed(p) ? `<b>${esc(short(p.name))}</b>` : esc(short(p.name)));
  setHtml("fav-strip", favs.map((k) => {
    const g = G.games[k];
    return `<div class="card" data-k="${esc(k)}" data-ctx="fav"><span class="muted">${esc(groupLabel(g.group))} · ${g.board}</span> ${resultText(g)}<br>${nm(g.white)} – ${nm(g.black)}</div>`;
  }).join(""));
}
const short = (n) => (n || "").split(",")[0];
const groupLabel = (g) => (G.cfg.groupLabel || "Group {group}").replace("{group}", g);
function resultText(g) {
  return g.result && g.result !== "*" ? esc(g.result.replace("1/2", "½").replace("1/2", "½")) : `<span class="livetag">${esc(tx("live"))}</span>`;
}
function miniBar(g) {
  const ch = g.chances, ev = g.eval;
  if (!ch && !ev) return "";
  const fill = ch ? ch.wdl[0] + ch.wdl[1] / 2 : ev.wp;
  const sf = ev ? `<b style="left:calc(${(ev.wp * 100).toFixed(1)}% - 1px)"></b>` : "";
  return `<div class="mini" title="${esc(tx("miniTitle"))}"><i style="width:${(fill * 100).toFixed(1)}%"></i>${sf}</div>`;
}
function rowHtml(g, showGroup, room) {
  return `<li data-k="${esc(g.key)}" class="${g.key === G.cur ? "sel" : ""}">
    <div class="no">${showGroup ? `<div class="grp">${esc(g.group)}</div>` : ""}${g.board}</div>
    <div class="names"><div>${playerHtml(g.white, false, room)}</div><div>${playerHtml(g.black, false, room)}</div>${miniBar(g)}</div>
    <div class="res">${resultText(g)}<br><small>${g.ply ? esc(tx("moveN", { n: Math.ceil(g.ply / 2) })) : ""}</small></div></li>`;
}

/* ---------- game screen ---------- */
async function openGame(key, push = true) {
  if (G.cur !== key) { $("bubble").classList.add("hidden"); G.vari = null; }
  G.cur = key;
  if (push && location.hash !== "#" + key) history.pushState(null, "", "#" + key);
  // subscribe first, then load: events that arrive while loading are kept and applied after it
  delete G.full[key];
  G.loading[key] = [];
  syncSub();
  try {
    const r = await fetch(`/api/game/${encodeURIComponent(key)}`);
    if (!r.ok) throw new Error(r.status);
    const f = await r.json();
    f.moves = f.moves || [];
    G.full[key] = f;
  } catch (e) {
    delete G.full[key];
  }
  const held = G.loading[key] || [];
  delete G.loading[key];
  if (G.full[key]) for (const [ev, d] of held) ev === "game" ? onGame(d) : onAnalysis(d);
  scheduleRender();
}
function closeGame() {
  G.cur = null; G.view = null;
  $("bubble").classList.add("hidden");
  if (location.hash) history.pushState(null, "", location.pathname);
  scheduleRender();
}
function stepGame(dir) {
  const ctx = G.ctx.length ? G.ctx : gameKeysSorted();
  const i = ctx.indexOf(G.cur);
  const k = ctx[(i + dir + ctx.length) % ctx.length];
  if (k) { G.view = null; openGame(k); }
}
const curPly = (f) => (G.view == null ? f.moves.length : Math.min(G.view, f.moves.length));
function setView(ply) {
  const f = G.full[G.cur];
  if (!f) return;
  ply = Math.max(0, Math.min(ply, f.moves.length));
  G.view = ply === f.moves.length && (f.result === "*" || !f.result) ? null : ply;
  G.vari = null;
  $("bubble").classList.add("hidden");
  scheduleRender();
}

function renderGame() {
  const f = G.full[G.cur], s = G.games[G.cur];
  if (!s) { $("state").textContent = tx("gameNotFound"); return; }
  $("board-label").textContent = tx("boardLabel", { group: groupLabel(s.group), n: s.board });
  const url = (f && f.url) || s.url;
  $("lichess").classList.toggle("hidden", !url);
  if (url) $("lichess").href = url;
  if (!f) { $("state").textContent = tx("loading"); return; }
  const ply = curPly(f), fen = f.fens[ply];
  if (url) $("lichess").href = `${url}#${ply}`;  // Lichess opens the game at this move
  const v = G.vari && G.vari.base === ply ? G.vari : (G.vari = null);
  const inLine = !!(v && v.idx);  // showing a position of the viewer's own line (analysed on request)
  const node = inLine ? v.line[v.idx - 1] : null;
  if (node && !node.a && !node.req && !node.over) requestLine(f, v, v.idx);
  const a = inLine ? node.a || null : f.analysis[ply] && f.analysis[ply].fen === fen ? f.analysis[ply] : null;
  G.curA = a; G.curFen = inLine ? node.fen : fen;
  const whiteToMove = fen.split(" ")[1] === "w";
  const [wc, bc] = clocksBefore(f, ply);
  const top = G.flipped ? "white" : "black", bot = G.flipped ? "black" : "white";
  const clk = { white: wc, black: bc };
  const tm = whiteToMove ? "white" : "black";
  // the clock of the player to move runs from the moment their opponent's move arrived (as on Lichess);
  // (moveAt from the server: arrival time of the move, or Lichess' think time after a restart); it runs
  // whenever the latest position is shown, also when the viewer stepped back to it by hand; clockRate game
  // seconds per second (the demo replays games about 10 times faster)
  const running = !inLine && f.result === "*" && f.moveAt && ply === f.moves.length;
  if (running) clk[tm] = Math.max(0, clk[tm] - (f.clockRate || 1) * (Date.now() / 1000 + (G.skew || 0) - f.moveAt));
  G.clockRunning = !!running;
  setHtml("p-top", `<span>${playerHtml(f[top], true)}</span><span class="clk">${fmtClock(clk[top])}</span>`);
  setHtml("p-bottom", `<span>${playerHtml(f[bot], true)}</span><span class="clk">${fmtClock(clk[bot])}</span>`);
  $("p-top").classList.toggle("tomove", tm === top && ply === f.moves.length && f.result === "*");
  $("p-bottom").classList.toggle("tomove", tm === bot && ply === f.moves.length && f.result === "*");

  const over = !v && ply === f.moves.length && f.result && f.result !== "*";
  const lastUci = inLine ? v.line[v.idx - 1].uci : ply > 0 ? f.moves[ply - 1].uci : null;
  const tag = !inLine && ply > 0 ? playedTag(f, ply - 1) : null;
  drawBoard(inLine ? v.line[v.idx - 1].fen : fen, lastUci, boardShapes(over ? null : a, lastUci, tag));
  drawBar(a);
  setHtml("chances", chancesHtml(a, inLine));
  $("board-box").classList.toggle("mine", !!(a && a.toby && a.toby.mine >= G.cfg.glow && !over));

  const isLive = G.view == null;
  $("live").classList.toggle("on", isLive && f.result === "*");
  $("live").textContent = f.result && f.result !== "*" ? (isLive ? f.result.replace(/1\/2/g, "½") : tx("end")) : tx("liveBtn");

  let st = "";
  if (v) {
    const note = !node ? "" : node.over ? tx("noteOver") : node.busy ? tx("noteBusy") : !a ? tx("noteAnalysing") : "";
    st = `<span class="vari-line">${esc(tx("yourLine"))} ${variText(v)}</span>${esc(note)} <button id="vari-exit" class="link">${esc(tx("backToGame"))}</button>`;
  }
  else if (over) st = esc(tx("gameOver", { r: f.result.replace(/1\/2/g, "½") }));
  // (results still being computed show as "…" in the chances row, not here: this row would come and go)
  setHtml("state", st);

  // one panel under the board: AI coach text or the "moves by rating" graph, whichever tab the viewer chose;
  // both are computed only on request, for the position on the board
  const after = inLine ? esc(tx("yourLineAt", { m: ps(node.san) }))
    : ply > 0 ? esc(tx("afterMove", { m: `${Math.ceil(ply / 2)}.${ply % 2 ? "" : ".."} ${ps(f.moves[ply - 1].san)}` }))
    : esc(tx("startPos"));
  // the mark of the move the text is about, called out above the coach's headline (the "goal!" of a broadcast)
  const flag = tag ? `<div class="ai-flag ${tag}">${MARK_ICON[tag] ? MARK_ICON[tag] + " " : ""}${MARK[tag]} ${esc(tx("mark_" + tag))}</div>` : "";
  const tabs = `<div class="ai-head"><span class="ai-tabs">` +
    `<button class="ai-tab${G.tab === "coach" ? " on" : ""}" data-tab="coach">${esc(tx("tabCoach"))}</button>` +
    `<button class="ai-tab${G.tab === "rating" ? " on" : ""}" data-tab="rating">${esc(tx("tabRating"))}</button></span>` +
    `<span class="ai-when">${after}</span></div>`;
  const coach = a && a[llmKey()];
  let body;
  if (inLine) body = `<p class="ai-note">${esc(tx("lineNote"))}</p>`;  // viewers' lines: Stockfish only
  else if (G.tab === "rating") body = byRatingHtml();
  else if (coach && coach.text) body = flag + `<p class="ai-text">${aiHtml(coach.text)}</p>`;
  else if (over && !a) body = `<p class="ai-note">${esc(tx("gameOverShort"))}</p>`;
  else if (!a || !a.toby) body = `<p class="ai-note">${esc(tx("waitingAnalysis"))}</p>`;
  else body = `<p class="ai-note">${esc(G.coachNote[G.curFen] || tx("writing"))}</p>`;
  $("ai").classList.remove("hidden");
  setHtml("ai", tabs + `<div class="ai-body">${body}</div>`);
  if (!inLine && G.tab === "coach" && a && a.toby && !coach) requestCoach(a);
  if (!inLine && G.tab === "rating") requestByRating();

  renderMoves(f, ply);
}

function renderMoves(f, ply) {
  let h = "";
  f.moves.forEach((m, i) => {
    if (i % 2 === 0) h += `<span class="n">${i / 2 + 1}.</span>`;
    const tag = playedTag(f, i);
    const mark = MARK[tag] || "";
    h += `<span class="m${i + 1 === ply ? " cur" : ""}${mark ? " " + tag : ""}" data-p="${i + 1}">${esc(ps(m.san))}${mark}</span>`;
  });
  if (!f.moves.length) h = `<span class="n">${esc(tx("noMoves"))}</span>`;
  const box = $("moves");
  const atEnd = box.scrollTop + box.clientHeight >= box.scrollHeight - 30;
  setHtml("moves", h);
  const cur = box.querySelector(".cur");
  if (cur && (G.view != null || atEnd)) {  // scroll the move list only, never the page
    const top = cur.offsetTop - box.offsetTop, bottom = top + cur.offsetHeight;
    if (top < box.scrollTop) box.scrollTop = top - 4;
    else if (bottom > box.scrollTop + box.clientHeight) box.scrollTop = bottom - box.clientHeight + 4;
  }
}

/* ---------- board (Lichess' chessground) ---------- */
// Arrows, labels, last-move and check highlights are chessground's own, so the board looks and behaves as on
// Lichess. Human arrows: green / yellow / red by move class, width by probability; engine moves: a thin blue line on top.
const CLS_BRUSH = { good: "green", dubious: "yellow", mistake: "red" };
const GLYPH = { inaccuracy: ["?!", "#56b4e9"], mistake: ["?", "#e69f00"], blunder: ["??", "#df5353"], find: ["!", "#22ac38"] };  // Lichess colours
let cg = null, cgSig = "", cgShapeSig = "", cgKey = null, lastUserMove = 0;

const position = (fen) => Chess.fromSetup(parseFen(fen).unwrap()).unwrap();

function glyphSvg(tag) {  // Lichess-style glyph in the top-right corner of a square (square = 100x100 units)
  const [text, fill] = GLYPH[tag];
  return `<g transform="translate(71 -12) scale(0.4)"><circle cx="50" cy="50" r="50" fill="${fill}" stroke="#fff" stroke-width="8"/>` +
    `<text x="50" y="68" font-size="52" font-weight="700" font-family="'Noto Sans', Arial, sans-serif" text-anchor="middle" fill="#fff">${text}</text></g>`;
}

// Engine moves shown on the board: the best one and those almost as good (within cfg.engineClose of its win
// probability, Lichess' curve, from the mover's side), at most cfg.engineMax: the ones players of this rating are
// likeliest to choose.
function engineMoves(a) {
  const s = a && a.sf;
  if (!s || !s.best) return [];
  const lines = s.lines && s.lines.length ? s.lines : [{ uci: s.best, san: s.bestSan, cp: s.cp, mate: s.mate, wp: s.wp, pv: s.pv }];
  const white = G.curFen.split(" ")[1] === "w", mv = (l) => (white ? l.wp : 1 - l.wp);
  const tp = (u) => { const m = a.toby && a.toby.moves.find((x) => x.uci === u); return m ? m.p : 0; };
  const close = lines.slice(1).filter((l) => mv(lines[0]) - mv(l) <= (G.cfg.engineClose ?? 0.03)).sort((x, y) => tp(y.uci) - tp(x.uci));
  return [lines[0], ...close].slice(0, G.cfg.engineMax || 3);
}
// Shapes for chessground + G.arrowData (what a tap on an arrow explains). Human arrows (Toby): the three likeliest
// moves, plus the move stronger players prefer (↑) when it is not among them; labels ?! ? ?? / ↑.
// Human arrow widths, in 1/64 of a square (chessground lineWidth), in three steps by how many players of this
// rating choose the move (p): most of them (p >= ARROW_STEPS[0], forced or obvious), a normal move, or one that
// fewer than 1 in 10 find (p < ARROW_STEPS[1]). chessground's arrowhead is 4 line widths wide, so 16 is the widest
// line whose head stays within one square; 10 stays wider than an engine line with its white casing (~5/64), so an
// engine line drawn over it still shows the human arrow's colour on both sides.
const ARROW_W = [16, 13, 10];
const ARROW_STEPS = [0.5, 0.1];
const humanWidth = (p) => ((p || 0) >= ARROW_STEPS[0] ? ARROW_W[0] : (p || 0) >= ARROW_STEPS[1] ? ARROW_W[1] : ARROW_W[2]);
function boardShapes(a, lastUci, tag) {
  G.arrowData = [];
  const shapes = [];
  if (G.arrows && a) {
    const all = a.toby ? a.toby.moves : [];
    let shown = all.filter((m) => m.p >= 0.02).slice(0, 3);
    const up = all.find((m) => m.stronger);
    if (up && !shown.includes(up)) shown.push(up);
    const engAll = engineMoves(a);
    let eng = G.computer ? engAll : [];  // Computer off: no engine lines (nor their tap targets)
    // a move focused in the "by rating" graph: only its arrow (grey if Toby does not list it here)
    const focus = G.tab === "rating" && BYR.fen === G.curFen && BYR.focus;
    if (focus) {
      const fm = all.find((m) => m.uci === focus) || { uci: focus, p: 0.25, cls: null, only: true };
      shown = [fm];
      eng = eng.filter((e) => e.uci === focus);
    }
    // engine moves: thin blue lines with a white casing, all the same width, drawn by engineOnTop above everything
    // (also the human arrow of the same move and its label), while the thick coloured human arrows keep the visual
    // priority; each has its own small head, so moves along the same line stay apart
    G.engDraw = eng.map((e) => e.uci);
    eng.forEach((e) => {
      if (!shown.find((m) => m.uci === e.uci)) G.arrowData.push({ kind: "engine", uci: e.uci, line: e, best: e === engAll[0] });
    });
    // human arrows (Toby): width = how likely the move is, colour = its practical quality
    for (const m of [...shown].sort((x, y) => y.p - x.p)) {  // thinner arrows drawn last, on top
      const s = { orig: m.uci.slice(0, 2), dest: m.uci.slice(2, 4), brush: CLS_BRUSH[m.cls] || "grey",
        modifiers: { lineWidth: humanWidth(m.p) } };
      const label = m.mark ? MARK[m.mark] : m.stronger ? "↑" : null;
      if (label) s.label = { text: label };
      shapes.push(s);
      if (m.only) continue;  // a move only the graph knows: nothing to explain on a tap
      const i = engAll.findIndex((e) => e.uci === m.uci);
      G.arrowData.push({ kind: "human", uci: m.uci, m, line: i >= 0 ? engAll[i] : null, best: i === 0 });
    }
  }
  if (lastUci && GLYPH[tag]) shapes.push({ orig: lastUci.slice(2, 4), customSvg: { html: glyphSvg(tag) } });
  return shapes;
}

// Engine lines above everything else on the board, the labels of the human arrows (?! ↑) included: chessground
// draws arrows in one layer and labels in a higher one, so the engine lines go in a layer of their own above both
// (style.css .hb-engine-top). Board units as chessground's: viewBox -4..4, one square = 1.
function engineOnTop() {
  const shapes = $("board").querySelector("svg.cg-shapes");
  if (!shapes) return;
  let top = shapes.parentNode.querySelector("svg.hb-engine-top");
  if (!top) {
    top = document.createElementNS("http://www.w3.org/2000/svg", "svg");
    top.setAttribute("class", "hb-engine-top");
    shapes.parentNode.appendChild(top);
  }
  top.setAttribute("viewBox", shapes.getAttribute("viewBox") || "-4 -4 8 8");
  const flip = !!cg && cg.state.orientation === "black";
  const moves = G.arrows ? G.engDraw || [] : [];
  const sig = flip + moves.join();
  if (top.dataset.sig === sig) return;
  top.dataset.sig = sig;
  top.innerHTML = moves.map((u) => engineSvg(u, flip)).join("");
}
function sqXY(sq, flip) {
  const f = sq.charCodeAt(0) - 97, r = +sq[1] - 1;
  return flip ? [3.5 - f, r - 3.5] : [f - 3.5, 3.5 - r];
}
// One engine move: a blue line (0.045 of a square) with a white casing, as roads on a map, so it stays readable over
// any arrow or square, and a small filled head just short of the target square's centre. Softened (Lichess-like).
function engineSvg(uci, flip) {
  const [x1, y1] = sqXY(uci.slice(0, 2), flip), [x2, y2] = sqXY(uci.slice(2, 4), flip);
  const C = "#2563eb", lw = 0.045, casing = 0.035, hl = 0.26, hw = 0.13;
  const len = Math.hypot(x2 - x1, y2 - y1), ux = (x2 - x1) / len, uy = (y2 - y1) / len, nx = -uy, ny = ux;
  const T = len - 0.06, at = (s, n) => `${(x1 + ux * s + nx * n).toFixed(3)},${(y1 + uy * s + ny * n).toFixed(3)}`;
  const line = (w, c) => `<line x1="${x1}" y1="${y1}" x2="${(x1 + ux * (T - hl + 0.02)).toFixed(3)}" ` +
    `y2="${(y1 + uy * (T - hl + 0.02)).toFixed(3)}" stroke="${c}" stroke-width="${w}" stroke-linecap="round"/>`;
  const head = [at(T, 0), at(T - hl, hw), at(T - hl, -hw)].join(" ");
  return `<g opacity=".8"><g opacity=".85">${line(lw + casing, "#fff")}` +
    `<polygon points="${head}" fill="#fff" stroke="#fff" stroke-width=".05" stroke-linejoin="round"/></g>` +
    `${line(lw, C)}<polygon points="${head}" fill="${C}"/></g>`;
}
function drawBoard(fen, lastUci, shapes) {
  const pos = position(fen), turn = pos.turn;
  if (!cg) {
    cg = Chessground($("board"), {
      coordinates: true,
      animation: { enabled: true, duration: 200 },
      highlight: { lastMove: true, check: true },
      premovable: { enabled: false },
      movable: { free: false, showDests: true, events: { after: onUserMove } },
      drawable: { enabled: true, visible: true,
        brushes: { grey: { key: "gr", color: "#4a4a4a", opacity: 1, lineWidth: 10 } } },
    });
    // the engine layer above chessground's (engineOnTop) is rebuilt whenever chessground redraws its layers
    new MutationObserver(() => engineOnTop()).observe($("board"), { childList: true, subtree: true });
  }
  const sig = [fen, lastUci, G.flipped, G.cur].join("|");
  if (sig !== cgSig) {
    const sameGame = cgKey === G.cur;
    cgSig = sig; cgKey = G.cur;
    cg.set({
      fen, turnColor: turn, check: pos.isCheck(),
      orientation: G.flipped ? "black" : "white",
      lastMove: lastUci ? [lastUci.slice(0, 2), lastUci.slice(2, 4)] : undefined,
      animation: { enabled: sameGame },
      movable: { color: turn, dests: chessgroundDests(pos) },  // anyone can try moves: their own analysis
    });
  }
  const shSig = JSON.stringify(shapes);
  if (shSig !== cgShapeSig) { cgShapeSig = shSig; cg.setAutoShapes(shapes); }
  engineOnTop();  // engine moves can change while the human arrows stay the same
}

/* ---------- the viewer's own analysis (a side line from a game position) ---------- */
// G.vari = { base: game ply it starts from, line: [{uci, san, fen}], idx: plies of the line shown }
function onUserMove(orig, dest) {
  lastUserMove = Date.now();
  const f = G.full[G.cur];
  if (!f) return;
  const v = G.vari || { base: curPly(f), line: [], idx: 0 };
  const pos = position(v.idx ? v.line[v.idx - 1].fen : f.fens[v.base]);
  let uci = orig + dest;
  const piece = pos.board.get(parseSquare(orig));
  if (piece && piece.role === "pawn" && (dest[1] === "8" || dest[1] === "1")) uci += "q";  // auto-queen
  const move = normalizeMove(pos, parseUci(uci));
  if (!pos.isLegal(move)) { cgSig = ""; scheduleRender(); return; }
  const san = makeSan(pos, move);
  const side = castlingSide(pos, move);  // the server speaks standard UCI: castling as king two squares
  if (side) uci = orig + (side === "h" ? "g" : "c") + orig[1];
  $("bubble").classList.add("hidden");
  if (v.idx === 0 && f.moves[v.base] && f.moves[v.base].san === san) {  // the move that was played: follow the game
    G.vari = null; setView(v.base + 1); return;
  }
  pos.play(move);
  v.line = v.line.slice(0, v.idx);
  v.line.push({ uci, san, fen: makeFen(pos.toSetup()) });
  v.idx = v.line.length;
  if (!G.vari) { v.wasLive = G.view == null; G.vari = v; G.view = v.base; }  // freeze the game at the branch point while the viewer analyses
  scheduleRender();
}
// Ask the server for Stockfish on a position of the viewer's line (once per position). Viewers' lines get no Toby and
// no AI coach: a human model is only reliable in positions humans reach, and a viewer's experiment often is not one.
async function requestLine(f, v, idx) {
  const node = v.line[idx - 1];
  node.req = true;
  try {
    const r = await fetch("/api/line", { method: "POST", headers: { "Content-Type": "application/json" },
      body: JSON.stringify({ key: f.key, ply: v.base, moves: v.line.slice(0, idx).map((m) => m.uci) }) });
    const d = await r.json();
    if (d.busy) { node.busy = true; setTimeout(() => { node.req = false; node.busy = false; scheduleRender(); }, 5000); }
    else if (d.over) node.over = true;
    else node.a = { fen: d.fen, sf: d.sf, sfOnly: true };
  } catch (e) {
    node.busy = true;
  }
  scheduleRender();
}
function variText(v) {
  return v.line.map((m, i) => {
    const p = v.base + i, n = Math.floor(p / 2) + 1;
    const num = p % 2 === 0 ? `${n}.&nbsp;` : i === 0 ? `${n}...&nbsp;` : "";
    return `${num}<span class="vm${i + 1 === v.idx ? " cur" : ""}" data-i="${i + 1}">${esc(ps(m.san))}</span>`;
  }).join(" ");
}
function nav(d) {  // ‹ / › : inside the viewer's line, otherwise through the game
  const f = G.full[G.cur];
  if (!f) return;
  const v = G.vari;
  if (v && !(v.idx === 0 && d < 0)) {
    v.idx = Math.min(v.line.length, v.idx + d);
    $("bubble").classList.add("hidden");
    scheduleRender();
    return;
  }
  G.vari = null;
  setView(curPly(f) + d);
}

function drawBar(a) {
  const bar = $("bar");
  bar.classList.toggle("flipped", G.flipped);
  const t = a && a.toby, s = a && a.sf;
  bar.classList.toggle("na", !t);
  const [w, d, l] = t ? t.wdl : [0.5, 0, 0.5];
  $("bar-white").style.height = (w * 100).toFixed(1) + "%";
  $("bar-draw").style.height = (d * 100).toFixed(1) + "%";
  $("bar-black").style.height = (l * 100).toFixed(1) + "%";
  const mark = $("bar-sf");
  mark.style.display = s && G.computer ? "" : "none";
  if (s && G.computer) {
    // the bar's white part ends at W; compare engine win probability with W + D/2 (expected score)
    const y = G.flipped ? s.wp : 1 - s.wp;
    mark.style.top = `calc(${(y * 100).toFixed(1)}% - 1.5px)`;
  }
}

/* ---------- bubbles ---------- */
function showBubble(html, x, y) {
  const b = $("bubble"), box = $("board-box").getBoundingClientRect();
  b.innerHTML = html;
  b.classList.remove("hidden");
  const bw = b.offsetWidth, bh = b.offsetHeight;
  b.style.left = Math.max(4, Math.min(box.width - bw - 4, x - bw / 2)) + "px";
  b.style.top = (y - bh - 14 > 0 ? y - bh - 14 : y + 18) + "px";
}
// Practical chances in words under the board, and the engine's score as on Lichess (tap: the bar's bubble).
// Always the same row, with "…" for what is still being computed, so nothing under it moves when results arrive.
function chancesHtml(a, sfOnly) {
  const tb = a && a.toby, s = a && a.sf, wait = `<b class="wait" title="${esc(tx("analysing"))}">…</b>`;
  if (sfOnly) return `<span class="ev">${s ? fmtEval(s) : "…"}</span>`;  // a viewer's line: the engine's score only
  const v = (i) => (tb ? `<b>${pct(tb.wdl[i])}</b>` : wait);
  return `<span>${esc(tx("white"))} ${v(0)}</span><span>${esc(tx("draw"))} ${v(1)}</span><span>${esc(tx("black"))} ${v(2)}</span>` +
    `<span class="ev">${s ? fmtEval(s) : "…"}</span>`;
}
// The engine's line from the position on the board: 8 plies, numbered.
function lineHtml(line) {
  const parts = G.curFen.split(" ");
  let n = +parts[5] || 1, w = parts[1] === "w", h = "";
  (line.pv || []).slice(0, 8).forEach((san, i) => {
    if (w) h += `${n}.&nbsp;`; else if (i === 0) h += `${n}...&nbsp;`;
    h += `${esc(ps(san))} `;
    if (!w) n++;
    w = !w;
  });
  return `<div class="pv"><span class="muted">${esc(tx("engineLine"))} ${fmtEval(line)}:</span> ${h.trim()}</div>`;
}
function arrowBubble(d) {
  const f = G.full[G.cur], fen = G.curFen, white = fen.split(" ")[1] === "w";
  const mover = white ? f.white : f.black;
  const t = G.curA && G.curA.toby;
  // kept short: the move, how many players at this level choose it, engine tag, chances after it, the engine
  // line; the explanation follows when it arrives
  const eng = d.line ? `<span class="eng">${esc(tx(d.best ? "bestMove" : "closeMove"))} ${fmtEval(d.line)}</span>` : "";
  let m = d.m, share;
  if (d.kind === "engine") {
    // the engine move is not among the arrows: its real share from Toby's list, or an upper bound when the
    // list (the most likely moves only) does not reach it
    m = t && t.moves.find((x) => x.uci === d.uci);
    const minP = t && t.moves.length ? Math.min(...t.moves.map((x) => x.p)) : 0.02;
    share = m ? pct(m.p) : minP < 0.01 ? "&lt;1%" : `&lt;${Math.ceil(minP * 100)}%`;
  } else share = pct(m.p);
  const san = m ? m.san : d.line ? d.line.san : d.uci;
  let h = `<div class="bub-head"><b>${esc(ps(san))}</b> <span class="muted">${tx("ofPlayers", { p: share, elo: mover.elo_eff })}</span> ${eng}</div>`;
  if (m && m.wdl) h += wdlHtml(m.wdl, t && t.wdl, white);
  if (m && m.mark) h += `<div class="tagline">${esc(tx("markTag", { mark: MARK[m.mark], d: Math.round(m.drop * 100) }))}</div>`;
  const lv = t && t.level;
  if (m && m.stronger && lv) {
    const p = (dist) => { const x = dist.find((y) => y.uci === m.uci); return pct(x ? x.p : 0); };
    h += `<div class="tagline">${esc(tx("strongerTag", { elo: lv.strong, a: p(lv.distOwn), b: p(lv.distStrong) }))}</div>`;
  }
  // otherwise the move's own engine line: from Stockfish's lines or from the check of likely moves
  const sfl = (G.curA && G.curA.sf && G.curA.sf.lines) || [];
  const own = !d.line && m && (sfl.find((l) => l.uci === m.uci) || (t && t.sfCheck && t.sfCheck[m.uci]));
  if (d.line || own) h += lineHtml(d.line || own);
  return h;
}
/* ---------- panel under the board: AI coach | Moves by rating ---------- */
// Both are computed on request only, for the tab the viewer has open and the position on the board, so nothing
// is spent on positions nobody looks at. Requests wait a moment, so stepping quickly through moves asks nothing.
function byrBody() {
  const f = G.full[G.cur], v = G.vari;
  if (!f) return null;
  return v && v.idx ? { key: f.key, ply: v.base, moves: v.line.slice(0, v.idx).map((m) => m.uci) }
    : { key: f.key, ply: curPly(f), moves: [] };
}
async function postJson(url, body) {
  const r = await fetch(url, { method: "POST", headers: { "Content-Type": "application/json" }, body: JSON.stringify(body) });
  return r.json();
}
// AI coach text of the position: written by the server on the first request, then shared with every viewer.
function requestCoach(a) {
  const fen = G.curFen;
  if (G.coachReq[fen]) return;
  G.coachReq[fen] = true;
  setTimeout(async () => {
    if (G.curFen !== fen || G.tab !== "coach") { delete G.coachReq[fen]; return; }  // viewer moved on
    if (!G.coachReq[fen]) return;  // language changed meanwhile
    const body = { ...byrBody(), lang: G.lang }, k = llmKey();
    let note = null;
    try {
      const j = await postJson("/api/coach", body);
      if (j.text) a[k] = j;
      else if (j.notready) note = tx("waitingAnalysis");
      else if (j.limit) note = tx("coachLimit");
      else note = tx("coachOff");
    } catch (e) {
      note = tx("coachOff");
    }
    if (note) {
      G.coachNote[fen] = note;
      setTimeout(() => { delete G.coachReq[fen]; delete G.coachNote[fen]; }, 20000);  // allow a retry later
    }
    scheduleRender();
  }, 700);
}
// "Moves by rating" graph: Toby's move distribution for players rated 1000..2800, cached by the server per position.
const BYR = { fen: null, data: null, state: "idle", sel: null, focus: null };  // focus: uci of the move tapped in the graph
function requestByRating() {
  const fen = G.curFen;
  if (BYR.fen === fen) return;
  Object.assign(BYR, { fen, data: null, state: "loading", sel: null, focus: null });
  setTimeout(async () => {
    if (BYR.fen !== fen) return;
    if (G.curFen !== fen || G.tab !== "rating") { BYR.fen = null; return; }  // viewer moved on: ask again later
    try {
      const j = await postJson("/api/byrating", byrBody());
      if (BYR.fen !== fen) return;
      if (j.moves) Object.assign(BYR, { data: j, state: "ready" });
      else BYR.state = j.over ? "over" : "busy";
    } catch (e) {
      if (BYR.fen === fen) BYR.state = "busy";
    }
    if (BYR.state === "busy") setTimeout(() => { if (BYR.fen === fen && BYR.state === "busy") BYR.fen = null; }, 15000);
    scheduleRender();
  }, 500);
}
function onPanelClick(e) {
  const t = e.target.closest(".ai-tab");
  if (t) {
    G.tab = t.dataset.tab; setPref("tab", G.tab);
    scheduleRender(); return;
  }
  const svg = e.target.closest("svg.byr-svg");
  if (svg && BYR.data && BYR.fen === G.curFen) {
    // a move's line or name: focus on that move (again: back to all moves)
    const hit = e.target.closest("[data-uci]");
    if (hit) {
      BYR.focus = BYR.focus === hit.dataset.uci ? null : hit.dataset.uci;
      scheduleRender(); return;
    }
    // elsewhere: back to all moves, and the rating mark moves to the rating column nearest to the tap
    BYR.focus = null;
    const r = svg.getBoundingClientRect(), { W, L, R } = BYR;
    const x = (e.clientX - r.left) / r.width * W;
    const g = BYR.data.grid, i = Math.round((x - L) / ((W - L - R) / (g.length - 1)));
    BYR.sel = Math.max(0, Math.min(g.length - 1, i));
    scheduleRender();
  }
}
const BYR_SHADES = { "#15781B": ["#5cb85c", "#0b4f10"], "#e68f00": ["#b36b00", "#f2b84b"], "#c0392b": ["#e57373", "#7d1f16"], "#8a8a8a": ["#bbbbbb", "#555555"], "#3b6fd6": ["#7da2ea", "#1d3f8a"] };
function byrColour(uci) {
  const a = G.curA, sf = a && a.sf;
  if (G.computer && sf && sf.best === uci) return "#3b6fd6";
  const m = a && a.toby && a.toby.moves.find((x) => x.uci === uci);
  return m && m.cls === "mistake" ? "#c0392b" : m && m.cls === "dubious" ? "#e68f00" : m && m.cls === "good" ? "#15781B" : "#8a8a8a";
}
// Label positions (y = the label's middle) moved apart by at least gap and kept between lo and hi: pushed down
// past their neighbours, then back up from hi if they ran over; with too many to fit, the gap shrinks.
function byrSpread(items, lo, hi, gap) {
  const v = items.slice().sort((a, b) => a.y - b.y);
  if (v.length > 1) gap = Math.min(gap, (hi - lo) / (v.length - 1));
  v.forEach((x, k) => (x.y = Math.max(lo, Math.min(hi, x.y), k ? v[k - 1].y + gap : lo)));
  for (let k = v.length - 1; k >= 0; k--) v[k].y = Math.min(v[k].y, k < v.length - 1 ? v[k + 1].y - gap : hi);
  return v;
}
function byRatingHtml() {
  const f = G.full[G.cur];
  const whiteToMove = G.curFen.split(" ")[1] === "w";
  const mover = f && (whiteToMove ? f.white : f.black), opp = f && (whiteToMove ? f.black : f.white);
  let h = `<div class="byr-sub muted">${esc(tx("byrSub"))}</div>`;
  if (BYR.fen !== G.curFen || BYR.state === "loading") return h + `<p class="ai-note">${esc(tx("calculating"))}</p>`;
  if (BYR.state === "over") return h + `<p class="ai-note">${esc(tx("byrOver"))}</p>`;
  if (BYR.state !== "ready") return h + `<p class="ai-note">${esc(tx("byrBusy"))}</p>`;
  const { grid, moves } = BYR.data;
  if (!moves.length) return h + `<p class="ai-note">${esc(tx("byrNone"))}</p>`;
  // drawn at the panel's real width (1 unit = 1 px), so the text stays readable in a narrow column
  const box = $("ai"), W = Math.max(280, Math.min(640, Math.round((box.clientWidth || 360) - 26)));
  const H = Math.round(Math.max(200, Math.min(280, W * 0.62))), L = 40, R = 70, T = 18, B = 26;
  Object.assign(BYR, { W, L, R });
  const max = Math.min(1, Math.max(0.2, Math.ceil(Math.max(...moves.flatMap((m) => m.ps)) * 10 + 0.5) / 10));
  const X = (i) => L + i * (W - L - R) / (grid.length - 1);
  const xr = (elo) => L + (Math.max(grid[0], Math.min(grid[grid.length - 1], elo)) - grid[0]) / (grid[grid.length - 1] - grid[0]) * (W - L - R);
  const Y = (p) => T + (1 - p / max) * (H - T - B);
  let s = "";
  for (let k = 0; k <= max * 10 + 1e-9; k += max > 0.5 ? 2 : 1) {  // horizontal grid
    const p = k / 10;
    s += `<line x1="${L}" x2="${W - R}" y1="${Y(p)}" y2="${Y(p)}" class="byr-grid"/><text x="${L - 6}" y="${Y(p) + 4}" text-anchor="end" class="byr-ax">${Math.round(p * 100)}%</text>`;
  }
  grid.forEach((elo, i) => { if ((i % 2 === 0 && i < grid.length - 2) || i === grid.length - 1) s += `<text x="${X(i)}" y="${H - 8}" text-anchor="middle" class="byr-ax">${elo}</text>`; });
  // the opponent (thin) and the player to move (marked) on the rating axis
  if (opp && opp.elo_eff) s += `<line x1="${xr(opp.elo_eff)}" x2="${xr(opp.elo_eff)}" y1="${T}" y2="${H - B}" class="byr-opp"/>`;
  const moverElo = mover && mover.elo_eff;
  const sel = BYR.sel != null ? BYR.sel : null;
  const markX = sel != null ? X(sel) : moverElo ? xr(moverElo) : null;
  if (markX != null) s += `<line x1="${markX}" x2="${markX}" y1="${T}" y2="${H - B}" class="byr-mark"/>` +
    `<text x="${markX}" y="${T - 3}" text-anchor="middle" class="byr-ax">${sel != null ? grid[sel] : "~" + moverElo}</text>`;
  // lines, thicker for moves that are the most likely somewhere; labels at the right end, spread apart
  const peak = moves.map((m) => Math.max(...m.ps));
  const top = Math.max(...peak);
  const ends = byrSpread(moves.map((m, i) => ({ i, y: Y(m.ps[m.ps.length - 1]) })), T + 4, H - B, 17);
  const labelY = {}; ends.forEach((e) => (labelY[e.i] = e.y));
  const valAt = (m) => {  // value at the marked rating (interpolated)
    if (sel != null) return m.ps[sel];
    const e = Math.max(grid[0], Math.min(grid[grid.length - 1], moverElo)), j = Math.min(grid.length - 2, Math.floor((e - grid[0]) / 200));
    const t = (e - grid[j]) / 200; return m.ps[j] * (1 - t) + m.ps[j + 1] * t;
  };
  const used = {};
  const colourOf = moves.map((m) => {  // same class twice: a different shade, so the lines stay apart
    const base = byrColour(m.uci), n = used[base] = (used[base] || 0) + 1;
    return n === 1 ? base : (BYR_SHADES[base] || [])[(n - 2) % 2] || base;
  });
  // focus on one move (tapped): the others fade, its line gets its percentages along the way
  const fi = moves.findIndex((m) => m.uci === BYR.focus);
  if (fi < 0) BYR.focus = null;
  const order = moves.map((m, i) => i).filter((i) => i !== fi).concat(fi >= 0 ? [fi] : []);  // focused one on top
  order.forEach((i) => {
    const m = moves[i], c = colourOf[i], faded = fi >= 0 && i !== fi;
    const wdt = i === fi ? 4.5 : peak[i] >= top * 0.6 ? 3.5 : 2;
    const pts = m.ps.map((p, k) => `${X(k).toFixed(1)},${Y(p).toFixed(1)}`).join(" ");
    s += `<g${faded ? ' opacity=".18"' : ""}>`;
    if (fi < 0 || i === fi) s += `<polygon points="${X(0)},${Y(0)} ${pts} ${X(grid.length - 1)},${Y(0)}" fill="${c}" opacity="${i === fi ? ".14" : ".07"}"/>`;
    s += `<polyline points="${pts}" fill="none" stroke="${c}" stroke-width="${wdt}" stroke-linejoin="round" stroke-linecap="round"/>`;
    if (markX != null && !faded) s += `<circle cx="${markX}" cy="${Y(valAt(m))}" r="3.5" fill="${c}"/>`;
    s += `</g>`;
    // tap targets: a wide invisible stroke along the line, and the name
    s += `<polyline points="${pts}" class="byr-hit" data-uci="${m.uci}"/>`;
    s += `<text x="${W - R + 6}" y="${labelY[i] + 4}" class="byr-lab${faded ? " faded" : ""}" fill="${c}" data-uci="${m.uci}">${esc(ps(m.san))}</text>`;
  });
  if (fi >= 0) {  // the focused move's percentage at every other rating, above the line (below it near the top)
    const m = moves[fi];
    grid.forEach((elo, k) => {
      if (k % 2 || (markX != null && Math.abs(X(k) - markX) < 16)) return;
      const y = Y(m.ps[k]), up = y - 9 > T + 4;
      const anchor = k === 0 ? "start" : k === grid.length - 1 ? "end" : "middle";  // the ends stay off the axis
      s += `<text x="${X(k)}" y="${(up ? y - 8 : y + 16).toFixed(1)}" text-anchor="${anchor}" class="byr-val" fill="${colourOf[fi]}">${pct(m.ps[k])}</text>`;
    });
  }
  // the percentage of each move where it crosses the marked rating (moves under 1% are left unlabelled), beside
  // the mark on the side with more room, spread apart so they do not overlap; with a focus, only that move's
  if (markX != null) {
    const right = markX < (L + W - R) / 2, gap = 15;
    const vals = byrSpread(moves.map((m, i) => ({ i, p: valAt(m), y: Y(valAt(m)) }))
      .filter((v) => v.p >= 0.01 && (fi < 0 || v.i === fi)), T + 6, H - B - 4, gap);
    vals.forEach((v) => {
      s += `<text x="${markX + (right ? 7 : -7)}" y="${(v.y + 4).toFixed(1)}" text-anchor="${right ? "start" : "end"}" ` +
        `class="byr-val" fill="${colourOf[v.i]}">${pct(v.p)}</text>`;
    });
  }
  h += `<svg class="byr-svg" viewBox="0 0 ${W} ${H}" role="img" aria-label="Moves by rating">${s}</svg>`;
  if (fi >= 0) h += `<div class="byr-focus">${byrFocusText(moves, fi, grid, colourOf[fi])}</div>`;
  return h;
}
// One line on the focused move: how often it is played at the lowest and the highest rating, and where it is the
// likeliest move (or where it is played most).
function byrFocusText(moves, fi, grid, colour) {
  const m = moves[fi], last = grid.length - 1;
  const topAt = grid.map((_, k) => moves.every((o) => o.ps[k] <= m.ps[k]));
  const first = topAt.indexOf(true), lastTop = topAt.lastIndexOf(true);
  let where;
  if (first === 0 && lastTop === last) where = tx("byrTopAll");
  else if (first >= 0) where = first === lastTop ? tx("byrTopAt", { r: grid[first] })
    : tx("byrTopRange", { from: grid[first], to: grid[lastTop] });
  else {
    const k = m.ps.indexOf(Math.max(...m.ps));
    where = tx("byrPeak", { r: grid[k], p: pct(m.ps[k]) });
  }
  return `<b style="color:${colour}">${esc(ps(m.san))}</b> ` +
    esc(tx("byrFrom", { a: pct(m.ps[0]), r0: grid[0], b: pct(m.ps[last]), r1: grid[last] })) + `, ${esc(where)}`;
}
// Practical chances after a move: a small White / draw / Black bar and the change against the position now,
// coloured from the point of view of the player making the move (green = better for them).
function wdlHtml(after, now, whiteMoves) {
  const seg = (x, cls) => `<i class="${cls}" style="width:${(x * 100).toFixed(1)}%"></i>`;
  const cell = (label, i) => {
    let delta = "";
    if (now) {
      const dv = Math.round((after[i] - now[i]) * 100);
      const good = i === 1 ? 0 : (i === 0) === whiteMoves ? Math.sign(dv) : -Math.sign(dv);
      if (dv) delta = ` <span class="dl ${good > 0 ? "up" : good < 0 ? "down" : ""}">${dv > 0 ? "+" : "−"}${Math.abs(dv)}</span>`;
    }
    return `<span class="c"><small>${label}</small> ${pct(after[i])}${delta}</span>`;
  };
  return `<div class="wdl"><div class="wdl-bar">${seg(after[0], "w")}${seg(after[1], "d")}${seg(after[2], "b")}</div>` +
    `<div class="wdl-nums">${cell(esc(tx("white")), 0)}${cell(esc(tx("draw")), 1)}${cell(esc(tx("black")), 2)}</div></div>`;
}
// Arrows under a tap: all arrows ending on the tapped square, else the arrow whose shaft is nearest (board units).
function sqCentre(sq) {
  const f = sq.charCodeAt(0) - 97, r = +sq[1] - 1;
  return [(G.flipped ? 7 - f : f) + 0.5, (G.flipped ? r : 7 - r) + 0.5];
}
function segDist([px, py], [x1, y1], [x2, y2]) {
  const dx = x2 - x1, dy = y2 - y1, t = Math.max(0, Math.min(1, ((px - x1) * dx + (py - y1) * dy) / (dx * dx + dy * dy)));
  return Math.hypot(px - x1 - t * dx, py - y1 - t * dy);
}
function arrowsAt(e) {
  const r = $("board").getBoundingClientRect();
  const x = (e.clientX - r.left) / r.width * 8, y = (e.clientY - r.top) / r.height * 8;
  if (x < 0 || x >= 8 || y < 0 || y >= 8) return [];
  const fx = Math.floor(x), fy = Math.floor(y);
  const sq = String.fromCharCode(97 + (G.flipped ? 7 - fx : fx)) + (G.flipped ? fy + 1 : 8 - fy);
  const onDest = (G.arrowData || []).filter((d) => d.uci.slice(2, 4) === sq);
  if (onDest.length) return onDest.sort((d1, d2) => (d2.m ? d2.m.p : 0) - (d1.m ? d1.m.p : 0));
  let best = null, bd = 0.3;
  for (const d of G.arrowData || []) {
    const dist = segDist([x, y], sqCentre(d.uci.slice(0, 2)), sqCentre(d.uci.slice(2, 4)));
    if (dist < bd) { bd = dist; best = d; }
  }
  return best ? [best] : [];
}
/* tapped arrows: numbers at once, the AI explanation of the move when it arrives (written on request) */
const explainKey = (d) => G.curFen + "|" + explKey(d.uci);
function explanationHtml(d) {
  const stored = G.curA && G.curA.explain && G.curA.explain[explKey(d.uci)];
  const e = stored ? { text: stored } : G.explain[explainKey(d)];
  if (!e || e.pending) return `<div class="expl muted">${esc(tx("explaining"))}</div>`;
  return e.text ? `<div class="expl">${aiHtml(e.text)}</div>` : e.note ? `<div class="expl muted">${esc(e.note)}</div>` : "";
}
function openArrowBubble(ds, x, y) {
  const ctx = { ds, x, y, fen: G.curFen };
  G.bubbleCtx = ctx;
  const draw = (first) => {
    // redraw only while this bubble is still open on the same position
    if (G.bubbleCtx !== ctx || G.curFen !== ctx.fen || (!first && $("bubble").classList.contains("hidden"))) return;
    const expl = (d) => (G.curA && G.curA.sfOnly ? "" : explanationHtml(d));
    showBubble(ds.map((d) => arrowBubble(d) + expl(d)).join('<hr class="bub-sep">'), x, y);
  };
  draw(true);
  if (G.curA && G.curA.sfOnly) return;  // a viewer's line: no AI explanations
  for (const d of ds) requestExplain(d).then(() => draw(false));
}
async function requestExplain(d) {
  const k = explainKey(d), f = G.full[G.cur];
  if (!f || (G.curA && G.curA.explain && G.curA.explain[explKey(d.uci)]) || G.explain[k]) return;
  G.explain[k] = { pending: true };
  const v = G.vari;
  const body = v ? { key: f.key, ply: v.base, moves: v.line.slice(0, v.idx).map((m) => m.uci), uci: d.uci, lang: G.lang }
    : { key: f.key, ply: curPly(f), moves: [], uci: d.uci, lang: G.lang };
  let res;
  try {
    const r = await fetch("/api/explain", { method: "POST", headers: { "Content-Type": "application/json" }, body: JSON.stringify(body) });
    const j = await r.json();
    if (j.text) res = { text: j.text };
    else if (j.notready) res = { note: tx("explNotReady") };
    else if (j.limit) res = { note: tx("explLimit") };
    else res = { note: tx("explOff") };
  } catch (e) {
    res = { note: tx("explOff") };
  }
  G.explain[k] = res;
  if (!res.text) setTimeout(() => { if (G.explain[k] === res) delete G.explain[k]; }, 20000);  // allow a retry later
}
// Tap on the bar: the numbers of the position, then an AI explanation of why they are what they are
// (written on request, stored like move explanations under the key "position").
const POS = { uci: "position" };
function barBubble() {
  const f = G.full[G.cur];
  const a = G.curA;  // analysis of the position on the board (game or the viewer's line)
  if (!f || !a) return;
  const ctx = { bar: true, fen: G.curFen };
  G.bubbleCtx = ctx;
  const draw = (first) => {
    if (G.bubbleCtx !== ctx || G.curFen !== ctx.fen || (!first && $("bubble").classList.contains("hidden"))) return;
    let h = `<b>${esc(tx("practicalChances"))}</b>`;
    if (a.toby) h += `<br>${esc(tx("white"))} ${pct(a.toby.wdl[0])} · ${esc(tx("draw"))} ${pct(a.toby.wdl[1])} · ${esc(tx("black"))} ${pct(a.toby.wdl[2])}<br><small>${esc(tx("forThese"))}</small>`;
    else h += `<br>${esc(tx(a.sfOnly ? "lineNote" : "coming"))}`;
    if (a.sf) h += `<br><span style="color:#8fb0ff">▬</span> ${esc(tx("bestPlay", { e: fmtEval(a.sf), m: ps(a.sf.bestSan) }))}`;
    if (a.toby) h += `<br>${esc(tx("chanceMistake", { p: pct(a.toby.mine) }))}`;
    if (a.toby) h += explanationHtml(POS);
    showBubble(h, 20, 30);
  };
  draw(true);
  if (a.toby) requestExplain(POS).then(() => draw(false));
}

/* ---------- render + events ---------- */
function render() {
  renderOverview();
  const inGame = !!G.cur;
  $("game").classList.toggle("hidden", !inGame);
  if (!listBeside()) $("overview").classList.toggle("hidden", inGame);
  if (inGame) renderGame();
  syncSub();
}

function bind() {
  $("groups").addEventListener("click", (e) => {
    const b = e.target.closest("button"); if (!b) return;
    G.group = b.dataset.g; setPref("group", G.group);
    G.query = ""; $("search").value = ""; scheduleRender();
  });
  $("search").addEventListener("input", (e) => { G.query = e.target.value.trim(); scheduleRender(); });
  $("list").addEventListener("click", (e) => {
    const li = e.target.closest("li"); if (!li) return;
    G.ctx = G.listKeys.slice(); G.view = null; openGame(li.dataset.k);
  });
  $("fav-strip").addEventListener("click", (e) => {
    const c = e.target.closest(".card"); if (!c) return;
    G.ctx = followedKeys(); G.view = null; openGame(c.dataset.k);
  });
  $("langs").addEventListener("click", (e) => {
    const b = e.target.closest("button"); if (!b || b.dataset.l === G.lang) return;
    setPref("lang", b.dataset.l);
    loadLang(b.dataset.l);
  });
  // ☆ next to a player's name: follow that player (their games appear under "Following")
  const onStar = (e) => {
    const b = e.target.closest(".pstar"); if (!b) return;
    const id = b.dataset.pid;
    G.followP.has(id) ? G.followP.delete(id) : G.followP.add(id);
    setPref("followP", JSON.stringify([...G.followP]));
    scheduleRender();
  };
  $("p-top").addEventListener("click", onStar);
  $("p-bottom").addEventListener("click", onStar);
  $("back").addEventListener("click", closeGame);
  $("prev-game").addEventListener("click", () => stepGame(-1));
  $("next-game").addEventListener("click", () => stepGame(1));
  const f = () => G.full[G.cur];
  $("first").addEventListener("click", () => f() && setView(0));
  $("prev").addEventListener("click", () => nav(-1));
  $("next").addEventListener("click", () => nav(1));
  $("live").addEventListener("click", () => { G.view = null; G.vari = null; $("bubble").classList.add("hidden"); scheduleRender(); });
  $("state").addEventListener("click", (e) => {
    if (e.target.id === "vari-exit") {
      if (G.vari && G.vari.wasLive) G.view = null;  // back to following the game live
      G.vari = null; scheduleRender(); return;
    }
    const m = e.target.closest(".vm");
    if (m && G.vari) { G.vari.idx = +m.dataset.i; scheduleRender(); }
  });
  $("flip").addEventListener("click", () => { G.flipped = !G.flipped; scheduleRender(); });
  const comp = $("computer");
  const showComputer = () => { comp.checked = G.computer; $("game").classList.toggle("nocomp", !G.computer); };
  showComputer();
  comp.addEventListener("change", () => {
    G.computer = comp.checked; saveComputer(G.computer); showComputer();
    $("bubble").classList.add("hidden");  // a bubble of an engine line that is no longer drawn
    scheduleRender();
  });
  $("moves").addEventListener("click", (e) => { const m = e.target.closest(".m"); if (m) setView(+m.dataset.p); });
  $("bar").addEventListener("click", barBubble);
  $("chances").addEventListener("click", (e) => { e.stopPropagation(); barBubble(); });
  $("ai").addEventListener("click", onPanelClick);
  // an open bubble closes with a tap anywhere; a tap on the board or the bar then only closes it (no new bubble)
  document.addEventListener("click", (e) => {
    const b = $("bubble");
    if (b.classList.contains("hidden") || e.target.closest("#bubble")) return;
    b.classList.add("hidden");
    if (e.target.closest("#board-box, #bar, #chances")) e.stopPropagation();
  }, true);
  // board: tap an arrow for its numbers; swipe for moves
  const box = $("board-box");
  box.addEventListener("click", (e) => {
    if (e.target.closest("#bubble")) return;  // taps inside the bubble are not taps on the board
    // a tap that selected a piece or just made a move is chessground's, not a question about an arrow
    if ((cg && cg.state.selected) || Date.now() - lastUserMove < 400) { $("bubble").classList.add("hidden"); return; }
    const ds = arrowsAt(e);
    if (!ds.length) { $("bubble").classList.add("hidden"); return; }
    const r = box.getBoundingClientRect();
    openArrowBubble(ds, e.clientX - r.left, e.clientY - r.top);
  });
  // swipe left / right for moves, unless the touch starts on a piece that can be moved
  let sx = null, sy = null;
  box.addEventListener("touchstart", (e) => {
    const t = e.touches[0], k = cg && cg.getKeyAtDomPos([t.clientX, t.clientY]);
    const p = k && cg.state.pieces.get(k);
    if (p && p.color === cg.state.turnColor) { sx = null; return; }
    sx = t.clientX; sy = t.clientY;
  }, { passive: true });
  box.addEventListener("touchend", (e) => {
    if (sx == null || !f()) return;
    const dx = e.changedTouches[0].clientX - sx, dy = e.changedTouches[0].clientY - sy;
    sx = null;
    if (Math.abs(dx) > 45 && Math.abs(dx) > 1.5 * Math.abs(dy)) nav(dx < 0 ? 1 : -1);
  });
  document.addEventListener("keydown", (e) => {
    if (!G.cur || e.target.tagName === "INPUT") return;
    if (e.key === "ArrowLeft") nav(-1);
    if (e.key === "ArrowRight") nav(1);
  });
  window.addEventListener("popstate", routeFromHash);
  window.addEventListener("resize", scheduleRender);
}
function routeFromHash() {
  const k = decodeURIComponent(location.hash.slice(1));
  if (k) { G.view = null; openGame(k, false); } else { G.cur = null; scheduleRender(); }
}

bind();
loadLang(pickLang()).then(() => { connect(); routeFromHash(); });
setInterval(() => { if (G.cur && G.clockRunning) scheduleRender(); }, 1000);
