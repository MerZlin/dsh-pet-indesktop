// 宿主退出前的最后一次合批：桥接的写盘是「80ms 合批 + unref 定时器」，定时器
// 不撑着事件循环（#362：DSH 桌面端更新要求宿主能优雅退出），所以进程退出时队列里
// 最后那一小段**整批丢掉**——实测：apply() 后立刻 process.exit(0)，连
// bridge/diagnostic 都不落盘，桌宠据此把「插件已加载」读成「插件没装」；
// 刚结束的 turn/end 丢掉则是「回合完成提醒」静默消失。
//
// 用**真子进程**验证，不在本进程里调 process.exit（那会把测试进程带走）。
import assert from "node:assert/strict";
import { spawnSync } from "node:child_process";
import fs from "node:fs";
import os from "node:os";
import path from "node:path";
import test from "node:test";
import { fileURLToPath } from "node:url";

const here = path.dirname(fileURLToPath(import.meta.url));
const bridgeIndex = path.resolve(here, "../integrations/dsh-pet-bridge/index.js");

// 假 ctx：只提供 apply() 用到的 on/get，够把 session/event 主通路跑通。
const child = `
import { pathToFileURL } from "node:url";
const mod = await import(pathToFileURL(process.env.BRIDGE_INDEX).href);
const handlers = new Map();
const ctx = {
  on(name, fn) { handlers.set(name, fn); return () => {}; },
  get() { return undefined; },
};
mod.apply(ctx);
const agent = { id: "a", session: { id: "s" }, ctx: { on: () => () => {}, effect: (fn) => fn() } };
handlers.get("agent/created")({ agent });
handlers.get("session/event")(agent.session, {
  type: "turn/end",
  data: { turn: 3, reason: { kind: "completed" } },
});
process.exit(0);   // 宿主优雅退出：这条记录还在 80ms 合批窗口里
`;

test("宿主退出时把还没合批的记录同步写盘", () => {
  const home = fs.mkdtempSync(path.join(os.tmpdir(), "dsh-pet-bridge-exit-"));
  try {
    const result = spawnSync(process.execPath, ["--input-type=module", "-e", child], {
      // 桥目录按平台从 APPDATA / HOME 推导（index.js 的 bridgeDir），三端都要隔离到
      // 临时目录：绝不能往 runner（或开发机）的真实家目录里写记录。
      env: {
        ...process.env,
        APPDATA: home,
        HOME: home,
        USERPROFILE: home,
        BRIDGE_INDEX: bridgeIndex,
      },
      encoding: "utf8",
      timeout: 30000,
    });
    assert.equal(result.status, 0, result.stderr);

    const base =
      process.platform === "win32"
        ? home
        : process.platform === "darwin"
          ? path.join(home, "Library", "Application Support")
          : path.join(home, ".config");
    const dir = path.join(base, "dsh-pet-bridge");
    const files = fs.existsSync(dir)
      ? fs.readdirSync(dir).filter((name) => name.endsWith(".jsonl"))
      : [];
    assert.equal(files.length, 1, "退出前入队的事件必须落盘（否则桌宠读不到最后那条）");

    const text = fs.readFileSync(path.join(dir, files[0]), "utf8");
    assert.match(text, /"event":"turn\/end"/, "退出前最后一条 turn/end 也要写出来");
    assert.match(text, /"event":"bridge\/diagnostic"/, "插件启动标记同样不许丢");
  } finally {
    fs.rmSync(home, { recursive: true, force: true });
  }
});
