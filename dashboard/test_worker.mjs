// 計器盤の確かめ（node dashboard/test_worker.mjs）。取引所や Cloudflare には繋がず、偽物の返事で確かめる
import worker, { verifyAccess, collect, openedAt, classifyOrders } from "./worker.js";
import { webcrypto as wc } from "node:crypto";

let pass = 0, fail = 0;
const ok = (c, name) => { if (c) pass++; else { fail++; console.log("NG:", name); } };

const TEAM = "karakkaze-test", AUD = "aud123", OWNER = "owner@example.com";
const env0 = { ACCESS_TEAM: TEAM, ACCESS_AUD: AUD, OWNER_EMAIL: OWNER, HL_ADDRESS: "0xabc", HL_NETWORK: "testnet",
               BOT_STATE_URL: "https://raw.example/safety_state.json" };

// 試験用の鍵で Access の証明を作る
const kp = await wc.subtle.generateKey({ name: "RSASSA-PKCS1-v1_5", modulusLength: 2048, publicExponent: new Uint8Array([1, 0, 1]), hash: "SHA-256" }, true, ["sign", "verify"]);
const pub = { ...(await wc.subtle.exportKey("jwk", kp.publicKey)), kid: "k1", alg: "RS256" };
const other = await wc.subtle.generateKey({ name: "RSASSA-PKCS1-v1_5", modulusLength: 2048, publicExponent: new Uint8Array([1, 0, 1]), hash: "SHA-256" }, true, ["sign", "verify"]);
const b64u = b => Buffer.from(b).toString("base64url");
async function jwt(claims, { kid = "k1", key = kp.privateKey, alg = "RS256" } = {}) {
  const h = b64u(JSON.stringify({ alg, kid })), p = b64u(JSON.stringify(claims));
  const sig = await wc.subtle.sign("RSASSA-PKCS1-v1_5", key, new TextEncoder().encode(h + "." + p));
  return h + "." + p + "." + b64u(sig);
}
const now = Date.now();
const good = { aud: [AUD], iss: `https://${TEAM}.cloudflareaccess.com`, exp: Math.floor(now / 1000) + 3600, email: OWNER };
let certCalls = 0;
const certFetch = async url => { certCalls++; ok(url === `https://${TEAM}.cloudflareaccess.com/cdn-cgi/access/certs`, "certs の場所"); return new Response(JSON.stringify({ keys: [pub] })); };
const req = (tok, cookie) => new Request("https://dash.example/", { headers: { ...(tok ? { "Cf-Access-Jwt-Assertion": tok } : {}), ...(cookie ? { Cookie: cookie } : {}) } });
const denied = async (r, env = env0) => { try { await verifyAccess(r, env, certFetch, now); return null; } catch (e) { return String(e); } };

// --- 本人確認 ---
ok(await verifyAccess(req(await jwt(good)), env0, certFetch, now) === OWNER, "正しい証明は通る");
ok(await verifyAccess(req(null, "a=1; CF_Authorization=" + await jwt(good)), env0, certFetch, now) === OWNER, "クッキーの証明も通る");
ok(await verifyAccess(req(await jwt({ ...good, email: "OWNER@example.com" })), env0, certFetch, now) === "OWNER@example.com", "メールの大文字小文字は同じ扱い");
ok(certCalls === 1, "鍵の一覧は覚えておく（毎回取りに行かない）");
ok((await denied(req(null))).includes("ログイン"), "証明なしは通さない");
ok(!!await denied(req("abc.def")), "形の壊れた証明は通さない");
ok(!!await denied(req(await jwt(good, { key: other.privateKey }))), "別の鍵の署名は通さない");
ok(!!await denied(req(await jwt(good, { kid: "nokey" }))), "知らない鍵は通さない");
ok(!!await denied(req(await jwt(good, { alg: "HS256" }))), "RS256 以外は通さない");
ok(!!await denied(req(await jwt({ ...good, aud: ["other"] }))), "別アプリの証明は通さない");
ok(!!await denied(req(await jwt({ ...good, iss: "https://evil.cloudflareaccess.com" }))), "発行元が違えば通さない");
ok((await denied(req(await jwt({ ...good, iss: "https://old-team.cloudflareaccess.com" })))).includes("「old-team」"), "発行元が違うとき、証明のチーム名を示す");
ok(!(await denied(req(await jwt({ ...good, iss: "<script>x" })))).includes("<"), "証明のチーム名に変な文字があっても出さない");
ok(!!await denied(req(await jwt({ ...good, exp: Math.floor(now / 1000) - 10 }))), "期限切れは通さない");
ok(!!await denied(req(await jwt({ ...good, email: "someone@example.com" }))), "社長以外のメールは通さない");
ok(!!await denied(req(await jwt({ ...good, email: undefined }))), "メールの無い証明は通さない");
{ // 署名はそのまま、中身だけ書き換え
  const [h, , s] = (await jwt(good)).split(".");
  ok(!!await denied(req(h + "." + b64u(JSON.stringify({ ...good, email: OWNER, exp: good.exp + 99999 })) + "." + s)), "中身を書き換えた証明は通さない");
}
for (const k of ["ACCESS_TEAM", "ACCESS_AUD", "OWNER_EMAIL"]) {
  ok((await denied(req(await jwt(good)), { ...env0, [k]: "" })).includes("設定"), `${k} が無ければ閉じたまま`);
}

