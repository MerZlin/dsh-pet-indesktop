// DSH v2 通道的隔离与安全契约（B2/A10）。
//
// 这一批把作者 v2 的 HTTP+SSE 通道接进随包桥插件，但**默认不监听**：只有桌宠侧
// （Python 只读投影客户端）为这个 profile 写了启用文件，通道才起——没有消费者就
// 没有监听，结构上不存在「无人消费的回环端点」。因此每一格都在验这件事，外加
// 「开了也只有一个 profile 的口」「外部审批不碰本地权限」「断连/过期一律 fail
// closed」。
//
// 全部用真 http 请求打真监听端口，不用替身 transport：header 鉴权、SSE id/data、
// 410 过期这些是契约本身，mock 掉就只剩自说自话。
import assert from "node:assert/strict";
import { createServer as createNetServer } from "node:net";
import { mkdtempSync, existsSync, readFileSync, readdirSync, rmSync, writeFileSync } from "node:fs";
import { tmpdir } from "node:os";
import path from "node:path";
import test from "node:test";
import { fileURLToPath, pathToFileURL } from "node:url";

const here = path.dirname(fileURLToPath(import.meta.url));
const bridgeDir = path.resolve(here, "../integrations/dsh-pet-bridge");
const channelPath = path.join(bridgeDir, "channel.js");

const CONFIG = ".dsh-pet-channel.json";
const INFO = ".dsh-pet-channel.info.json";
const STATE = ".dsh-pet-channel.state.json";
const STATUS = ".dsh-pet-channel.status.json";

