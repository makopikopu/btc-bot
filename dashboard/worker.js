// からっかぜ 計器盤（Cloudflare Worker）— 第1段階：ポジション管理室だけ
//
// ・閲覧専用。HyperLiquid の「情報の窓口（/info）」を読むだけで、注文の窓口は使わない。鍵も持たない。
// ・ボット（GitHub Actions）とは完全に別。ここが止まっても、ボットの売買と安全管理部には何も届かない。
// ・Cloudflare Access（社長のメールの使い捨て番号）を通った人だけが見られる。念のため、この中でも
//   Access の証明（JWT）を確かめ、確かめられなければ何も返さない（設定が足りないときも閉じたまま）。
// ・ウォレットのアドレスは Cloudflare の秘密の設定（HL_ADDRESS）にだけ置き、画面やブラウザには出さない。
//
// 設定（Cloudflare の Worker の「設定 → 変数とシークレット」）
//   HL_ADDRESS     シークレット  見るウォレットのアドレス
//   HL_NETWORK     変数          testnet か mainnet（初めは testnet）
//   ACCESS_TEAM    変数          Zero Trust のチーム名（xxx.cloudflareaccess.com の xxx）
//   ACCESS_AUD     変数          Access のアプリの「Application Audience (AUD) Tag」
//   OWNER_EMAIL    変数          見てよい人のメール（社長）
//   BOT_STATE_URL  変数（任意）  ボットの公開の状態ファイル（最終見回りの時刻を読むだけ。無ければ表示しない）

const HL_URL = { testnet: "https://api.hyperliquid-testnet.xyz/info", mainnet: "https://api.hyperliquid.xyz/info" };
const COIN = "BTC";
const VERSION = "2026-12-11b";  // 画面の下に出す版。Deploy されたかを社長が確かめるため
const BOT_STALE_MIN = 15;   // ボットの最終見回りがこれより前なら「止まっている可能性」

// ---------------- 本人確認（Cloudflare Access の JWT を確かめる） ----------------
let certCache = { at: 0, keys: null, team: null };

function b64urlBytes(s) {
  s = s.replace(/-/g, "+").replace(/_/g, "/");
  while (s.length % 4) s += "=";
  const bin = atob(s);
  return Uint8Array.from(bin, c => c.charCodeAt(0));
}
const b64urlJson = s => JSON.parse(new TextDecoder().decode(b64urlBytes(s)));

function cookieToken(req) {
  const m = (req.headers.get("Cookie") || "").match(/(?:^|;\s*)CF_Authorization=([^;]+)/);
  return m ? m[1] : null;
}