// チーム名の書き方の揺れ・鍵が取れないとき
ok(await verifyAccess(req(await jwt(good)), { ...env0, ACCESS_TEAM: " https://Karakkaze-Test.cloudflareaccess.com/ " }, certFetch, now) === OWNER, "チーム名に https:// などが付いていても通る");
ok(await verifyAccess(req(await jwt(good)), { ...env0, ACCESS_AUD: AUD + " ", OWNER_EMAIL: " " + OWNER }, certFetch, now) === OWNER, "値の前後の空白は無視する");
{
  const bad = async () => new Response("nf", { status: 404 });
  let msg = null; try { await verifyAccess(req(await jwt(good)), { ...env0, ACCESS_TEAM: "wrong-team" }, bad, now); } catch (e) { msg = String(e); }
  ok(msg && msg.includes("wrong-team") && msg.includes("ACCESS_TEAM"), "チーム名が違えば、そうと分かる表示で閉じる");
  msg = null; try { await verifyAccess(req(await jwt(good)), { ...env0, ACCESS_TEAM: "wrong-team2" }, async () => { throw new Error("net"); }, now); } catch (e) { msg = String(e); }
  ok(msg && msg.includes("ACCESS_TEAM"), "鍵を取りに行けなくても閉じる");
}

// --- データ ---
const FILLS = [
  { coin: "BTC", side: "B", startPosition: "0.0", time: 1000, dir: "Open Long" },
  { coin: "BTC", side: "A", startPosition: "0.01", time: 2000, dir: "Close Long" },
  { coin: "BTC", side: "B", startPosition: "0.0", time: 3000, dir: "Open Long" },
  { coin: "BTC", side: "B", startPosition: "0.002", time: 3100, dir: "Open Long" },
  { coin: "ETH", side: "B", startPosition: "0.0", time: 9000, dir: "Open Long" },
];
ok(openedAt(FILLS, 1) === 3000, "建てた時刻は最後に0から建てた約定");
ok(openedAt(FILLS, -1) === null, "ショートの建ては無い");
const ORD = [
  { coin: "BTC", isTrigger: true, orderType: "Stop Market", triggerPx: "48405.3", sz: "0.00378", reduceOnly: true },
  { coin: "BTC", isTrigger: true, orderType: "Take Profit Market", triggerPx: "56000", sz: "0.00378", reduceOnly: true },
  { coin: "BTC", isTrigger: false, orderType: "Limit", triggerPx: "0", sz: "1" },
  { coin: "ETH", isTrigger: true, orderType: "Stop Market", triggerPx: "1", sz: "1" },
];
const co = classifyOrders(ORD, 1);
ok(co.stop.length === 1 && co.stop[0].px === 48405.3, "損切りを見分ける");
ok(co.take.length === 1 && co.take[0].px === 56000, "利確を見分ける");

const POS = { coin: "BTC", szi: "0.00378", entryPx: "50953.0", positionValue: "190.0", unrealizedPnl: "-2.6", returnOnEquity: "-0.067",
              leverage: { type: "isolated", value: 5 }, liquidationPx: "41000.5", marginUsed: "38.5", cumFunding: { sinceOpen: "0.1" } };