/** 去掉 JS 注释后的正文（禁词闸只看代码；注释里解释"为什么禁止"不算下发）。 */
function stripComments(src) {
  return src
    .replace(/\/\*[\s\S]*?\*\//g, "")
    .split("\n")
    .map((line) => {
      const idx = line.search(/(^|\s)\/\//);
      return idx >= 0 ? line.slice(0, idx) : line;
    })
    .join("\n");
}

/** 找一个当前空闲的端口（声明端口由桌宠侧先定，通道只许绑它）。 */
function freePort() {
  return new Promise((resolve, reject) => {
    const srv = createNetServer();
    srv.once("error", reject);
    srv.listen(0, "127.0.0.1", () => {
      const { port } = srv.address();
      srv.close(() => resolve(port));
    });
  });
}

/** 假 cordis ctx：只提供通道真正会碰的成员（get/effect/on/logger）。 */
function fakeCtx() {
  const effects = [];
  const handlers = new Map();
  return {
    effects,
    handlers,
    logger: { info() {} },
    get: () => undefined,
    effect(fn) {
      const dispose = fn();
      effects.push(dispose);
      return () => {
        if (typeof dispose === "function") dispose();
      };
    },
    on(name, fn) {
      handlers.set(name, fn);
    },
  };
}

function tmpRoot(label) {
  return mkdtempSync(path.join(tmpdir(), `dsh-channel-${label}-`));
}

/** 桥目录的三平台落点，判据与 `integrations/dsh-pet-bridge/index.js` 同一份：
 *  win32 = `%APPDATA%`、darwin = `~/Library/Application Support`、其他 = `~/.config`。 */
function bridgeDirFor(root) {
  if (process.platform === "darwin") {
    return path.join(root, "Library", "Application Support", "dsh-pet-bridge");
  }
  if (process.platform === "win32") {
    return path.join(root, "dsh-pet-bridge");
  }
  return path.join(root, ".config", "dsh-pet-bridge");
}

/** 把三个平台的"家目录/配置根"都指到同一个临时根，并在结束后原样还原。
 *  Node 的 `os.homedir()` 在 POSIX 读 `HOME`、在 Windows 读 `USERPROFILE`，
 *  只设 `APPDATA` 的用例在 Linux/macOS 上会写到真实家目录（那正是 CI 上红、本机绿的原因）。 */
function redirectHome(root) {
  const backup = {
    APPDATA: process.env.APPDATA,
    HOME: process.env.HOME,
    USERPROFILE: process.env.USERPROFILE,
  };
  process.env.APPDATA = root;
  process.env.HOME = root;
  process.env.USERPROFILE = root;
  return () => {
    for (const [key, value] of Object.entries(backup)) {
      if (value === undefined) delete process.env[key];
      else process.env[key] = value;
    }
  };
}

/** 桌宠侧的启用动作：写每 profile 的配置（不含 token）。 */
function enableChannel(root, cfg) {
  writeFileSync(path.join(root, CONFIG), JSON.stringify({ version: 1, enabled: true, ...cfg }), "utf8");
}

/** 起通道并等到真结论（listening / 明确失败）。 */
async function start(root) {
  const { applyChannel } = await channel();
  const handle = applyChannel(fakeCtx(), { dataDir: root });
  if (!handle) return null;
  const ok = await handle.ready;
  return ok ? handle : null;
}

/** 起一个带审批闸的通道，返回 (handle, gate)。 */
async function withGate(root, port) {
  enableChannel(root, { port });
  const handle = await start(root);
  assert.ok(handle, "启用后必须真的监听");
  const on = [];
  const agent = { ctx: { on: (name, fn) => on.push([name, fn]) }, session: null };
  handle.attachGate(agent, "session-a");
  const gate = on.find(([name]) => name === "tools/pre-execute")?.[1];
  assert.equal(typeof gate, "function", "闸必须挂在 tools/pre-execute 上");
  return { handle, gate };
}

async function getJson(origin, pathname, token) {
  const res = await fetch(origin + pathname, {
    headers: token ? { "x-pet-token": token } : {},
  });
  let body = null;
  try {
    body = await res.json();
  } catch {
    body = null;
  }
  return { status: res.status, body };
}

async function postJson(origin, pathname, token, payload) {
  const res = await fetch(origin + pathname, {
    method: "POST",
    headers: {
      "content-type": "application/json",
      ...(token ? { "x-pet-token": token } : {}),
    },
    body: JSON.stringify(payload ?? {}),
  });
  let body = null;
  try {
    body = await res.json();
  } catch {
    body = null;
  }
  return { status: res.status, body };
}

/** 端口上没人听（true = 能绑上 = 没有监听者）。 */
function nobodyListening(port) {
  return new Promise((resolve) => {
    const srv = createNetServer();
    srv.once("error", () => resolve(false));
    srv.listen(port, "127.0.0.1", () => srv.close(() => resolve(true)));
  });
}

/** 读前 `want` 条 SSE 帧，够了就断开（读不到就在 5s 内失败，不挂住整轮）。 */
async function readSse(origin, token, query = "", want = 1) {
  const controller = new AbortController();
  const deadline = AbortSignal.timeout(5000);
  const signal = AbortSignal.any([controller.signal, deadline]);
  const res = await fetch(origin + "/pet/events" + query, {
    headers: token ? { "x-pet-token": token } : {},
    signal,
  });
  if (res.status !== 200) {
    if (res.body) await res.body.cancel();
    return { status: res.status, frames: [] };
  }
  const reader = res.body.getReader();
  const decoder = new TextDecoder();
  let buf = "";
  const frames = [];
  try {
    while (frames.length < want) {
      const { value, done } = await reader.read();
      if (done) break;
      buf += decoder.decode(value, { stream: true });
      let idx;
      while ((idx = buf.indexOf("\n\n")) >= 0) {
        const block = buf.slice(0, idx);
        buf = buf.slice(idx + 2);
        const dataLine = block.split("\n").find((l) => l.startsWith("data:"));
        if (dataLine) frames.push(JSON.parse(dataLine.slice(5).trim()));
      }
    }
  } finally {
    controller.abort();
  }
  return { status: 200, frames };
}

const DANGEROUS = { name: "bash", input: JSON.stringify({ command: "rm -rf build" }) };

/** 按需 import：不用模块级变量，单测单独跑也不会拿到 undefined。 */
async function channel() {
  return import(pathToFileURL(channelPath).href);
}

test("channel.js 导出作者 v2 的纯函数与 applyChannel", async () => {
  const mod = await import(pathToFileURL(channelPath).href);
  for (const name of [
    "applyChannel",
    "frameOf",
    "approvalFingerprint",
    "sameCommandFamily",
    "isInternalUser",
  ]) {
    assert.equal(typeof mod[name], "function", `channel.js 必须导出 ${name}`);
  }
  // 静态闸：明文命令文件通道（petcmd）、调试面、query token、危险默认一律不许复活。
  const code = stripComments(readFileSync(channelPath, "utf8"));
  for (const banned of [
    "petcmd",
    "pet/command",
    "writePetCommand",
    "/pet/debug",
    "danger-full-access",
    "searchParams.get('token')",
    'searchParams.get("token")',
  ]) {
    assert.ok(!code.includes(banned), `channel.js 不得含已禁用机制/危险默认: ${banned}`);
  }
});

test("channel.js 零外部依赖（只 import node: 内置与相对路径）", () => {
  const source = readFileSync(channelPath, "utf8");
  const specifiers = [...source.matchAll(/from\s+["']([^"']+)["']/g)].map((m) => m[1]);
  const bare = specifiers.filter((s) => !s.startsWith("node:") && !s.startsWith("."));
  assert.deepEqual(bare, [], `channel.js 不得 import 裸包: ${bare.join(", ")}`);
});

test("没有桌宠侧启用文件时通道不监听（不发布无人消费的回环端点）", async () => {
  const root = tmpRoot("disabled");
  try {
    const port = await freePort();
    const ctx = fakeCtx();
    const { applyChannel } = await channel();
    const handle = applyChannel(ctx, { dataDir: root, port });
    assert.equal(handle, null, "未启用时 applyChannel 必须返回 null（不起监听）");
    assert.equal(ctx.effects.length, 0, "未启用时不得注册任何 effect");
    assert.equal(await nobodyListening(port), true, "未启用时该端口必须没人听");
    assert.equal(existsSync(path.join(root, INFO)), false,
      "未启用时不得留下 info 文件（否则桌面端会以为通道活着）");
  } finally {
    rmSync(root, { recursive: true, force: true });
  }
});

test("enabled:false 与配置缺失同样不监听", async () => {
  const root = tmpRoot("explicit-off");
  try {
    const port = await freePort();
    writeFileSync(path.join(root, CONFIG),
      JSON.stringify({ version: 1, enabled: false, port }), "utf8");
    const { applyChannel } = await channel();
    assert.equal(applyChannel(fakeCtx(), { dataDir: root }), null);
    assert.equal(await nobodyListening(port), true);
  } finally {
    rmSync(root, { recursive: true, force: true });
  }
});

test("非回环 host 与危险权限档位一律拒绝启动（fail closed）", async () => {
  const root = tmpRoot("bad-config");
  try {
    const port = await freePort();
    const { applyChannel } = await channel();
    for (const bad of [
      { host: "0.0.0.0", port },
      { host: "192.168.1.10", port },
      { host: "127.0.0.1", port, sandboxMode: "danger-full-access" },
    ]) {
      writeFileSync(path.join(root, CONFIG),
        JSON.stringify({ version: 1, enabled: true, ...bad }), "utf8");
      assert.equal(applyChannel(fakeCtx(), { dataDir: root }), null,
        `不该为危险/非回环配置起监听: ${JSON.stringify(bad)}`);
      const status = JSON.parse(readFileSync(path.join(root, STATUS), "utf8"));
      assert.equal(status.listening, false);
      assert.ok(["non_loopback_host", "sandbox_override_refused"].includes(status.error),
        `拒绝原因必须点名: ${status.error}`);
    }
    assert.equal(await nobodyListening(port), true);
  } finally {
    rmSync(root, { recursive: true, force: true });
  }
});

test("端口被占时明确失败、不换端口、不留 info（两 profile 抢端口不静默）", async () => {
  const root = tmpRoot("port-in-use");
  const squatter = createNetServer();
  let handle = null;
  try {
    const port = await freePort();
    await new Promise((resolve) => squatter.listen(port, "127.0.0.1", resolve));
    enableChannel(root, { port });
    const { applyChannel } = await channel();
    handle = applyChannel(fakeCtx(), { dataDir: root });
    assert.ok(handle, "句柄照给，结论由 ready/status 说清");
    assert.equal(await handle.ready, false, "EADDRINUSE 必须 fail closed，不得静默换端口");
    const status = JSON.parse(readFileSync(path.join(root, STATUS), "utf8"));
    assert.equal(status.listening, false);
    assert.equal(status.error, "port_in_use");
    assert.equal(existsSync(path.join(root, INFO)), false);
  } finally {
    if (handle) await handle.close();
    await new Promise((resolve) => squatter.close(resolve));
    rmSync(root, { recursive: true, force: true });
  }
});

test("token 只认请求头：query token 一律 401，未鉴权 ping 不泄漏会话事实", async () => {
  const root = tmpRoot("auth");
  let handle = null;
  try {
    enableChannel(root, { port: await freePort() });
    handle = await start(root);
    assert.ok(handle);
    assert.ok(handle.token && handle.token.length >= 32, "token 必须是真随机串");
    assert.match(handle.origin, /^http:\/\/127\.0\.0\.1:\d+$/);

    const okPing = await getJson(handle.origin, "/pet/approvals", handle.token);
    assert.equal(okPing.status, 200);
    assert.deepEqual(okPing.body.items, []);

    // query 里带 token 不再被接受（EventSource 才需要它，我们的客户端能设头）。
    const queryRes = await fetch(`${handle.origin}/pet/approvals?token=${handle.token}`);
    assert.equal(queryRes.status, 401, "query token 必须被拒");
    if (queryRes.body) await queryRes.body.cancel();

    // 完全不带凭据的 ping：只回身份，不回会话/审批/计数等事实。
    const anon = await getJson(handle.origin, "/pet/ping", "");
    assert.equal(anon.status, 200);
    assert.equal(anon.body.ok, true);
    assert.equal(anon.body.plugin, "dsh-pet-bridge");
    for (const key of ["sessionId", "token", "pending", "approved", "rejected", "clients"]) {
      assert.equal(key in anon.body, false, `未鉴权 ping 不得回 ${key}`);
    }
  } finally {
    if (handle) await handle.close();
    rmSync(root, { recursive: true, force: true });
  }
});

test("token 只落 info 一处，退出时擦除（C5）", async () => {
  const root = tmpRoot("token-files");
  let handle = null;
  try {
    enableChannel(root, { port: await freePort() });
    handle = await start(root);
    assert.ok(handle);
    const seen = [];
    for (const name of [INFO, STATE, STATUS]) {
      const p = path.join(root, name);
      if (!existsSync(p)) continue;
      if (readFileSync(p, "utf8").includes(handle.token)) seen.push(name);
    }
    assert.deepEqual(seen, [INFO], "token 只允许出现在 info 文件里");
    const state = JSON.parse(readFileSync(path.join(root, STATE), "utf8"));
    assert.equal("token" in state, false, "state 不得持久化 token");
    const infoPath = path.join(root, INFO);
    assert.equal(existsSync(infoPath), true);
    await handle.close();
    handle = null;
    assert.equal(existsSync(infoPath), false, "退出后 info（含 token）必须被删除");
  } finally {
    if (handle) await handle.close();
    rmSync(root, { recursive: true, force: true });
  }
});

test("两个 profile 各有自己的 state/token/端口，互不覆盖（C4）", async () => {
  const rootA = tmpRoot("profile-a");
  const rootB = tmpRoot("profile-b");
  let a = null;
  let b = null;
  try {
    const portA = await freePort();
    const portB = await freePort();
    assert.notEqual(portA, portB);
    enableChannel(rootA, { port: portA });
    enableChannel(rootB, { port: portB });
    a = await start(rootA);
    b = await start(rootB);
    assert.ok(a && b, "两个 profile 必须同时起得来");
    assert.notEqual(a.token, b.token, "token namespace 必须按 profile 隔离");
    assert.notEqual(a.origin, b.origin);
    const infoA = JSON.parse(readFileSync(path.join(rootA, INFO), "utf8"));
    const infoB = JSON.parse(readFileSync(path.join(rootB, INFO), "utf8"));
    assert.equal(infoA.port, portA);
    assert.equal(infoB.port, portB);
    // state 必须落在**各自 profile 的目录里**：作者版用一份固定的
    // `~/.dsh/pet-channel/state.json` 跨 profile 共享，web/desktop 同时在线就会
    // 互相覆盖 lane/archived。这一格就是那个形状的反例。
    assert.equal(existsSync(path.join(rootA, STATE)), true,
      `profile A 的 state 必须写在自己的目录下: ${rootA}`);
    assert.equal(existsSync(path.join(rootB, STATE)), true,
      `profile B 的 state 必须写在自己的目录下: ${rootB}`);
    // 用一个 profile 的 token 打另一个 profile：必须 401。
    const cross = await getJson(b.origin, "/pet/approvals", a.token);
    assert.equal(cross.status, 401, "跨 profile token 不得通用");
  } finally {
    if (a) await a.close();
    if (b) await b.close();
    rmSync(rootA, { recursive: true, force: true });
    rmSync(rootB, { recursive: true, force: true });
  }
});

test("审批默认开启（fail closed）：挂卡 → 同意后一次性放行 → 未知/迟到 410", async () => {
  const root = tmpRoot("approval");
  let handle = null;
  try {
    const started = await withGate(root, await freePort());
    handle = started.handle;
    const gate = started.gate;
    assert.equal(handle.askApproval, true,
      "默认必须要求桌宠点头，不得随包下发 askApproval:false");

    let nextCalled = 0;
    const verdict = gate(DANGEROUS, () => { nextCalled += 1; }, "session-a");
    assert.equal(nextCalled, 0, "危险命令不得直接放行");
    assert.match(verdict.reason, /bash/, "拒批必须告诉模型被拦下的是什么工具");

    const pending = await getJson(handle.origin, "/pet/approvals", handle.token);
    assert.equal(pending.body.items.length, 1);
    const id = pending.body.items[0].id;

    // 同意 → 该会话拿到一次性通行证；同一条命令的续跑（尾部追加探针）也不再问。
    const answered = await postJson(handle.origin, "/pet/answer", handle.token, { id, allow: true });
    assert.equal(answered.status, 200);
    gate(DANGEROUS, () => { nextCalled += 1; }, "session-a");
    assert.equal(nextCalled, 1, "同意后同一条命令必须放行");
    const probe = { name: "bash", input: JSON.stringify({ command: 'rm -rf build; "exit=$LASTEXITCODE"' }) };
    gate(probe, () => { nextCalled += 1; }, "session-a");
    assert.equal(nextCalled, 2, "尾部只追加退出码探针时算同一个操作，不再弹卡");
    gate({ name: "bash", input: JSON.stringify({ command: "rm -rf build; rm -rf dist" }) },
      () => { nextCalled += 1; }, "session-a");
    assert.equal(nextCalled, 2, "尾部追加了另一个危险动作时必须重新问");

    // 重复 answer 幂等 200；未知/过期 410（桌面端据此收卡片，不再自动重发）。
    const late = await postJson(handle.origin, "/pet/answer", handle.token, { id, allow: true });
    assert.equal(late.status, 200, "重复 answer 幂等 200");
    const unknown = await postJson(handle.origin, "/pet/answer", handle.token,
      { id: "no-such-id", allow: true });
    assert.equal(unknown.status, 410, "未知/过期审批必须 410");
  } finally {
    if (handle) await handle.close();
    rmSync(root, { recursive: true, force: true });
  }
});

test("非危险工具不问、拿不到参数按危险处理、拒绝后不再放行", async () => {
  const root = tmpRoot("approval-scope");
  let handle = null;
  try {
    const started = await withGate(root, await freePort());
    handle = started.handle;
    const gate = started.gate;
    let calls = 0;
    const pass = () => { calls += 1; };
    gate({ name: "read", input: JSON.stringify({ path: "a.txt" }) }, pass, "session-a");
    assert.equal(calls, 1, "只读工具不该弹卡");
    gate({ name: "write", input: JSON.stringify({}) }, pass, "session-a");
    assert.equal(calls, 1, "写文件但拿不到 path：按危险处理");
    gate({ name: "bash", input: JSON.stringify({}) }, pass, "session-a");
    assert.equal(calls, 1, "shell 但拿不到命令：按危险处理");

    const pending = await getJson(handle.origin, "/pet/approvals", handle.token);
    assert.equal(pending.body.items.length, 1);
    const id = pending.body.items.at(-1).id;
    const denied = await postJson(handle.origin, "/pet/answer", handle.token, { id, allow: false });
    assert.equal(denied.status, 200);
    gate({ name: "bash", input: JSON.stringify({}) }, pass, "session-a");
    assert.equal(calls, 1, "拒绝后不得留下通行证");
  } finally {
    if (handle) await handle.close();
    rmSync(root, { recursive: true, force: true });
  }
});

test("SSE：真帧可读、hello 带 bootId、未来游标 reset=true、裸连 401", async () => {
  const root = tmpRoot("sse");
  let handle = null;
  try {
    const started = await withGate(root, await freePort());
    handle = started.handle;
    // 制造几帧真事件（两次挂卡：第二张会取消第一张），帧环就有多个 seq，
    // 游标语义才有参照。`since=0` 在契约里是「没有游标」，不是「从头回放」。
    started.gate(DANGEROUS, () => {}, "session-a");
    started.gate(DANGEROUS, () => {}, "session-a");

    const fresh = await readSse(handle.origin, handle.token, "", 1);
    assert.equal(fresh.frames[0].kind, "hello");
    assert.equal(fresh.frames[0].bootId, handle.bootId);
    assert.equal(fresh.frames[0].reset, false);

    // 帧环里已有帧：since 落在环内不算过期，并且能把其后的帧回放出来。
    const replay = await readSse(handle.origin, handle.token, "?since=1", 2);
    assert.equal(replay.frames[0].reset, false);
    assert.equal(replay.frames[1].seq, 2, "since 回放必须给出游标之后的帧");
    assert.equal(replay.frames[1].kind, "approval-resolved");

    const future = await readSse(handle.origin, handle.token, "?since=99999", 1);
    assert.equal(future.frames[0].reset, true, "未来游标（环对不上）必须 reset=true");

    const bare = await readSse(handle.origin, "", "", 1);
    assert.equal(bare.status, 401, "SSE 也必须带 token");
  } finally {
    if (handle) await handle.close();
    rmSync(root, { recursive: true, force: true });
  }
});

test("没有 agents/sessionQuery 服务时通道仍起、prompt 明确 503（不假装跑起来）", async () => {
  const root = tmpRoot("no-services");
  let handle = null;
  try {
    enableChannel(root, { port: await freePort() });
    handle = await start(root);
    assert.ok(handle, "服务缺失不得让整个通道/插件加载失败（inject 保持 []）");
    const res = await postJson(handle.origin, "/pet/prompt", handle.token, { text: "hi" });
    assert.equal(res.status, 503);
    assert.equal(res.body.error, "services_unavailable");
    const ping = await getJson(handle.origin, "/pet/ping", handle.token);
    assert.equal(ping.status, 200);
    assert.equal(ping.body.ready, false);
  } finally {
    if (handle) await handle.close();
    rmSync(root, { recursive: true, force: true });
  }
});

test("通道绝不写明文命令文件（petcmd）", async () => {
  const root = tmpRoot("no-petcmd");
  let handle = null;
  try {
    const started = await withGate(root, await freePort());
    handle = started.handle;
    started.gate(DANGEROUS, () => {}, "session-a");
    await postJson(handle.origin, "/pet/prompt", handle.token, { text: "/pet say hi" });
    const names = readdirSync(root);
    assert.deepEqual(names.filter((n) => /petcmd|pet\/command/i.test(n)), [],
      `桥目录不得出现命令文件: ${names.join(", ")}`);
    for (const name of names) {
      if (!name.endsWith(".jsonl")) continue;
      assert.ok(!readFileSync(path.join(root, name), "utf8").includes("/pet say"),
        `${name} 不得含明文命令正文`);
    }
  } finally {
    if (handle) await handle.close();
    rmSync(root, { recursive: true, force: true });
  }
});

test("inject 保持空数组：无 agents/sessionQuery 也照写 jsonl，且通道不起监听（C2）", async () => {
  // 作者 v2 的 inject 是 ["agents","sessionQuery","tools"]；cordis 的语义是
  // "任一服务缺失就整个插件不加载"——用户的 dsh 是 0.1.5-rc.2，那样会让状态桥
  // 整链消失（症状是"桌宠不响应"，不是报错）。这一格就是那个反例的可执行版。
  const root = tmpRoot("inject-empty");
  const restoreHome = redirectHome(root);
  try {
    const mod = await channel().then(() => import(
      pathToFileURL(path.join(bridgeDir, "index.js")).href));
    assert.deepEqual(mod.inject, [], "inject 必须保持空数组");
    const ctx = fakeCtx();
    mod.apply(ctx, {});
    // 状态桥第一条永远是 bridge/diagnostic（在 apply() 里同步落队）。
    const dir = bridgeDirFor(root);
    const deadline = Date.now() + 4000;
    let files = [];
    while (Date.now() < deadline) {
      files = existsSync(dir) ? readdirSync(dir).filter((n) => n.endsWith(".jsonl")) : [];
      if (files.length) break;
      await new Promise((r) => setTimeout(r, 50));
    }
    assert.ok(files.length > 0, "无任何注入服务时状态桥仍必须写盘");
    const text = files.map((n) => readFileSync(path.join(dir, n), "utf8")).join("");
    assert.match(text, /bridge\/diagnostic/, "首条必须是 bridge/diagnostic");
    // 通道没有启用文件 → 不监听、不留 info。
    assert.equal(existsSync(path.join(root, INFO)), false);
    await new Promise((r) => setTimeout(r, 150));
  } finally {
    restoreHome();
    rmSync(root, { recursive: true, force: true });
  }
});

test("重复 apply 幂等：同一 profile 拿回同一句柄，绝不加 exit 监听（MaxListeners 真因）", async () => {
  // 真机形态：cordis 的 HMR/重载会在**同一进程**里重新 apply 插件。旧实现每次
  // 都 process.once('exit') 一次 → 第 11 次就是
  // `MaxListenersExceededWarning: 11 exit listeners`，并且每轮都留一个永不释放的
  // 闭包 + 试图再绑一次同一端口。
  const root = tmpRoot("reapply");
  let handle = null;
  try {
    enableChannel(root, { port: await freePort() });
    const baseline = process.listenerCount("exit");
    handle = await start(root);
    assert.ok(handle);
    const afterFirst = process.listenerCount("exit");
    assert.ok(afterFirst <= baseline + 1,
      `首次启用最多加一个 exit 监听（基线 ${baseline}，实得 ${afterFirst}）`);

    // 同一 profile 连续 apply 12 次：必须拿到同一个句柄，监听数一位不涨。
    for (let i = 0; i < 12; i += 1) {
      const again = await start(root);
      assert.equal(again, handle, `第 ${i + 1} 次重复 apply 必须拿回同一句柄`);
    }
    assert.equal(process.listenerCount("exit"), afterFirst,
      "重复 apply 不得增加 exit 监听（这就是那条 warning 的根因）");
    // 端口仍然只有一个监听者，且 ping 正常（没有被"第二次绑定失败"弄死）。
    const ping = await getJson(handle.origin, "/pet/ping", handle.token);
    assert.equal(ping.status, 200);
    assert.equal(ping.body.bootId, handle.bootId);
  } finally {
    if (handle) await handle.close();
    rmSync(root, { recursive: true, force: true });
  }
});

test("停用 → 再启用：真的换新实例、端口能重新绑上、监听数不涨", async () => {
  const root = tmpRoot("cycle");
  try {
    const port = await freePort();
    enableChannel(root, { port });
    const baseline = process.listenerCount("exit");
    const handles = [];
    for (let i = 0; i < 6; i += 1) {
      const handle = await start(root);
      assert.ok(handle, `第 ${i + 1} 轮必须起得来（旧实例已收）`);
      assert.equal(handle.port, port);
      handles.push(handle);
      // 关掉之后 info 必须消失（不能留一个"看起来活着"的端点）
      await handle.close();
      assert.equal(existsSync(path.join(root, INFO)), false);
      assert.equal(await nobodyListening(port), true, "关掉后端口必须真的空出来");
    }
    assert.equal(new Set(handles).size, handles.length, "每轮都必须是新实例");
    assert.ok(process.listenerCount("exit") <= baseline + 1,
      `6 轮启停后 exit 监听不得累积（基线 ${baseline}，实得 ${process.listenerCount("exit")}）`);

    // 停用配置：在跑的实例必须被收掉，且不起新监听。
    enableChannel(root, { port });
    const live = await start(root);
    assert.ok(live);
    writeFileSync(path.join(root, CONFIG), JSON.stringify({ version: 1, enabled: false }), "utf8");
    const { applyChannel } = await channel();
    assert.equal(applyChannel(fakeCtx(), { dataDir: root }), null,
      "配置停用后 apply 必须返回 null");
    // retire 是异步收口：给端口一点时间真的空出来。
    let freed = false;
    const deadline = Date.now() + 5000;
    while (Date.now() < deadline) {
      if (await nobodyListening(port)) { freed = true; break; }
      await new Promise((r) => setTimeout(r, 50));
    }
    assert.equal(freed, true, "停用必须真的把监听收掉");
  } finally {
    rmSync(root, { recursive: true, force: true });
  }
});

test("端口声明变了 → 旧实例被收掉、按新端口重起（端口是契约）", async () => {
  const root = tmpRoot("port-change");
  let handle = null;
  try {
    const portA = await freePort();
    const portB = await freePort();
    enableChannel(root, { port: portA });
    handle = await start(root);
    assert.equal(handle.port, portA);

    enableChannel(root, { port: portB });
    const moved = await start(root);
    assert.ok(moved, "换端口后必须能起");
    assert.equal(moved.port, portB);
    assert.notEqual(moved, handle, "换端口必须换实例");
    assert.equal(await nobodyListening(portA), true, "旧端口必须真的释放");
    handle = moved;
  } finally {
    if (handle) await handle.close();
    rmSync(root, { recursive: true, force: true });
  }
});
