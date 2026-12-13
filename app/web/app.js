/* HumanBoard widget: overview of games (by round and group) + game screen with the analysis drawn on the board.
   Data: GET /api/round/{n}, GET /api/game/{key}, and one SSE stream /events (snapshot, rounds, game, analysis,
   broadcast). */
import { Chessground } from "./vendor/chessground/chessground.min.js";
import { Chess, normalizeMove, castlingSide } from "./vendor/chessops/chess.js";
import { parseFen, makeFen } from "./vendor/chessops/fen.js";
import { chessgroundDests } from "./vendor/chessops/compat.js";
import { makeSan } from "./vendor/chessops/san.js";
import { parseUci, parseSquare } from "./vendor/chessops/util.js";
// viewer's preferences (keys hb.*)
const pref = (k) => localStorage.getItem("hb." + k);
const setPref = (k, v) => localStorage.setItem("hb." + k, v);

const $ = (id) => document.getElementById(id);
const G = {
  games: {},          // key -> summary (meta + latest practical chances), of the rounds loaded
  full: {},           // key -> full game (moves, fens, analysis) for games the viewer opened
  cfg: { glow: 0.25 },
  broadcasts: [],
  rounds: [],         // [{n, name, status, startsAt}] from the server
  liveRound: null,    // the tournament's current round (the server says which)
  round: null,        // the round the list shows
  roundPinned: false, // the viewer picked another round than the current one (else the list follows the current)
  roundLoaded: {},    // n -> true when that round's rows are in G.games
  group: pref("group") || null,
  lang: "en", T: {}, EN: {},  // interface language and its texts (web/i18n/<code>.json)
  query: "",
  ctx: [],            // keys for the ‹ › game arrows (list the viewer came from)
  cur: null,          // open game key
  view: null,         // viewed ply; null = follow live
  vari: null,         // the viewer's own line from a game position (see onUserMove): no analysis
  skew: 0,            // server time minus browser time (s)
  clockRunning: false,
  tab: pref("tab") === "rating" ? "rating" : "coach",  // panel under the board
  coachNote: {},      // fen -> note while the AI coach text is not available
  coachReq: {},       // fen -> true while the AI coach text is requested
  loading: {},        // key -> events held while the game is being loaded
  flipped: false,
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
  G.coachReq = {}; G.coachNote = {};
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
const coachKey = () => (G.lang === "en" ? "coach" : "coach_" + G.lang);  // coach text of the position, per language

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
// AI text: the first sentence (the coach's headline) in bold, moves in bold everywhere
// ("3...a6" is not a sentence end: a full stop ends a sentence only before a space). Texts without a headline
// (forms "note" and "quiet") get no bold sentence.
function aiHtml(text, lead = true) {
  const m = lead && text.match(/^([\s\S]+?[.!?])\s+([\s\S]+)$/);
  return m ? `<strong class="ai-lead">${sanBold(esc(m[1]))}</strong> ${sanBold(esc(m[2]))}` : sanBold(esc(text));
}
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
function playerHtml(p, compact) {
  if (!p) return "";
  const ti = p.title ? `<b class="title">${esc(p.title)}</b> ` : "";
  const r = p.elo ? p.elo : `<span title="${esc(tx("unrTitle", { elo: p.elo_eff }))}">${esc(tx("unr"))}</span>`;
  // room for the name: the line minus title and rating
  const fixed = (p.title ? textW(p.title + " ", "700 14px") : 0) + textW(" " + (p.elo || tx("unr")), "11.7px") + 2;
  const nm = compact ? `<span title="${esc(p.name)}">${esc(nameFits(p.name, compact - fixed))}</span>` : esc(p.name);
  return `${ti}${nm} <small>${r}</small>`;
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
// the games of the round the list shows, by group and board
function gameKeysSorted() {
  return Object.values(G.games).filter((g) => g.round === G.round)
    .sort((a, b) => a.group.localeCompare(b.group) || a.board - b.board).map((g) => g.key);
}

/* ---------- move quality (arrows, tags) ---------- */
// Mark of the move played from ply p (the move leading to ply p+1), on the scale of practical chances, computed by
// the server (grading.grade): ?! ? ?? by how much of the expected score the move gives away compared with the
// best likely move (Toby's t.best); ! and !! for a move that keeps the chances and scores clearly more than what players
// of this rating manage here on average. Never from Stockfish.
const MARK = { inaccuracy: "?!", mistake: "?", blunder: "??", very_good: "!", excellent: "!!" };
const MARK_ICON = { blunder: "😱", mistake: "😬", very_good: "💡", excellent: "💎" };  // key moments; an inaccuracy stays calm
// One colour per mark everywhere (style.css --m-*): read once, for the SVG drawn on the board and in the graph.
const MCOL = (() => {
  const cs = getComputedStyle(document.documentElement), v = (k, d) => (cs.getPropertyValue(k) || "").trim() || d;
  return { blunder: v("--m-blunder", "#d32f2f"), mistake: v("--m-mistake", "#ef6c00"), inaccuracy: v("--m-inaccuracy", "#f2b600"),
    good: v("--m-good", "#6b7280"), very_good: v("--m-very-good", "#22ac38"), excellent: v("--m-excellent", "#14b8a6"),
    first: v("--m-first", "#9aa5b1") };
})();
const markBadge = (mark) => (MARK[mark] ? `<i class="mk ${mark}">${MARK[mark]}</i>` : "");
// the played move as Toby values it: once the next position is analysed, from Toby's chances there (toby.played);
// until then from its value in Toby's list of moves from this position, if it is there
function playedMove(game, p) {
  const a = game.analysis[p], mv = game.moves[p];
  if (!a || !a.toby || !mv || a.fen !== game.fens[p]) return null;
  const pl = a.toby.played;
  return pl && pl.uci === mv.uci ? pl : a.toby.moves.find((x) => x.uci === mv.uci) || null;
}
function playedTag(game, p) {
  const m = playedMove(game, p);
  return m && m.drop != null && MARK[m.mark] ? m.mark : null;
}

/* ---------- SSE ---------- */
let es = null;
function connect() {
  es = new EventSource("/events");
  es.addEventListener("open", () => setConn("ok", "live"));
  es.addEventListener("error", () => setConn("bad", "reconnecting"));
  // on (re)connecting: the rounds and the current round's games; another round the viewer shows is loaded again
  es.addEventListener("snapshot", (e) => {
    const d = JSON.parse(e.data);
    G.games = {}; G.roundLoaded = {};
    G.rounds = d.rounds || []; G.liveRound = d.current ?? null;
    for (const g of d.games) G.games[g.key] = g;
    G.roundLoaded[G.liveRound] = true;
    if (!G.roundPinned || G.round == null) G.round = G.liveRound;
    G.broadcasts = d.broadcasts || [];
    if (d.serverTime) G.skew = d.serverTime - Date.now() / 1000;  // server clock minus ours, for running clocks
    if (d.cfg) G.cfg = { ...G.cfg, ...d.cfg };
    G.full = {};
    if (G.round !== G.liveRound) loadRound(G.round);
    if (G.cur) openGame(G.cur, false);
    else if (listBeside() && !G.autoOpened && d.games.length && G.round === G.liveRound) {
      // wide screens show the list beside the board: open the first game of the first group rather than leave
      // the board empty (once; the address stays without a game, so going back still shows the list alone)
      G.autoOpened = true;
      openGame(gameKeysSorted()[0], false);
    }
    scheduleRender();
  });
  // a round started or ended: a viewer on the current round moves on with it
  es.addEventListener("rounds", (e) => {
    const d = JSON.parse(e.data);
    G.rounds = d.rounds || [];
    if (d.current !== G.liveRound) {
      G.liveRound = d.current;
      if (!G.roundPinned) selectRound(d.current);
      else G.roundPinned = G.round !== G.liveRound;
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
// A page kept in the back-forward cache would keep its stream open; over HTTP/1.1 a browser has only 6 connections
// per server, so a few such pages left new requests waiting for ever ("Loading…"). Closed on leaving, opened again
// (with a fresh snapshot) on coming back.
window.addEventListener("pagehide", () => { if (es) { es.close(); es = null; sseId = null; } });
window.addEventListener("pageshow", (e) => { if (e.persisted && !es) connect(); });
// The server sends each client only what its screen shows: rows of the listed group (all while searching) in the
// round shown, and everything about the open game. Sent again whenever that changes.
let sseId = null, subSig = "";
function subscription() {
  const listShown = !G.cur || listBeside();
  const rows = !listShown ? [] : G.query || !G.group ? ["*"] : [G.group];
  // view: the ply on the board (null = the game's current position): analysed next if it is not yet
  return { rows, round: G.round, game: G.cur, view: G.cur ? G.view : null };
}
// The rows of round n (the current round's come with the snapshot).
async function loadRound(n) {
  if (n == null || G.roundLoaded[n]) return;
  G.roundLoaded[n] = "loading";
  try {
    const r = await fetch(`/api/round/${n}`);
    if (!r.ok) throw new Error(r.status);
    const d = await r.json();
    for (const g of d.games) G.games[g.key] = Object.assign(G.games[g.key] || {}, g);
    G.roundLoaded[n] = true;
  } catch (e) {
    delete G.roundLoaded[n];
  }
  scheduleRender();
}
function selectRound(n) {
  if (n == null) return;
  G.round = n;
  G.roundPinned = n !== G.liveRound;
  loadRound(n);
  scheduleRender();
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

// practical chances of a game's latest analysed position, for its row in the list
function rowChances(d) {
  const s = G.games[d.key];
  if (s && d.stage === "toby" && d.data.wdl && (!s.chances || s.chances.ply <= d.ply)) s.chances = { ply: d.ply, wdl: d.data.wdl };
}
function onRowAnalysis(d) { rowChances(d); scheduleRender(); }
function onAnalysis(d) {
  if (!G.full[d.key] && G.loading[d.key]) { G.loading[d.key].push(["analysis", d]); return; }
  rowChances(d);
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
  renderRounds();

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
  const none = gameKeysSorted().length === 0;
  $("empty").classList.toggle("hidden", !none);
  $("empty").textContent = tx(G.roundLoaded[G.round] === "loading" ? "loading" : G.broadcasts.length || G.rounds.length ? "roundNotStarted" : "connectingDots");
  $("conn-text").textContent = tx(connState[1]);
}
// The round: a plain dropdown (the system's own picker on phones) above the groups, with the rounds played so far,
// the newest on top (viewers mostly want the current or the previous one). Rounds not started are not listed, except
// the next one while viewers wait for it ("starts today at 15:00"), which cannot be picked. Works for any number of
// rounds. Viewing an earlier round: a line with "Back to the live round".
const played = () => G.rounds.filter((r) => r.status !== "upcoming").sort((a, b) => b.n - a.n);
function nextRound() {  // the round viewers wait for: none is live, and the next one has a start time
  if (G.rounds.some((r) => r.status === "live")) return null;
  const top = Math.max(0, ...played().map((r) => r.n));
  return G.rounds.find((r) => r.status === "upcoming" && r.n > top && r.startsAt) || null;
}
function startsText(ms) {
  const d = new Date(ms), now = new Date(), loc = G.lang === "hr" ? "hr-HR" : G.lang;
  const t = d.toLocaleTimeString(loc, { hour: "2-digit", minute: "2-digit" });
  const day = (x) => new Date(x.getFullYear(), x.getMonth(), x.getDate()).getTime();
  const diff = Math.round((day(d) - day(now)) / 864e5);
  if (diff <= 0) return tx("startsToday", { t });
  if (diff === 1) return tx("startsTomorrow", { t });
  return tx("startsOn", { d: d.toLocaleDateString(loc, { weekday: "short", day: "numeric", month: "short" }), t });
}
// "Round 3" from Lichess (or our default) in the interface language ("3. kolo"); other names stay as they are
function roundName(r) {
  return /^\s*round\s*\d+\s*$/i.test(r.name || "") || !r.name ? tx("roundN", { n: r.n }) : r.name;
}
function roundState(r) {
  return r.status === "live" ? tx("live") : r.status === "finished" ? tx("finished") : "";
}
let roundOpts = "";
function renderRounds() {
  const list = played(), next = nextRound();
  if (G.round != null && !list.some((r) => r.n === G.round)) {
    const rd = G.rounds.find((r) => r.n === G.round);
    if (rd) list.unshift(rd);
  }
  const label = (r) => [roundName(r), roundState(r)].filter(Boolean).join(" · ");
  const opts = (next ? [`<option disabled>${esc(roundName(next) + " · " + startsText(next.startsAt))}</option>`] : [])
    .concat(list.map((r) => `<option value="${r.n}"${r.n === G.round ? " selected" : ""}>${esc(label(r))}</option>`))
    .join("");
  const sel = $("round-pick");
  $("round-row").classList.toggle("hidden", !list.length);
  if (opts !== roundOpts) { sel.innerHTML = opts; roundOpts = opts; }  // not while unchanged: a picker may be open
  sel.disabled = list.length < 2 && !next;
  sel.setAttribute("aria-label", tx("rounds"));
  const old = G.round != null && G.liveRound != null && G.round !== G.liveRound;
  const live = G.rounds.find((r) => r.n === G.liveRound);
  setHtml("round-note", old ? `<button id="to-live" class="link">${esc(tx(live && live.status === "live" ? "backToLive" : "backToCurrent"))} ›</button>` : "");
}
const groupLabel = (g) => (G.cfg.groupLabel || "Group {group}").replace("{group}", g);
function resultText(g) {
  return g.result && g.result !== "*" ? esc(g.result.replace("1/2", "½").replace("1/2", "½")) : `<span class="livetag">${esc(tx("live"))}</span>`;
}
function miniBar(g) {
  const ch = g.chances;
  if (!ch) return "";
  // three parts, not the expected score: 40/40/20 and 60/0/40 score the same but are very different games
  const seg = (v, cls) => `<i class="${cls}" style="width:${(v * 100).toFixed(1)}%"></i>`;
  return `<div class="mini" title="${esc(tx("miniTitle"))}">${seg(ch.wdl[0], "white")}${seg(ch.wdl[1], "draw")}${seg(ch.wdl[2], "black")}</div>`;
}
function rowHtml(g, showGroup, room) {
  return `<li data-k="${esc(g.key)}" class="${g.key === G.cur ? "sel" : ""}">
    <div class="no">${showGroup ? `<div class="grp">${esc(g.group)}</div>` : ""}${g.board}</div>
    <div class="names"><div>${playerHtml(g.white, room)}</div><div>${playerHtml(g.black, room)}</div>${miniBar(g)}</div>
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
    // a game of another round (a shared link, ‹ ›): the list shows its round
    if (!G.games[key]) G.games[key] = Object.fromEntries(Object.entries(f).filter(([k]) => !["moves", "fens", "analysis"].includes(k)));
    if (f.round != null && f.round !== G.round && G.cur === key) selectRound(f.round);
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
  placeControls();
  const f = G.full[G.cur], s = G.games[G.cur];
  if (!s) { $("state").textContent = tx("gameNotFound"); return; }
  // the round is in the round picker above; where the full label does not fit (a narrow column beside the board),
  // the board number alone: "Open A · 2"
  const lab = $("board-label"), full = tx("boardLabel", { group: groupLabel(s.group), n: s.board });
  lab.textContent = full; lab.title = full;
  if (lab.scrollWidth > lab.clientWidth + 1) lab.textContent = tx("boardLabelShort", { group: groupLabel(s.group), n: s.board });
  const url = (f && f.url) || s.url;
  $("lichess").classList.toggle("hidden", !url);
  if (url) $("lichess").href = url;
  if (!f) { $("state").textContent = tx("loading"); return; }
  const ply = curPly(f), fen = f.fens[ply];
  if (url) $("lichess").href = `${url}#${ply}`;  // Lichess opens the game at this move
  const v = G.vari && G.vari.base === ply ? G.vari : (G.vari = null);
  const inLine = !!(v && v.idx);  // showing a position of the viewer's own line: no analysis at all
  const node = inLine ? v.line[v.idx - 1] : null;
  const a = inLine ? null : f.analysis[ply] && f.analysis[ply].fen === fen ? f.analysis[ply] : null;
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
  setHtml("p-top", `<span>${playerHtml(f[top])}</span><span class="clk">${fmtClock(clk[top])}</span>`);
  setHtml("p-bottom", `<span>${playerHtml(f[bot])}</span><span class="clk">${fmtClock(clk[bot])}</span>`);
  $("p-top").classList.toggle("tomove", tm === top && ply === f.moves.length && f.result === "*");
  $("p-bottom").classList.toggle("tomove", tm === bot && ply === f.moves.length && f.result === "*");

  const over = !v && ply === f.moves.length && f.result && f.result !== "*";
  const lastUci = inLine ? v.line[v.idx - 1].uci : ply > 0 ? f.moves[ply - 1].uci : null;
  const tag = !inLine && ply > 0 ? playedTag(f, ply - 1) : null;
  drawBoard(inLine ? v.line[v.idx - 1].fen : fen, lastUci, boardShapes(over ? null : a, lastUci, tag));
  const fin = a && a.toby && a.toby.final ? a.toby : null;  // the deepened answer: chances, marks, colours
  drawBar(fin);
  $("board-box").classList.toggle("mine", !!(fin && fin.mine >= G.cfg.glow && !over));

  // » goes to the last move, which in a game in progress is following it live; greyed when already there
  $("last").classList.toggle("at", G.view == null && !v);

  let st = "";
  if (v) st = `<span class="vari-line">${esc(tx("yourLine"))} ${variText(v)}</span> <button id="vari-exit" class="link">${esc(tx("backToGame"))}</button>`;
  // (a finished game's result is on the Live button; chances still being computed show as the hatched bar, not
  // here: this row would come and go)
  setHtml("state", st);

  // one panel under the board: AI coach text or the "moves by rating" graph, whichever tab the viewer chose;
  // both are computed on request, for the game position on the board, and kept for every viewer
  const after = inLine ? esc(tx("yourLineAt", { m: ps(node.san) }))
    : ply > 0 ? esc(tx("afterMove", { m: `${Math.ceil(ply / 2)}.${ply % 2 ? "" : ".."} ${ps(f.moves[ply - 1].san)}` }))
    : esc(tx("startPos"));
  // the mark of the move the text is about, called out above the coach's headline (the "goal!" of a broadcast)
  const flag = tag ? `<div class="ai-flag ${tag}">${MARK_ICON[tag] ? MARK_ICON[tag] + " " : ""}${MARK[tag]} ${esc(tx("mark_" + tag))}</div>` : "";
  // without the AI coach ([ai_coach] enabled = off) "moves by rating" is the only panel: a title, no tabs
  if (G.cfg.coach === false) G.tab = "rating";
  const tabs = `<div class="ai-head"><span class="ai-tabs${G.cfg.coach === false ? " solo" : ""}">` + (G.cfg.coach === false
    ? `<span class="ai-tab on solo">${esc(tx("tabRating"))}</span>`
    : `<button class="ai-tab${G.tab === "coach" ? " on" : ""}" data-tab="coach">${esc(tx("tabCoach"))}</button>` +
      `<button class="ai-tab${G.tab === "rating" ? " on" : ""}" data-tab="rating">${esc(tx("tabRating"))}</button>`) +
    `</span><span class="ai-meta"><span class="ai-when">${after}</span>` +
    // ⓘ of "moves by rating": what the graph shows and why it can differ from the board (no clock in it)
    (G.tab === "rating" && !inLine ? `<button class="info${G.byrInfo ? " on" : ""}" aria-expanded="${!!G.byrInfo}" ` +
      `aria-label="${esc(tx("byrInfoAria"))}">ⓘ</button>` : "") + `</span></div>`;
  const coach = a && a[coachKey()];
  $("ai").classList.remove("hidden");
  fitPanel(G.tab === "rating" && !inLine);  // the box's size first: the graph is drawn to fit it
  let body;
  if (inLine) body = `<p class="ai-note">${esc(tx(G.cfg.coach === false ? "lineNoteNoCoach" : "lineNote"))}</p>`;  // viewers' lines: no analysis
  else if (G.tab === "rating") body = byRatingHtml();
  else if (coach && coach.text) {
    // a quiet text gets a small grey "No big change" flag where the mark's flag goes
    const fl = coach.form === "quiet" ? `<div class="ai-flag quiet">${esc(tx("noBigChange"))}</div>` : flag;
    body = fl + `<p class="ai-text">${aiHtml(coach.text, coach.form !== "note" && coach.form !== "quiet")}</p>`;
  }
  else if (over && !a) body = `<p class="ai-note">${esc(tx("gameOverShort"))}</p>`;
  else body = `<p class="ai-note">${esc(G.coachNote[G.curFen] || tx("writing"))}</p>`;
  setHtml("ai", tabs + `<div class="ai-body">${body}</div>`);
  if (!inLine && G.tab === "coach" && !coach && !(over && !a)) requestCoach(f, ply);
  if (!inLine && G.tab === "rating") requestByRating();

  fitSide();  // first: the move list's height decides whether the current move is in view
  renderMoves(f, ply);
}
// Beside the board (two or three columns): the side column ends level with the board's bottom edge, so the moves
// take what the panel under them leaves and the panel's bottom lines up with the board.
const SIDE = matchMedia("(min-width: 700px) and (min-height: 541px)");
const LAND = matchMedia("(orientation: landscape) and (max-height: 540px)");  // as style.css's phone landscape
function fitSide() {
  const side = document.querySelector(".gside");
  if (!side) return;
  if (!SIDE.matches || !G.cur) { side.style.height = ""; return; }
  const b = $("board-box").getBoundingClientRect(), s = side.getBoundingClientRect();
  side.style.height = `${Math.max(0, Math.round(b.bottom - s.top))}px`;
}
// The "moves by rating" box has one shape in every layout: its height is PANEL_RATIO × its width. It is as wide as its
// column; on a phone on its side, where it must not reach below the board's bottom edge, it gets narrower instead
// (as tall as the room down to that edge), so it lines up with the board whenever the column is wide enough.
const PANEL_RATIO = 0.68;
function fitPanel(on) {
  const ai = $("ai"), game = $("game");
  ai.style.width = ai.style.height = game.style.gridTemplateColumns = "";
  if (!on) return;
  const w0 = ai.getBoundingClientRect().width;
  let w = w0, h = w * PANEL_RATIO;
  if (LAND.matches) {
    const g = game.getBoundingClientRect(), b = $("board-box").getBoundingClientRect();
    const room = b.bottom - g.top - (ai.getBoundingClientRect().top - g.top + game.scrollTop);
    if (h > room) { h = Math.max(160, room); w = h / PANEL_RATIO; }
    // a narrower box narrows its whole column (header and navigation too); the board and the column are then
    // centred together (style.css: justify-content), the spare width on the screen's edges
    if (w < w0 - 1) {
      const m = parseFloat(getComputedStyle(ai).marginLeft) + parseFloat(getComputedStyle(ai).marginRight);
      game.style.gridTemplateColumns = `auto ${Math.round(w + m)}px`;
    }
  } else if (w < w0 - 1) ai.style.width = `${Math.round(w)}px`;
  ai.style.height = `${Math.round(h)}px`;
}

// Phones (portrait or landscape): the moves are one scrolling line inside the navigation, between "previous" and
// "next"; elsewhere a wrapped list above the "moves by rating" panel. The same element moves (style.css: .controls .moves).
const STRIP = matchMedia("(max-width: 699px), (orientation: landscape) and (max-height: 540px)");
// beside the board the moves go above the navigation (which is in the side column there), else above the panel
const anchorOfMoves = () => {
  const c = document.querySelector(".controls");
  return c.parentElement.classList.contains("gside") ? c : $("ai");
};
function placeMoves() {
  const box = $("moves"), inStrip = box.parentElement.classList.contains("controls");
  if (STRIP.matches && !inStrip) $("next").before(box);
  else if (!STRIP.matches && !inStrip && box.nextElementSibling === anchorOfMoves()) return;
  else if (!STRIP.matches) anchorOfMoves().before(box);
  else return;
  box.dataset.key = "";  // scroll to the current move again in its new place
}
STRIP.addEventListener("change", () => { placeMoves(); scheduleRender(); });
// Beside the board (laptops) the game header tops the side column and the navigation sits in it right under the
// moves it steps through, above the "moves by rating" panel, so the board column is only the players and the board;
// elsewhere both are in the board column (header on top, navigation under the board). The same elements move.
function placeControls() {
  const c = document.querySelector(".controls"), head = document.querySelector(".gamehead");
  const side = document.querySelector(".gside"), main = document.querySelector(".gmain");
  const inSide = c.parentElement === side;
  if (SIDE.matches && !inSide) { $("ai").before(c); side.prepend(head); }
  else if (!SIDE.matches && inSide) { main.append(c); main.prepend(head); }
}
SIDE.addEventListener("change", () => { placeControls(); scheduleRender(); });

function renderMoves(f, ply) {
  placeMoves();
  let h = "";
  // a move number with both its moves is one piece that never breaks across lines
  f.moves.forEach((m, i) => {
    if (i % 2 === 0) h += `${i ? "</span>" : ""}<span class="pair"><span class="n">${i / 2 + 1}.</span>`;
    const tag = playedTag(f, i);
    const mark = MARK[tag] || "";
    h += `<span class="m${i + 1 === ply ? " cur" : ""}${mark ? " " + tag : ""}" data-p="${i + 1}">${esc(ps(m.san))}${mark}</span>`;
  });
  if (f.moves.length) h += "</span>";
  if (!f.moves.length) h = `<span class="n">${esc(tx("noMoves"))}</span>`;
  else if (f.result && f.result !== "*") h += `<span class="res">${esc(f.result.replace(/1\/2/g, "½"))}</span>`;
  const box = $("moves");
  // a game just opened shows its current move; later the list follows the game only while it is scrolled to the end
  const fresh = box.dataset.key !== f.key;
  box.dataset.key = f.key;
  const line = STRIP.matches;
  const atEnd = line ? box.scrollLeft + box.clientWidth >= box.scrollWidth - 30
    : box.scrollTop + box.clientHeight >= box.scrollHeight - 30;
  setHtml("moves", h);
  const cur = box.querySelector(".cur");
  if (line) {  // one line: the current move in the middle (the line's own scroll only, never the page)
    if (cur && (fresh || G.view != null || atEnd)) box.scrollLeft = cur.offsetLeft - (box.clientWidth - cur.offsetWidth) / 2;
    else if (!cur && (fresh || atEnd)) box.scrollLeft = G.view === 0 ? 0 : box.scrollWidth;
    return;
  }
  if (cur && (fresh || G.view != null || atEnd)) {  // scroll the move list only, never the page
    const top = cur.offsetTop - box.offsetTop, bottom = top + cur.offsetHeight;
    if (top < box.scrollTop) box.scrollTop = top - 4;
    else if (bottom > box.scrollTop + box.clientHeight) box.scrollTop = bottom - box.clientHeight + 4;
  }
}

/* ---------- board (Lichess' chessground) ---------- */
// Arrows, labels, last-move and check highlights are chessground's own, so the board looks and behaves as on
// Lichess. Arrows (Toby): width by probability; with Toby's first answer see-through grey, with the deepened one
// coloured by the move's mark (grey without one) and the mark as a badge on the arrow.
// The first answer's arrows (the deepened one is on its way) are the "good" grey at 35 % opacity: they "light up"
// when it comes, so a waiting arrow is not taken for a finished grey ("good") one.
const BRUSHES = Object.fromEntries(["blunder", "mistake", "inaccuracy", "good", "very_good", "excellent", "first"]
  .map((k, i) => [k, k === "first" ? { key: "hb" + i, color: MCOL.good, opacity: 0.35, lineWidth: 10 }
    : { key: "hb" + i, color: MCOL[k], opacity: 1, lineWidth: 10 }]));
let cg = null, cgSig = "", cgShapeSig = "", cgKey = null, lastUserMove = 0;

const position = (fen) => Chess.fromSetup(parseFen(fen).unwrap()).unwrap();

// Lichess-style glyph in the top-right corner of a square (square = 100x100 units); in the bottom-right one when
// an arrow with a badge comes into that square from above
function glyphSvg(tag, low) {
  const text = MARK[tag], fill = MCOL[tag];
  return `<g transform="translate(71 ${low ? 71 : -12}) scale(0.4)"><circle cx="50" cy="50" r="50" fill="${fill}" stroke="#fff" stroke-width="8"/>` +
    `<text x="50" y="68" font-size="52" font-weight="700" font-family="'Noto Sans', Arial, sans-serif" text-anchor="middle" fill="#fff">${text}</text></g>`;
}

// Shapes for chessground + G.arrowData (what a tap on an arrow shows). Arrows (Toby): the likeliest moves
// (cfg.arrows, each chosen by at least cfg.arrowMinP of players), plus every ! or !! move not among them (marks
// come with the deepened answer); the mark as a badge on the arrow, in the mark's colour.
// Arrow widths, in 1/64 of a square (chessground lineWidth), in three steps by how many players of this rating
// choose the move (p): most of them (p >= ARROW_STEPS[0], forced or obvious), a normal move, or one that fewer than
// 1 in 10 find (p < ARROW_STEPS[1]). chessground's arrowhead is 4 line widths wide, so 16 is the widest line whose
// head stays within one square. The tap area does not depend on the width (arrowsAt).
const ARROW_W = [16, 12, 8];
const ARROW_STEPS = [0.5, 0.1];
const humanWidth = (p) => ((p || 0) >= ARROW_STEPS[0] ? ARROW_W[0] : (p || 0) >= ARROW_STEPS[1] ? ARROW_W[1] : ARROW_W[2]);
function boardShapes(a, lastUci, tag) {
  G.arrowData = [];
  G.dashed = [];
  const shapes = [];
  if (a && a.toby) {
    const all = a.toby.moves, fin = !!a.toby.final;
    let shown = all.filter((m) => m.p >= (G.cfg.arrowMinP ?? 0.02)).slice(0, G.cfg.arrows || 3);
    for (const m of all) if ((m.mark === "very_good" || m.mark === "excellent") && !shown.includes(m)) shown.push(m);
    // a move focused in the "by rating" graph: only its arrow (dashed if Toby does not list it here)
    const focus = G.tab === "rating" && BYR.fen === G.curFen && BYR.focus;
    if (focus) shown = [all.find((m) => m.uci === focus) || { uci: focus, p: 0.25, only: true }];
    for (const m of [...shown].sort((x, y) => y.p - x.p)) {  // thinner arrows drawn last, on top
      if (m.only) { G.dashed.push(m.uci); continue; }  // a move Toby does not list here: a dashed grey arrow, no tap
      const brush = !fin ? "first" : MARK[m.mark] ? m.mark : "good";
      const s = { orig: m.uci.slice(0, 2), dest: m.uci.slice(2, 4), brush, modifiers: { lineWidth: humanWidth(m.p) } };
      if (fin && MARK[m.mark]) s.label = { text: MARK[m.mark], fill: MCOL[m.mark] };
      shapes.push(s);
      G.arrowData.push({ uci: m.uci, m });
    }
  }
  // an arrow with a badge ending on that square from above (as shown): its badge sits near the top of the square
  const above = (x) => (G.flipped ? -1 : 1) * (x.orig.charCodeAt(1) - x.dest.charCodeAt(1)) > 0;
  G.markLow = !!lastUci && shapes.some((x) => x.label && x.dest === lastUci.slice(2, 4) && above(x));
  if (lastUci && MARK[tag]) shapes.push({ orig: lastUci.slice(2, 4), customSvg: { html: glyphSvg(tag, G.markLow) } });
  return shapes;
}

// The dashed arrow of a move focused in the "by rating" graph that Toby does not list, in a layer of its own above
// chessground's (style.css .hb-top). Board units as chessground's: viewBox -4..4, one square = 1.
function dashedOnTop() {
  const shapes = $("board").querySelector("svg.cg-shapes");
  if (!shapes) return;
  let top = shapes.parentNode.querySelector("svg.hb-top");
  if (!top) {
    top = document.createElementNS("http://www.w3.org/2000/svg", "svg");
    top.setAttribute("class", "hb-top");
    shapes.parentNode.appendChild(top);
  }
  top.setAttribute("viewBox", shapes.getAttribute("viewBox") || "-4 -4 8 8");
  const flip = !!cg && cg.state.orientation === "black";
  const dashed = G.dashed || [];
  const sig = flip + "|" + dashed.join();
  if (top.dataset.sig === sig) return;
  top.dataset.sig = sig;
  top.innerHTML = dashed.map((u) => dashedSvg(u, flip)).join("");
}
// A move Toby does not list (a viewer's own pick in the "by rating" graph): a dashed grey arrow, so it is not taken
// for a grey "good" arrow.
function dashedSvg(uci, flip) {
  const [x1, y1] = sqXY(uci.slice(0, 2), flip), [x2, y2] = sqXY(uci.slice(2, 4), flip);
  const len = Math.hypot(x2 - x1, y2 - y1), ux = (x2 - x1) / len, uy = (y2 - y1) / len, nx = -uy, ny = ux;
  const lw = 0.16, hl = 0.42, hw = 0.3, T = len - 0.1;
  const at = (s, n) => `${(x1 + ux * s + nx * n).toFixed(3)},${(y1 + uy * s + ny * n).toFixed(3)}`;
  return `<g opacity=".75"><line x1="${x1}" y1="${y1}" x2="${(x1 + ux * (T - hl)).toFixed(3)}" y2="${(y1 + uy * (T - hl)).toFixed(3)}" ` +
    `stroke="${MCOL.good}" stroke-width="${lw}" stroke-dasharray=".22 .16"/>` +
    `<polygon points="${[at(T, 0), at(T - hl, hw), at(T - hl, -hw)].join(" ")}" fill="${MCOL.good}"/></g>`;
}
function sqXY(sq, flip) {
  const f = sq.charCodeAt(0) - 97, r = +sq[1] - 1;
  return flip ? [3.5 - f, r - 3.5] : [f - 3.5, 3.5 - r];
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
      drawable: { enabled: true, visible: true, brushes: BRUSHES },
    });
    // the layer above chessground's (dashedOnTop) is rebuilt whenever chessground redraws its layers
    new MutationObserver(() => dashedOnTop()).observe($("board"), { childList: true, subtree: true });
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
  dashedOnTop();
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

function drawBar(t) {  // t: Toby's deepened answer (its practical chances), or null while it is computed
  const bar = $("bar");
  bar.classList.toggle("flipped", G.flipped);
  bar.classList.toggle("na", !t);
  const [w, d, l] = t ? t.wdl : [0.5, 0, 0.5];
  $("bar-white").style.height = (w * 100).toFixed(1) + "%";
  $("bar-draw").style.height = (d * 100).toFixed(1) + "%";
  $("bar-black").style.height = (l * 100).toFixed(1) + "%";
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
// One card for a move, the same for a tapped arrow and for the move that was played (which is the arrow of the
// position before it). Toby's numbers only, no sentences: a header (mark, move, how many players at this level
// choose it) and a small table of chances in White's view: the position before the move, the move, and the best
// likely move (t.best, named by the server's grading; when the move is the best, its row says so and the third row
// stays empty, so the card keeps its size). Before Toby's deepened answer: the same rows, waiting.
// t = Toby's answer for the position before the move; m = the move ({uci, san, p?, wdl?, mark?}); mover = player.
function moveCard(t, m, mover) {
  const ready = !!(t && t.final && t.moves);
  const best = ready && t.best ? t.moves.find((x) => x.uci === t.best && x.wdl) || null : null;
  const isBest = !!best && best.uci === m.uci;
  const share = m.p != null ? pct(m.p) : "<1%";
  let h = `<div class="bub-head"><b>${markBadge(m.mark)}${esc(ps(m.san))}</b> <span class="muted">${esc(tx("ofPlayers", { p: share, elo: mover.elo_eff }))}</span></div>`;
  const bestLabel = (x) => `${tx("cardBest")} ${ps(x.san)}`;
  const rows = [{ label: tx("cardBefore"), wdl: ready ? t.wdl : null, cls: "dim" },
    { label: isBest ? bestLabel(m) : ps(m.san), wdl: ready ? m.wdl : null, cls: "this", mark: m.mark }];
  if (!ready) rows.push({ label: tx("cardBest"), wdl: null, cls: "dim" });
  else if (best && !isBest) rows.push({ label: bestLabel(best), wdl: best.wdl, cls: "dim" });
  else rows.push({ label: "", wdl: null, cls: "dim gap" });  // an empty row: the card does not shrink
  const n = (x, i) => (x ? `${Math.round(x[i] * 100)}` : "…");
  let g = `<span class="hd" style="grid-row:1;grid-column:3">1-0</span><span class="hd" style="grid-row:1;grid-column:4">½-½</span>` +
    `<span class="hd" style="grid-row:1;grid-column:5">0-1</span>`;
  rows.forEach((r, k) => {
    const row = `grid-row:${k + 2}`, seg = (x, cls) => `<i class="${cls}" style="width:${(x * 100).toFixed(1)}%"></i>`;
    // the move's bar is outlined in its mark's colour (white without a mark)
    const mk = r.cls === "this" && MARK[r.mark] ? ` style="--mc:var(--m-${r.mark.replace("_", "-")})"` : "";
    g += `<span class="lb ${r.cls}" style="${row};grid-column:1">${esc(r.label)}</span>` +
      `<span class="br ${r.cls}${r.wdl ? "" : " wait"}" style="${row};grid-column:2"><span class="cbar"${mk}>` +
      (r.wdl ? seg(r.wdl[0], "w") + seg(r.wdl[1], "d") + seg(r.wdl[2], "b") : "") + `</span></span>` +
      [0, 1, 2].map((i) => `<span class="nm ${r.cls}" style="${row};grid-column:${i + 3}">${n(r.wdl, i)}</span>`).join("");
  });
  // faint guides at the move's White|draw and draw|Black boundaries, through every row
  const mw = rows[1].wdl;
  const shown = rows.filter((r) => !r.cls.includes("gap")).length;
  if (mw) g += `<span class="guides" style="grid-row:2 / ${shown + 2};grid-column:2">` +
    `<i style="left:${(mw[0] * 100).toFixed(1)}%"></i><i style="left:${((mw[0] + mw[1]) * 100).toFixed(1)}%"></i></span>`;
  return h + `<div class="card-grid">${g}</div>`;
}
// A tapped arrow: its move in the position on the board.
function arrowBubble(d) {
  const f = G.full[G.cur], white = G.curFen.split(" ")[1] === "w";
  return moveCard(G.curA && G.curA.toby, d.m, white ? f.white : f.black);
}
// Tap on the piece that just moved (or its mark on the square): the played move, as the arrow it was in the position
// before. Its chances: Toby's value of the played move (toby.played, from the next position), else its listed value,
// else Toby's chances in the position after it.
function playedBubble(f, ply) {
  const p = ply - 1, a = f.analysis[p], mv = f.moves[p];
  const t = a && a.fen === f.fens[p] && a.toby;
  if (!t || !t.moves) return null;
  const white = p % 2 === 0;
  const listed = t.moves.find((x) => x.uci === mv.uci);
  const pl = playedMove(f, p) || {};
  const now = f.analysis[ply] && f.analysis[ply].fen === f.fens[ply] && f.analysis[ply].toby;
  const wdl = pl.wdl || (listed && listed.wdl) || (now && now.final ? now.wdl : null);
  const m = { uci: mv.uci, san: mv.san, p: listed ? listed.p : null, mark: pl.mark || (listed && listed.mark), wdl };
  return moveCard(t, m, white ? f.white : f.black);
}
/* ---------- panel under the board: AI coach | Moves by rating ---------- */
// Both are computed on request only, for the tab the viewer has open and the game position on the board, then kept
// for every viewer. Requests wait a moment, so stepping quickly through moves asks nothing.
async function postJson(url, body) {
  const r = await fetch(url, { method: "POST", headers: { "Content-Type": "application/json" }, body: JSON.stringify(body) });
  return r.json();
}
// AI coach text of the position: written by the server on the first request, then shared with every viewer.
function requestCoach(f, ply) {
  const fen = G.curFen;
  if (G.coachReq[fen]) return;
  G.coachReq[fen] = true;
  setTimeout(async () => {
    if (G.curFen !== fen || G.tab !== "coach") { delete G.coachReq[fen]; return; }  // viewer moved on
    if (!G.coachReq[fen]) return;  // language changed meanwhile
    const k = coachKey();
    let note = null;
    try {
      const j = await postJson("/api/coach", { key: f.key, ply, lang: G.lang });
      if (j.text) { const a = f.analysis[ply] && f.analysis[ply].fen === fen ? f.analysis[ply] : (f.analysis[ply] = { fen }); a[k] = j; }
      else if (j.notready) note = tx("waitingAnalysis");
      else if (j.limit) note = tx("coachLimit");
      else if (j.none) note = tx("coachNone");  // archive: no text was written for this position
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
      const f = G.full[G.cur];
      const j = await postJson("/api/byrating", { key: f.key, ply: curPly(f) });
      if (BYR.fen !== fen) return;
      if (j.moves) Object.assign(BYR, { data: j, state: "ready" });
      else BYR.state = j.over ? "over" : j.none ? "none" : "busy";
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
  if (e.target.closest(".ai-head .info")) { G.byrInfo = !G.byrInfo; scheduleRender(); return; }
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
// lighter and darker shades of each mark's colour, for a second and third line of the same colour
const BYR_SHADES = {
  [MCOL.good]: ["#a1a7b3", "#374151"], [MCOL.inaccuracy]: ["#c99700", "#f7d36b"], [MCOL.mistake]: ["#b34f00", "#f5a05c"],
  [MCOL.blunder]: ["#ef7a7a", "#8e1f1f"], [MCOL.very_good]: ["#6fd67f", "#157a26"], [MCOL.excellent]: ["#5eead4", "#0f766e"],
  "#b0b4bb": ["#d1d5db", "#8b9099"] };
function byrColour(uci) {
  const a = G.curA;
  const m = a && a.toby && a.toby.moves.find((x) => x.uci === uci);
  return !m ? "#b0b4bb" : MCOL[m.mark] || MCOL.good;  // light grey: a move Toby does not list here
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
  // the ⓘ in the panel's header opens what the graph shows and why it can differ from the board (no clock here)
  let h = G.byrInfo ? `<div class="byr-info">${esc(tx("byrInfo"))}</div>` : "";
  // drawn at the panel's real width (1 unit = 1 px), so the text stays readable in a narrow column
  const box = $("ai");
  let W = Math.max(280, Math.min(640, Math.round((box.clientWidth || 360) - 26)));
  // the box has its size (fitPanel): the graph takes its height less the header and padding
  let H = Math.round(W * 0.6);
  if (box.style.height) {
    const cur = box.querySelector(".byr-svg, .byr-wait"), body = box.querySelector(".ai-body");
    const pad = parseFloat(getComputedStyle(box).paddingBottom) || 0;
    const chrome = cur && body ? body.getBoundingClientRect().bottom - box.getBoundingClientRect().top + pad -
      cur.getBoundingClientRect().height : 80;
    H = Math.round(Math.max(100, box.clientHeight - chrome - 2));
  }
  const L = 40, R = 70, T = 18, B = 26;
  // a note takes the graph's place at the graph's height, so the panel keeps its size while it loads
  const note = (key) => h + `<div class="byr-wait" style="height:${H + 4}px"><p class="ai-note">${esc(tx(key))}</p></div>`;
  if (BYR.fen !== G.curFen || BYR.state === "loading") return note("calculating");
  if (BYR.state === "over") return note("byrOver");
  if (BYR.state === "none") return note("byrNoneSaved");
  if (BYR.state !== "ready") return note("byrBusy");
  const { grid, moves } = BYR.data;
  if (!moves.length) return note("byrNone");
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
  h += `<svg class="byr-svg" style="max-width:${W}px" viewBox="0 0 ${W} ${H}" role="img" aria-label="Moves by rating">${s}</svg>`;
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
// Arrows under a tap: all arrows ending on the tapped square, else the arrow whose shaft is nearest (board units).
function sqCentre(sq) {
  const f = sq.charCodeAt(0) - 97, r = +sq[1] - 1;
  return [(G.flipped ? 7 - f : f) + 0.5, (G.flipped ? r : 7 - r) + 0.5];
}
function segDist([px, py], [x1, y1], [x2, y2]) {
  const dx = x2 - x1, dy = y2 - y1, t = Math.max(0, Math.min(1, ((px - x1) * dx + (py - y1) * dy) / (dx * dx + dy * dy)));
  return Math.hypot(px - x1 - t * dx, py - y1 - t * dy);
}
// A tap on the destination square of the game's last move shown (not in a viewer's own line): {ply, corner: on the
// mark's corner of the square}.
function playedAt(e) {
  const f = G.full[G.cur];
  if (!f || (G.vari && G.vari.idx)) return null;
  const ply = curPly(f);
  if (!ply) return null;
  const r = $("board").getBoundingClientRect();
  const x = (e.clientX - r.left) / r.width * 8, y = (e.clientY - r.top) / r.height * 8;
  if (x < 0 || x >= 8 || y < 0 || y >= 8) return null;
  const fx = Math.floor(x), fy = Math.floor(y);
  const sq = String.fromCharCode(97 + (G.flipped ? 7 - fx : fx)) + (G.flipped ? fy + 1 : 8 - fy);
  if (sq !== f.moves[ply - 1].uci.slice(2, 4)) return null;
  return { ply, corner: x - fx > 0.55 && (G.markLow ? y - fy > 0.55 : y - fy < 0.45) };
}
function arrowsAt(e) {
  const r = $("board").getBoundingClientRect();
  const x = (e.clientX - r.left) / r.width * 8, y = (e.clientY - r.top) / r.height * 8;
  if (x < 0 || x >= 8 || y < 0 || y >= 8) return [];
  const fx = Math.floor(x), fy = Math.floor(y);
  const sq = String.fromCharCode(97 + (G.flipped ? 7 - fx : fx)) + (G.flipped ? fy + 1 : 8 - fy);
  const onDest = (G.arrowData || []).filter((d) => d.uci.slice(2, 4) === sq);
  if (onDest.length) return onDest.sort((d1, d2) => d2.m.p - d1.m.p);
  let best = null, bd = 0.3;
  for (const d of G.arrowData || []) {
    const dist = segDist([x, y], sqCentre(d.uci.slice(0, 2)), sqCentre(d.uci.slice(2, 4)));
    if (dist < bd) { bd = dist; best = d; }
  }
  return best ? [best] : [];
}
// Tap on the bar: the practical chances and the chance of a mistake now.
function barBubble() {
  const t = G.curA && G.curA.toby;
  let h = `<b>${esc(tx("practicalChances"))}</b>`;
  if (G.vari && G.vari.idx) h += `<br>${esc(tx(G.cfg.coach === false ? "lineNoteNoCoach" : "lineNote"))}`;
  else if (t && t.final) h += `<br>${esc(tx("white"))} ${pct(t.wdl[0])} · ${esc(tx("draw"))} ${pct(t.wdl[1])} · ${esc(tx("black"))} ${pct(t.wdl[2])}<br><small>${esc(tx("forThese"))}</small><br>${esc(tx("chanceMistake", { p: pct(t.mine) }))}`;
  else h += `<br>${esc(tx("coming"))}`;
  showBubble(h, 20, 30);
}

/* ---------- render + events ---------- */
// Without the AI coach ([ai_coach] enabled = off) Stockfish is not used: the help text and the credits say only
// what the page shows.
function renderCoachOff() {
  const off = G.cfg.coach === false, h4 = $("how4"), k = off ? "how4NoCoach" : "how4";
  if (h4.dataset.i18nHtml !== k) { h4.dataset.i18nHtml = k; h4.innerHTML = tx(k); }
  $("credit-engine").classList.toggle("hidden", off);
}
function render() {
  renderCoachOff();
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
  $("round-pick").addEventListener("change", (e) => selectRound(+e.target.value));
  $("round-note").addEventListener("click", (e) => { if (e.target.closest("#to-live")) selectRound(G.liveRound); });
  $("langs").addEventListener("click", (e) => {
    const b = e.target.closest("button"); if (!b || b.dataset.l === G.lang) return;
    setPref("lang", b.dataset.l);
    loadLang(b.dataset.l);
  });
  $("back").addEventListener("click", closeGame);
  $("prev-game").addEventListener("click", () => stepGame(-1));
  $("next-game").addEventListener("click", () => stepGame(1));
  const f = () => G.full[G.cur];
  $("first").addEventListener("click", () => f() && setView(0));
  $("prev").addEventListener("click", () => nav(-1));
  $("next").addEventListener("click", () => nav(1));
  $("last").addEventListener("click", () => { G.view = null; G.vari = null; $("bubble").classList.add("hidden"); scheduleRender(); });
  $("state").addEventListener("click", (e) => {
    if (e.target.id === "vari-exit") {
      if (G.vari && G.vari.wasLive) G.view = null;  // back to following the game live
      G.vari = null; scheduleRender(); return;
    }
    const m = e.target.closest(".vm");
    if (m && G.vari) { G.vari.idx = +m.dataset.i; scheduleRender(); }
  });
  $("moves").addEventListener("click", (e) => { const m = e.target.closest(".m"); if (m) setView(+m.dataset.p); });
  $("bar").addEventListener("click", barBubble);
  $("ai").addEventListener("click", onPanelClick);
  // an open bubble closes with a tap anywhere; a tap on the board or the bar then only closes it (no new bubble)
  document.addEventListener("click", (e) => {
    const b = $("bubble");
    if (b.classList.contains("hidden") || e.target.closest("#bubble")) return;
    b.classList.add("hidden");
    if (e.target.closest("#board-box, #bar")) e.stopPropagation();
  }, true);
  // board: tap an arrow or the piece that just moved for its numbers; swipe for moves
  const box = $("board-box");
  box.addEventListener("click", (e) => {
    if (e.target.closest("#bubble")) return;  // taps inside the bubble are not taps on the board
    // a tap that selected a piece or just made a move is chessground's, not a question about an arrow
    if ((cg && cg.state.selected) || Date.now() - lastUserMove < 400) { $("bubble").classList.add("hidden"); return; }
    const r = box.getBoundingClientRect(), x = e.clientX - r.left, y = e.clientY - r.top;
    // the piece that just moved (or its mark in the square's corner): the played move explained, unless arrows end
    // on that square and the tap is not on the mark
    const pt = playedAt(e);
    const ds = arrowsAt(e);
    const pb = pt && (!ds.length || pt.corner) ? playedBubble(G.full[G.cur], pt.ply) : null;
    if (pb) { showBubble(pb, x, y); return; }
    if (!ds.length) { $("bubble").classList.add("hidden"); return; }
    showBubble(ds.map(arrowBubble).join('<hr class="bub-sep">'), x, y);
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