const META = [{ universe: [{ name: "SOL" }, { name: "BTC" }] }, [{ markPx: "1" }, { markPx: "50265.0", midPx: "50264.5" }]];
const BOT = { heartbeat: now - 3 * 60_000, halts: [], day_halted: false, rest_until: 0, plan: { secret: "x" } };
function hlFetch({ state = { marginSummary: { accountValue: "995.2", totalMarginUsed: "38.5" }, withdrawable: "950", assetPositions: [{ position: POS }] },
                   fail = [], bot = BOT } = {}) {
  const seen = [];
  const f = async (url, init) => {
    if (url === env0.BOT_STATE_URL) { if (fail.includes("bot")) return new Response("x", { status: 500 }); return new Response(JSON.stringify(bot)); }
    ok(url === "https://api.hyperliquid-testnet.xyz/info", "テストネットの情報の窓口だけを使う");
    ok(init.method === "POST", "POST");
    const b = JSON.parse(init.body); seen.push(b);
    if (fail.includes(b.type)) return new Response("down", { status: 502 });
    const map = { clearinghouseState: state, frontendOpenOrders: ORD, metaAndAssetCtxs: META, userFills: FILLS };
    return new Response(JSON.stringify(map[b.type]));
  };
  f.seen = seen;
  return f;
}

let f = hlFetch(); let d = await collect(env0, f, now);
ok(d.ok === true && d.position && d.position.side === "ロング", "ロングを読む");
ok(d.position.size === 0.00378 && d.position.entry === 50953 && d.position.liq === 41000.5, "数量・建値・清算価格");
ok(d.position.margin_used === 38.5 && d.position.leverage === 5 && d.position.margin_mode === "分離", "使用証拠金・レバレッジ");
ok(d.position.upnl === -2.6, "含み損益");
ok(d.position.orders.stop[0].px === 48405.3 && d.position.opened_at === 3000, "損切りと建てた時刻");
ok(d.price.mark === 50265, "現在価格はBTCのマーク価格");
ok(d.network === "テストネット", "テストネットと分かる");
ok(d.bot.heartbeat === BOT.heartbeat && d.bot.stale === false && d.bot.halted === false, "ボットの見回り");
ok(f.seen.every(b => ["clearinghouseState", "frontendOpenOrders", "metaAndAssetCtxs", "userFills"].includes(b.type)), "読むだけの問い合わせしかしない");
const txt = JSON.stringify(d);
ok(!txt.includes("0xabc"), "ウォレットのアドレスは返さない");
ok(!txt.includes("secret"), "ボットの状態ファイルの中身は、見回りと停止の有無しか返さない");

d = await collect(env0, hlFetch({ state: { marginSummary: { accountValue: "0.0" }, assetPositions: [] } }), now);
ok(d.ok === false && !("position" in d) && d.errors.some(e => e.includes("HL_ADDRESS")), "資金0・建玉なしの口座はノーポジションと言わず、アドレス違いを疑う");
d = await collect(env0, hlFetch({ state: { marginSummary: {}, assetPositions: [] } }), now);
ok(d.ok === false && !("position" in d), "資金の値が無い口座もノーポジションと言わない");
d = await collect(env0, hlFetch({ state: { marginSummary: { accountValue: "1000" }, assetPositions: [] } }), now);
ok(d.ok === true && d.position === null, "正しく読めて建てていなければノーポジション");
ok(d.bot && d.bot.heartbeat === BOT.heartbeat && /^\d{4}-\d{2}-\d{2}/.test(d.version), "ノーポジションでもボットの見回りと版を返す");
d = await collect(env0, hlFetch({ state: { marginSummary: { accountValue: "900" }, assetPositions: [{ position: { ...POS, szi: "0.0" } }] } }), now);
ok(d.ok === true && d.position === null, "数量0はノーポジション");
d = await collect(env0, hlFetch({ state: { marginSummary: {}, assetPositions: [{ position: { ...POS, szi: "-0.01" } }] } }), now);
ok(d.position.side === "ショート" && d.position.size === 0.01, "ショートを読む");