// ACCESS_TEAM は「orange-sky-d243」の形。https:// や .cloudflareaccess.com が付いていても受け付ける
export function teamName(v) {
  return String(v || "").trim().toLowerCase().replace(/^https?:\/\//, "").replace(/\/.*$/, "").replace(/\.cloudflareaccess\.com$/, "");
}

async function accessKeys(env, fetcher) {
  const now = Date.now();
  const team = teamName(env.ACCESS_TEAM);
  if (certCache.keys && certCache.team === team && now - certCache.at < 3600_000) return certCache.keys;
  let keys;
  try {
    const r = await fetcher(`https://${team}.cloudflareaccess.com/cdn-cgi/access/certs`);
    if (!r.ok) throw 0;
    keys = (await r.json()).keys;
    if (!Array.isArray(keys) || !keys.length) throw 0;
  } catch {
    throw `チーム「${team}」の証明の鍵を取りに行けません（ACCESS_TEAM がログイン画面の ○○.cloudflareaccess.com の ○○ と同じか確かめてください）`;
  }
  certCache = { at: now, keys, team };
  return keys;
}

// 通ってよければメールを返す。だめなら理由の文字列を投げる
export async function verifyAccess(req, env, fetcher = fetch, nowMs = Date.now()) {
  if (!env.ACCESS_TEAM || !env.ACCESS_AUD || !env.OWNER_EMAIL) throw "本人確認の設定が終わっていません";
  const token = req.headers.get("Cf-Access-Jwt-Assertion") || cookieToken(req);
  if (!token) throw "ログインが必要です";
  const parts = token.split(".");
  if (parts.length !== 3) throw "証明の形が正しくありません";
  let head, body;
  try { head = b64urlJson(parts[0]); body = b64urlJson(parts[1]); } catch { throw "証明を読めません"; }
  if (head.alg !== "RS256") throw "証明の方式が違います";
  const jwk = (await accessKeys(env, fetcher)).find(k => k.kid === head.kid);
  if (!jwk) throw "証明の鍵が見つかりません";
  let ok = false;
  try {
    const { kty, n, e } = jwk;   // 鍵の計算に要る部分だけを使う
    const key = await crypto.subtle.importKey("jwk", { kty, n, e, ext: true }, { name: "RSASSA-PKCS1-v1_5", hash: "SHA-256" }, false, ["verify"]);
    ok = await crypto.subtle.verify("RSASSA-PKCS1-v1_5", key, b64urlBytes(parts[2]),
                                    new TextEncoder().encode(parts[0] + "." + parts[1]));
  } catch { throw "証明の署名を確かめられません"; }
  if (!ok) throw "証明が正しくありません";
  const aud = Array.isArray(body.aud) ? body.aud : [body.aud];
  if (!aud.includes(String(env.ACCESS_AUD).trim())) throw "このアプリの証明ではありません（ACCESS_AUD を確かめてください）";
  if (body.iss !== `https://${teamName(env.ACCESS_TEAM)}.cloudflareaccess.com`) {
    const got = teamName(String(body.iss || "")).replace(/[^a-z0-9-]/g, "").slice(0, 63);
    throw `証明の発行元が違います（証明はチーム「${got}」、ACCESS_TEAM は「${teamName(env.ACCESS_TEAM)}」。ログアウトしてログインし直すか、ACCESS_TEAM をそろえてください）`;
  }
  if (!body.exp || body.exp * 1000 < nowMs) throw "ログインの期限が切れました";
  if (String(body.email || "").toLowerCase() !== String(env.OWNER_EMAIL).trim().toLowerCase()) throw "見てよい人ではありません（OWNER_EMAIL とログインしたメールが同じか確かめてください）";
  return body.email;
}

// ---------------- データ（読むだけ） ----------------
async function hl(env, fetcher, body) {
  const url = HL_URL[env.HL_NETWORK === "mainnet" ? "mainnet" : "testnet"];
  const r = await fetcher(url, { method: "POST", headers: { "Content-Type": "application/json" }, body: JSON.stringify(body) });
  if (!r.ok) throw new Error(`HyperLiquid ${body.type} ${r.status}`);
  return r.json();
}

const num = v => (v === null || v === undefined || v === "" ? null : Number(v));

// 建てた時刻：いちばん新しい「ポジションが0から始まった約定」
export function openedAt(fills, side) {
  const mine = (fills || []).filter(f => f.coin === COIN).sort((a, b) => b.time - a.time);
  for (const f of mine) {
    if (Number(f.startPosition) === 0 && ((side > 0 && f.side === "B") || (side < 0 && f.side === "A"))) return f.time;
  }
  return null;
}

export function classifyOrders(orders, side) {
  const out = { stop: [], take: [] };
  for (const o of (orders || []).filter(o => o.coin === COIN && o.isTrigger)) {
    const t = String(o.orderType || "");
    const item = { px: num(o.triggerPx), sz: num(o.sz), type: t, reduceOnly: !!o.reduceOnly };
    if (/take profit/i.test(t)) out.take.push(item);
    else if (/stop/i.test(t)) out.stop.push(item);
  }
  return out;
}

export async function collect(env, fetcher = fetch, nowMs = Date.now()) {
  const res = { version: VERSION, fetched_at: nowMs, network: env.HL_NETWORK === "mainnet" ? "本番" : "テストネット", errors: [] };
  if (!env.HL_ADDRESS) {
    res.ok = false;
    res.errors.push("見るウォレットの設定（HL_ADDRESS）がありません");
    return res;
  }
  const user = env.HL_ADDRESS;
  const [st, orders, ctx, fills, bot] = await Promise.allSettled([
    hl(env, fetcher, { type: "clearinghouseState", user }),
    hl(env, fetcher, { type: "frontendOpenOrders", user }),
    hl(env, fetcher, { type: "metaAndAssetCtxs" }),
    hl(env, fetcher, { type: "userFills", user }),
    env.BOT_STATE_URL ? fetcher(env.BOT_STATE_URL, { cf: { cacheTtl: 60 } }).then(r => { if (!r.ok) throw new Error("bot " + r.status); return r.json(); })
                      : Promise.resolve(null),
  ]);
  // ポジションは clearinghouseState が正しく読めたときだけ判断する。読めなければ「ノーポジション」とは言わない
  if (st.status !== "fulfilled" || !st.value || !Array.isArray(st.value.assetPositions)) {
    res.ok = false;
    res.errors.push("ポジションを読めませんでした" + (st.reason ? `（${String(st.reason.message || st.reason)}）` : ""));
  } else {
    res.ok = true;
    const s = st.value;
    res.account = { value: num(s.marginSummary?.accountValue), margin_used_total: num(s.marginSummary?.totalMarginUsed),
                    withdrawable: num(s.withdrawable) };
    const p = s.assetPositions.map(a => a.position).find(p => p && p.coin === COIN && Number(p.szi) !== 0);
    if (!p && !(res.account.value > 0)) {
      // 資金も建玉も無い口座は、見ているアドレスが違う（注文用の鍵のアドレスなど）ことが多い。ノーポジションとは言わない
      res.ok = false;
      delete res.account;
      res.errors.push("見ている口座の資金が0です。HL_ADDRESS がボットの口座（GitHub の HL_ACCOUNT_ADDRESS と同じもの）か確かめてください");
    } else if (!p) {
      res.position = null;   // 正しく読めて、ポジションが無い
    } else {
      const szi = Number(p.szi), side = szi > 0 ? 1 : -1;
      res.position = {
        side: side > 0 ? "ロング" : "ショート", size: Math.abs(szi), entry: num(p.entryPx),
        value: num(p.positionValue), upnl: num(p.unrealizedPnl), roe_pct: num(p.returnOnEquity) * 100,
        leverage: p.leverage?.value ?? null, margin_mode: p.leverage?.type === "isolated" ? "分離" : (p.leverage?.type === "cross" ? "クロス" : null),
        liq: num(p.liquidationPx), margin_used: num(p.marginUsed), funding: num(p.cumFunding?.sinceOpen),
      };
      if (orders.status === "fulfilled") res.position.orders = classifyOrders(orders.value, side);
      else res.errors.push("注文（損切り・利確）を読めませんでした");
      if (fills.status === "fulfilled") res.position.opened_at = openedAt(fills.value, side);
      else res.errors.push("建てた時刻を読めませんでした");
    }
  }
  try {
    if (ctx.status !== "fulfilled") throw 0;
    const [meta, ctxs] = ctx.value;
    const i = meta.universe.findIndex(u => u.name === COIN);
    const mark = num(ctxs[i].markPx);
    if (!(mark > 0)) throw 0;
    res.price = { mark, mid: num(ctxs[i].midPx) };
  } catch { res.errors.push("現在価格を読めませんでした"); }
  if (bot.status === "fulfilled" && bot.value) {
    const hb = Number(bot.value.heartbeat) || null;
    res.bot = { heartbeat: hb, stale: hb ? nowMs - hb > BOT_STALE_MIN * 60_000 : null,
                halted: Array.isArray(bot.value.halts) && bot.value.halts.length > 0,
                day_halted: !!bot.value.day_halted,
                rest_until: Number(bot.value.rest_until) > nowMs ? Number(bot.value.rest_until) : null };
  } else if (env.BOT_STATE_URL) res.errors.push("ボットの最終見回りを読めませんでした");
  return res;
}

// ---------------- 画面 ----------------
const SEC_HEADERS = {
  "Cache-Control": "no-store",
  "X-Frame-Options": "DENY",
  "X-Content-Type-Options": "nosniff",
  "Referrer-Policy": "no-referrer",
  "Content-Security-Policy": "default-src 'none'; script-src 'self'; style-src 'self'; connect-src 'self'; img-src 'self' data:; base-uri 'none'; form-action 'none'; frame-ancestors 'none'",
};
const respond = (body, type, status = 200) => new Response(body, { status, headers: { ...SEC_HEADERS, "Content-Type": type } });

export default {
  async fetch(req, env) {
    const url = new URL(req.url);
    if (req.method !== "GET") return respond("閲覧専用です", "text/plain; charset=utf-8", 405);
    try {
      await verifyAccess(req, env);
    } catch (why) {
      return respond(`見られません：${typeof why === "string" ? why : "本人確認に失敗しました"}`, "text/plain; charset=utf-8", 403);
    }
    if (url.pathname === "/api/position") return respond(JSON.stringify(await collect(env)), "application/json; charset=utf-8");
    if (url.pathname === "/app.js") return respond(APP_JS, "text/javascript; charset=utf-8");
    if (url.pathname === "/app.css") return respond(APP_CSS, "text/css; charset=utf-8");
    if (url.pathname === "/") return respond(HTML, "text/html; charset=utf-8");
    return respond("見つかりません", "text/plain; charset=utf-8", 404);
  },
};

const HTML = `<!DOCTYPE html>
<html lang="ja"><head><meta charset="utf-8"><meta name="viewport" content="width=device-width,initial-scale=1">
<meta name="robots" content="noindex,nofollow"><title>からっかぜ 計器盤</title><link rel="stylesheet" href="/app.css"></head>
<body>
<header><h1>からっかぜ 計器盤</h1><p class="sub">ポジション管理室・閲覧専用（売買・設定・停止の解除はできません）</p></header>
<main>
  <div class="bar" id="bar">
    <span id="net" class="tag">―</span>
    <span id="fetched">読み込み中…</span>
    <button id="reload" type="button">今すぐ更新</button>
  </div>
  <div id="warn"></div>
  <section class="room" aria-labelledby="roomT">
    <h2 id="roomT">ポジション管理室</h2>
    <div id="pos" class="card"><p class="muted">読み込み中…</p></div>
  </section>
  <p class="foot">開いている間は5分おきに自動で更新します（次の更新まで <span id="next">―</span>）。
  値は HyperLiquid から直接読んだもので、AI は数字を書いていません。現在価格はマーク価格です。<br><span id="ver"></span></p>
</main>
<script src="/app.js"></script>
</body></html>`;

const APP_CSS = `
:root{color-scheme:light dark;--bg:light-dark(#f4f6fa,#0b1020);--card:light-dark(#fff,#131b33);--ink:light-dark(#10162a,#e9edf7);--mute:light-dark(#5a6378,#9aa6c2);--rule:light-dark(#e1e6ef,#26304d);--up:light-dark(#0b8a7f,#3cc7b8);--down:light-dark(#d9432b,#ff7a5f);--warn:light-dark(#9a6700,#ffcf5a);--sky:#2456c9}
*{box-sizing:border-box;min-width:0}
body{margin:0;background:var(--bg);color:var(--ink);font:16px/1.6 system-ui,"Hiragino Sans","Noto Sans JP",sans-serif}
header{background:var(--sky);color:#fff;padding:18px max(5vw,16px) 14px}
h1{margin:0;font-size:24px}.sub{margin:2px 0 0;font-size:13px;opacity:.9}
main{max-width:760px;margin:0 auto;padding:16px}
.bar{display:flex;flex-wrap:wrap;gap:8px 12px;align-items:center;font-size:14px;color:var(--mute);margin-bottom:10px}
.tag{background:var(--ink);color:var(--bg);font-weight:700;border-radius:999px;padding:2px 10px;font-size:12px}
button{margin-left:auto;min-height:44px;padding:0 18px;border-radius:999px;border:1.5px solid var(--ink);background:var(--card);color:var(--ink);font-weight:700;font-size:15px;cursor:pointer}
button:disabled{opacity:.5}
h2{font-size:20px;margin:6px 0 8px}
.card{background:var(--card);border:1px solid var(--rule);border-radius:14px;padding:16px}
.card.stale{opacity:.55}
.big{display:flex;align-items:baseline;flex-wrap:wrap;gap:6px 14px;margin-bottom:10px}
.side{font-size:26px;font-weight:800}.side.long{color:var(--up)}.side.short{color:var(--down)}
.pnl{font-size:22px;font-weight:800}.u{color:var(--up)}.d{color:var(--down)}
dl{display:grid;grid-template-columns:minmax(0,1fr) minmax(0,1fr);gap:8px 16px;margin:0}
dl div{border-top:1px solid var(--rule);padding-top:6px}
dt{font-size:12px;color:var(--mute)}dd{margin:0;font-weight:700;font-variant-numeric:tabular-nums;white-space:nowrap}
.flat{font-size:24px;font-weight:800;margin:4px 0}
.muted{color:var(--mute)}
.alert{border:1.5px solid var(--down);background:color-mix(in srgb,var(--down) 10%,transparent);border-radius:10px;padding:8px 12px;margin-bottom:8px;font-size:14px}
.alert.w{border-color:var(--warn);background:color-mix(in srgb,var(--warn) 12%,transparent)}
.foot{font-size:13px;color:var(--mute);margin-top:14px}
@media(max-width:420px){dl{grid-template-columns:minmax(0,1fr)}}
`;

const APP_JS = `{
const $ = id => document.getElementById(id);
const fmt = (v, d = 1) => v == null || !isFinite(v) ? "―" : Number(v).toLocaleString("en-US", { minimumFractionDigits: d, maximumFractionDigits: d });
const usd = (v, d = 2) => v == null ? "―" : (v < 0 ? "-$" : "$") + fmt(Math.abs(v), d);
const sgn = (v, d = 2) => v == null ? "―" : (v > 0 ? "+" : v < 0 ? "-" : "") + "$" + fmt(Math.abs(v), d);
const hm = ms => { const t = new Date(ms); return t.toLocaleString("ja-JP", { month: "numeric", day: "numeric", hour: "2-digit", minute: "2-digit", timeZone: "Asia/Tokyo" }); };
const dur = ms => { const m = Math.floor(ms / 60000), h = Math.floor(m / 60), d = Math.floor(h / 24); return d ? d + "日" + (h % 24) + "時間" : h ? h + "時間" + (m % 60) + "分" : m + "分"; };
const esc = s => String(s ?? "").replace(/[&<>"']/g, c => ({ "&": "&amp;", "<": "&lt;", ">": "&gt;", '"': "&quot;", "'": "&#39;" }[c]));
const EVERY = 5 * 60 * 1000;
let last = null, lastOkAt = null, nextAt = 0, busy = false;

function botSeen(d) {
  if (!d.bot || !d.bot.heartbeat) return "読めません";
  const ago = Math.max(0, Math.round((d.fetched_at - d.bot.heartbeat) / 60000));
  return '<span class="' + (d.bot.stale ? "d" : "") + '">' + esc(hm(d.bot.heartbeat)) + '（' + ago + '分前）</span>';
}
function row(label, value) { return '<div><dt>' + esc(label) + '</dt><dd>' + value + '</dd></div>'; }

function render(d, failed) {
  const warn = [];
  if (failed) warn.push('<div class="alert"><b>取得失敗</b>：' + esc(failed) + (lastOkAt ? '（最後に読めたのは ' + esc(hm(lastOkAt)) + '。下は前の値です）' : '') + '</div>');
  if (d && d.errors && d.errors.length) warn.push('<div class="alert w">' + d.errors.map(esc).join("<br>") + '</div>');
  if (d && d.bot && d.bot.stale) warn.push('<div class="alert w"><b>ボットの見回りが止まっている可能性</b>：最後の見回りは ' + esc(hm(d.bot.heartbeat)) + '（表示の取得とは別の問題です）</div>');
  if (d && d.bot && d.bot.halted) warn.push('<div class="alert w"><b>安全管理部が新規の建てを止めています</b>（ポジションの監視は続いています）</div>');
  if (d && d.bot && !d.bot.halted && (d.bot.day_halted || d.bot.rest_until)) warn.push('<div class="alert w">今日は新しく建てません（' + (d.bot.day_halted ? '日次の損失の上限' : '連敗の休み・' + esc(hm(d.bot.rest_until)) + ' まで') + '）</div>');
  $("warn").innerHTML = warn.join("");
  const box = $("pos");
  box.classList.toggle("stale", !!failed);
  if (!d) { box.innerHTML = '<p class="muted">まだ一度も読めていません。ノーポジションかどうかは分かりません。</p>'; return; }
  $("net").textContent = d.network || "―";
  if (!d.ok) { box.innerHTML = '<p class="muted">ポジションを読めませんでした。ノーポジションかどうかは分かりません。</p>'; return; }
  const price = d.price ? d.price.mark : null;
  if (!d.position) {
    box.innerHTML = '<p class="flat">ノーポジション</p><p class="muted">取引所から正しく読めたうえで、BTC のポジションはありません。</p><dl>'
      + row("現在価格（マーク）", usd(price, 1)) + row("口座の資金", usd(d.account && d.account.value))
      + row("最終更新", esc(hm(d.fetched_at))) + row("ボットの最終見回り", botSeen(d)) + '</dl>';
    return;
  }
  const p = d.position, o = p.orders || { stop: [], take: [] };
  const pct = p.entry && p.size ? p.upnl / (p.entry * p.size) * 100 : null;
  const cls = p.upnl > 0 ? "u" : p.upnl < 0 ? "d" : "";
  const stop = o.stop.length ? o.stop.map(s => usd(s.px, 1)).join("<br>") : (p.orders ? '<span class="d">なし（要確認）</span>' : "読めません");
  const take = o.take.length ? o.take.map(s => usd(s.px, 1)).join("<br>") : (p.orders ? "なし（損切りを追いかける形）" : "読めません");
  box.innerHTML = '<div class="big"><span class="side ' + (p.side === "ロング" ? "long" : "short") + '">' + esc(p.side) + '</span>'
    + '<span class="pnl ' + cls + '">' + sgn(p.upnl) + (pct == null ? "" : '（' + (pct > 0 ? "+" : "") + fmt(pct, 2) + '%）') + '</span></div><dl>'
    + row("数量", fmt(p.size, 5) + " BTC") + row("建値", usd(p.entry, 1))
    + row("現在価格（マーク）", usd(price, 1)) + row("含み損益", '<span class="' + cls + '">' + sgn(p.upnl) + '</span>')
    + row("損切り", stop) + row("利確", take)
    + row("レバレッジ", p.leverage ? p.leverage + "倍" + (p.margin_mode ? "（" + esc(p.margin_mode) + "）" : "") : "―")
    + row("清算価格", usd(p.liq, 1)) + row("使用証拠金", usd(p.margin_used))
    + row("保有時間", p.opened_at ? dur(d.fetched_at - p.opened_at) + '<br><span class="muted">' + esc(hm(p.opened_at)) + ' から</span>' : "―")
    + row("口座の資金", usd(d.account && d.account.value)) + row("最終更新", esc(hm(d.fetched_at)))
    + row("ボットの最終見回り", botSeen(d)) + '</dl>';
}

async function load() {
  if (busy) return;
  busy = true; $("reload").disabled = true;
  try {
    const r = await fetch("/api/position", { cache: "no-store", credentials: "same-origin" });
    if (r.status === 403) throw new Error("ログインの期限が切れた可能性があります。ページを開き直してください");
    if (!r.ok) throw new Error("計器盤の窓口が答えません（" + r.status + "）");
    const d = await r.json();
    last = d; if (d.ok) lastOkAt = d.fetched_at;
    render(d, d.ok ? null : "取引所からポジションを読めませんでした");
    $("fetched").textContent = "最終更新 " + hm(d.fetched_at);
    if (d.version) $("ver").textContent = "計器盤の版 " + d.version;
  } catch (e) {
    // ログインの期限が切れると、Cloudflare がログイン画面へ回すため、ここでは「読めない」になる
    const msg = e instanceof TypeError ? "読めませんでした。ログインの期限が切れたかもしれません。ページを開き直してください" : (e.message || "読めませんでした");
    render(last, msg);
    $("fetched").textContent = "取得失敗";
  } finally {
    busy = false; nextAt = Date.now() + EVERY; tick();
    setTimeout(() => { $("reload").disabled = false; }, 10000);
  }
}
$("reload").addEventListener("click", load);
function tick() {
  const left = Math.max(0, nextAt - Date.now());
  $("next").textContent = busy ? "更新中" : "約" + Math.ceil(left / 60000) + "分";
  if (left === 0 && !busy && !document.hidden) load();
}
setInterval(tick, 5000);
document.addEventListener("visibilitychange", () => { if (!document.hidden && Date.now() >= nextAt) load(); });
load();
}`;