d = await collect(env0, hlFetch({ fail: ["clearinghouseState"] }), now);
ok(d.ok === false && !("position" in d), "読めなければポジション欄そのものを出さない（ノーポジションと言わない）");
ok(d.errors.some(e => e.includes("ポジションを読めません")), "取得失敗を知らせる");
d = await collect(env0, hlFetch({ state: { error: "x" } }), now);
ok(d.ok === false && !("position" in d), "おかしな返事もノーポジションにしない");
d = await collect(env0, hlFetch({ fail: ["frontendOpenOrders", "userFills", "metaAndAssetCtxs"] }), now);
ok(d.ok === true && d.position && !d.position.orders && d.errors.length === 3, "注文・約定・価格が読めなくても、読めた分は出して失敗を知らせる");
d = await collect(env0, hlFetch({ fail: ["bot"] }), now);
ok(d.ok === true && !d.bot && d.errors.some(e => e.includes("見回り")), "ボットの状態が読めないのは別の失敗として知らせる");
d = await collect(env0, hlFetch({ bot: { ...BOT, heartbeat: now - 20 * 60_000 } }), now);
ok(d.bot.stale === true, "見回りが15分より前なら止まっている可能性");
d = await collect(env0, hlFetch({ bot: { ...BOT, halts: [{ mode: "halt_new" }], rest_until: now + 3600_000 } }), now);
ok(d.bot.halted === true && d.bot.rest_until === now + 3600_000, "停止と休みを知らせる");
d = await collect({ ...env0, HL_ADDRESS: "" }, hlFetch(), now);
ok(d.ok === false && !("position" in d), "アドレス未設定でもノーポジションと言わない");
f = hlFetch(); await collect({ ...env0, BOT_STATE_URL: "" }, f, now);
ok(true, "ボットの状態の場所が無くても動く");
{ // 本番の指定だと本番の情報の窓口を使う（今は使わないが、取り違えないことを確かめる）
  let used = null;
  await collect({ ...env0, HL_NETWORK: "mainnet", BOT_STATE_URL: "" }, async (url) => { used = url; return new Response("[]"); }, now);
  ok(used === "https://api.hyperliquid.xyz/info", "mainnet の指定のときだけ本番の窓口");
}

// --- 入口 ---
globalThis.fetch = async (url, init) => url.endsWith("/certs") ? certFetch(url) : hlFetch()(url, init);
const T = await jwt(good);
const get = (path, tok = T, method = "GET") => worker.fetch(new Request("https://dash.example" + path, { method, headers: tok ? { "Cf-Access-Jwt-Assertion": tok } : {} }), env0);
let r = await get("/", null);
ok(r.status === 403, "ログインしていなければ画面も出さない");
r = await get("/api/position", null);
ok(r.status === 403 && !(await r.text()).includes("50953"), "ログインしていなければ数字も出さない");
r = await get("/");
ok(r.status === 200 && (await r.text()).includes("ポジション管理室"), "ログインしていれば画面");
ok(r.headers.get("Cache-Control") === "no-store" && r.headers.get("X-Frame-Options") === "DENY", "保存させない・埋め込ませない");
ok(r.headers.get("Content-Security-Policy").includes("script-src 'self'"), "外のスクリプトを読ませない");
r = await get("/api/position");
const j = await r.json();
ok(j.ok && j.position.entry === 50953, "API が数字を返す");
r = await get("/app.js");
ok(r.status === 200 && (await r.text()).includes("/api/position"), "画面のスクリプト");
r = await get("/api/position", T, "POST");
ok(r.status === 405, "GET 以外は断る（閲覧専用）");
r = await get("/nothing");
ok(r.status === 404, "知らない場所は 404");

// 画面のスクリプトが文法として正しいこと
const appJs = await (await get("/app.js")).text();
try { new Function(appJs); ok(true, "app.js"); } catch (e) { ok(false, "app.js の文法: " + e.message); }
// 取引所の注文の窓口を使っていないこと
const src = (await import("node:fs")).readFileSync(new URL("./worker.js", import.meta.url), "utf8");
ok(!src.includes("/exchange"), "注文の窓口（/exchange）を使わない");

console.log(`計器盤の確かめ: ${pass} 件 OK, ${fail} 件 NG`);
process.exit(fail ? 1 : 0);
