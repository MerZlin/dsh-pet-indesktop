/**
 * dsh-pet-channel —— 让桌宠当 DSH 的另一个**客户端**（可选外部后端）。
 *
 * 形状直接复用作者线 v2（同许可、同协议、作者自研）：桌宠 → POST /pet/prompt，
 * 桌宠 ← GET /pet/events（SSE），桌宠 → POST /pet/answer|cancel，另有
 * /pet/history|approvals|sessions|new。纯函数（frameOf / approvalFingerprint /
 * sameCommandFamily / isInternalUser）逐字保留，便于单测。
 *
 * 与我方旧只读状态桥的关系（关键边界）
 * ==================================
 * 旧桥（index.js）写脱敏状态 JSONL 给桌宠做动画/提醒，它是**桌面状态源**，
 * 本文件的通道**不替换它、也不写它**。通道是净新增的可选外部后端：外部 DSH
 * 拥有独立的 session/审批/执行事实，桌宠只读投影，不合并为本地 authority。
 *
 * 因此本文件相对作者 v2 做了六处**减法/加固**（每一处都有独立用例）：
 *  1. 删掉明文命令文件通道（`dsh-petcmd-<pid>.jsonl`）。它写进旧桥目录、名字
 *     匹配 `dsh*.jsonl`，会让明文命令进入状态 tailer 并触发「未知桥接事件」，
 *     而且我方没有任何消费者。删掉不给模型 → 文件 → 桌宠这条路；
 *  2. 删掉 `/pet/debug/*`（调试面不进发布包）与 pet_control 工具/斜杠命令；
 *  3. **默认不监听**：只有桌宠侧（`pet/agent_link/dsh_channel.py`）为这个
 *     profile 写了 `<profile>/.dsh-pet-channel.json` 且 `enabled:true` 才起监听。
 *     没有消费者就没有端口，结构上不存在「无人消费的回环端点」；
 *  4. 每 profile 独立端口/state/token namespace（作者版固定 6791 + 共享
 *     `~/.dsh/pet-channel/state.json`，web/desktop 同时在线会互相覆盖）；
 *  5. 不下发 `danger-full-access`、不默认 `askApproval:false`：权限档位只在显式
 *     配置且属于安全集合时才应用，危险档位直接拒绝启动；
 *  6. token 只进请求头（没有 `?token=` 回退——我们的客户端能设头），每代次
 *     重新生成，只落 info 文件一处并在退出时删除。日志/异常/state/事件与
 *     未鉴权响应里都没有 token。
 *
 * 「外部 approval 不改变本地 permission」是结构性的：本文件的审批闸只拦 DSH
 * 自己的工具调用，答复只回 DSH；桌宠侧没有任何把答复写进本地 permission 的路径。
 */
import { createServer } from 'node:http'
import { createHash, randomBytes, randomUUID } from 'node:crypto'
import { existsSync, mkdirSync, readFileSync, rmSync, writeFileSync } from 'node:fs'
import { dirname, join, resolve } from 'node:path'
import { fileURLToPath } from 'node:url'

const VERSION = '2.0.0'

/**
 * 每 profile 一个活实例（`dataDir -> handle`）。
 *
 * 为什么必须有这张表：cordis 的 HMR/`include` 重载会在**同一进程**里重新 apply
 * 插件（`cordis-plugin-hmr` 的 reload 路径）。没有这张表时，每重载一次就会：
 *   ① 再起一个 http server（同一端口第二次必然 EADDRINUSE，通道变"死"）；
 *   ② 再挂一个 `process.once('exit')`——这正是实测的
 *      `MaxListenersExceededWarning: 11 exit listeners`（默认上限 10）的真因，
 *      而每次重载都多留一个永不释放的闭包。
 * 现在重复 apply 直接拿回同一个句柄；真正要换端口/换配置时由 apply 显式收掉旧的。
 */
const LIVE_CHANNELS = new Map()

/** exit 钩子只装一次（装 N 次就是上面那条 warning）。 */
let EXIT_HOOK_INSTALLED = false

function installExitHook() {
  if (EXIT_HOOK_INSTALLED) return
  EXIT_HOOK_INSTALLED = true
  process.once('exit', () => {
    for (const handle of LIVE_CHANNELS.values()) {
      try { rmSync(handle.infoPath, { force: true }) } catch { /* noop */ }
    }
  })
}

/** 每 profile 的通道文件（都在该 profile 目录下，天然按 profile 分区）。 */
const CONFIG_FILE = '.dsh-pet-channel.json'
const INFO_FILE = '.dsh-pet-channel.info.json'
const STATE_FILE = '.dsh-pet-channel.state.json'
const STATUS_FILE = '.dsh-pet-channel.status.json'

/** 只许回环：通道对外只服务本机桌宠，非回环一律拒绝启动。 */
const LOOPBACK_HOSTS = new Set(['127.0.0.1', 'localhost', '::1'])

/**
 * 允许显式指定的权限档位。`danger-full-access` **不在**集合里：通道不得把 DSH
 * 的权限档位抬到比 profile 默认更宽（那是 dsh 自己的设置，不是通道的事）。
 */
const ALLOWED_SANDBOX = new Set(['', 'read-only', 'workspace-write'])

const DEFAULTS = {
  host: '127.0.0.1',
  port: 0,
  //: 默认要求桌宠点头（fail closed）。作者版默认 false 并随包下发，我们不允许
  //: 「随包把外部 DSH 默认成免审批」。
  askApproval: true,
  //: 空 = 不碰权限档位（保持 profile 默认）。
  sandboxMode: '',
  agentPreset: 'cordis',
  pollMs: 300,
  maxTurns: 0,
  maxBodyBytes: 2 * 1024 * 1024,
  grantMinutes: 5,
  //: 审批等待上限：超时自动取消，避免 DSH 的 whenIdle 永久挂起。
  approvalTimeoutMinutes: 10,
}

const SHELL_TOOLS = new Set(['bash', 'ops_bash', 'pwsh', 'shell'])
const FILE_WRITE_TOOLS = new Set(['write', 'edit', 'multi_edit', 'apply_patch', 'ops_replace'])
/**
 * 危险命令：只在「命令行的开头，或者 ; & | 之后」才算数。
 * 之前写成 /format\b/ 会把 `Format-Table` 这种只读命令也判成危险（2026-10-27 实测误拦）。
 */
const DESTRUCTIVE_CMD = /(^|[;&|]\s*|\bthen\s+|\bdo\s+)(rm|del|rd|rmdir|remove-item|erase|format-volume|diskpart|shutdown|taskkill|stop-process|kill|reg\s+delete|net\s+user|takeown|icacls|cipher\s+\/w)\b|\bformat\s+[a-z]:/i

const textOf = (content) => {
  if (typeof content === 'string') return content
  if (!Array.isArray(content)) return ''
  return content
    .filter((b) => b && b.type === 'text' && typeof b.text === 'string')
    .map((b) => b.text)
    .join('')
}

//: DSH 0.2.0 实测用 `reasoning` 块，桌面端与历史里也出现过 `thinking`/`thought`；
//: 一块思维链可以有多段（同一 step 里多条），段落之间用空行分隔。
const reasoningOf = (content) => {
  if (!Array.isArray(content)) return ''
  return content
    .filter((b) => b && ['thinking', 'reasoning', 'thought'].includes(String(b.type)))
    .map((b) => String(b.text ?? b.reasoning ?? ''))
    .filter((t) => t !== '')
    .join('\n\n')
}

//: DSH 每轮会写多条 UserMessage，只有 source.kind="user" 才是真人输入；
//: runtime-context / skill-catalog / time-context / plugin 都是注入的上下文。
export const isInternalUser = (ev) => {
  const source = ev?.data?.source ?? ev?.data?.message?.source
  const kind = String(source?.kind ?? '')
  return kind !== '' && kind !== 'user'
}

const PET_CONTEXT_MARK = '【桌宠上下文·仅供理解】'
const USER_TEXT_MARK = '【用户】'
const stripPetContext = (text) => {
  const value = String(text ?? '')
  if (!value.startsWith(PET_CONTEXT_MARK)) return value
  const index = value.lastIndexOf(USER_TEXT_MARK)
  return index >= 0 ? value.slice(index + USER_TEXT_MARK.length).trim() : value
}

const clip = (s, n) => {
  const t = String(s ?? '')
  return t.length > n ? `${t.slice(0, n)}…` : t
}

/** 工具参数真实形状是 `{ name, arguments: "{json 字符串}" }`（qq-group 踩过）。 */
function toolArgs(exec) {
  const raw = exec?.input ?? exec?.args ?? exec?.params ?? exec?.arguments
  if (raw == null) return {}
  if (typeof raw === 'string') {
    try { return JSON.parse(raw) } catch { return {} }
  }
  return typeof raw === 'object' ? raw : {}
}

//: 审批只对「真正要执行的东西」负责：DSH 在同意后的续跑里会改写 description，
//: 把说明文字算进哈希会让一次性通行证永远匹配不上——每次重试都再弹一张卡。
const APPROVAL_IGNORED_KEYS = new Set([
  'description', 'justification', 'explanation', 'reason', 'timeout', 'timeout_ms',
])

function approvalArgs(exec) {
  const raw = toolArgs(exec)
  const clean = {}
  for (const key of Object.keys(raw).sort()) {
    if (APPROVAL_IGNORED_KEYS.has(key)) continue
    clean[key] = raw[key]
  }
  return clean
}

/** 一次性通行证的匹配键：工具参数（忽略说明类字段）的稳定摘要。 */
export function approvalFingerprint(exec) {
  return createHash('sha1')
    .update(JSON.stringify(approvalArgs(exec)))
    .digest('hex')
    .slice(0, 16)
}

const normalizeCommand = (value) => String(value ?? '').replace(/\s+/g, ' ').trim()

/**
 * 续跑算不算「同一个操作」：DSH 在同意后会重发同一条命令、**在尾部追加探针**
 * （2026-11-01 真机实测 `Remove-Item … -Force; "exit=$LASTEXITCODE"`）。
 * 规则：允许「已批准命令 + 非危险装饰」，反过来不行；追加段里出现任何危险动词
 * 仍然重新审批（`rm -rf A` 批准后 `; rm -rf B` 必须再问）。
 */
export function sameCommandFamily(approved, next) {
  const a = normalizeCommand(approved)
  const b = normalizeCommand(next)
  if (!a || !b) return false
  if (a === b) return true
  if (!b.startsWith(a)) return false
  const tail = b.slice(a.length)
  return !DESTRUCTIVE_CMD.test(tail)
}

/** 这次工具调用要不要先问桌宠。拿不到参数就按危险处理（fail closed）。 */
function needsApproval(exec) {
  const tool = String(exec?.name ?? '')
  const args = toolArgs(exec)
  if (SHELL_TOOLS.has(tool)) {
    const cmd = String(args.command ?? args.cmd ?? '')
    return cmd ? DESTRUCTIVE_CMD.test(cmd) : true
  }
  if (FILE_WRITE_TOOLS.has(tool)) {
    const p = String(args.path ?? args.file_path ?? args.filePath ?? '')
    return !p
  }
  return false
}

// ---------- 事件 → 桌宠帧 ----------
/**
 * sessionQuery 事件 → 桌宠 SSE 帧（纯函数，模块级便于单测）。
 * assistant/message 同时带 text 与 reasoning：DSH 桌面端显示「已思考 N 字」，
 * 桌宠视图要对齐同一条信息，所以思维链跟正文一起推过去。
 */
export function frameOf(ev) {
  const d = ev?.data ?? {}
  switch (ev.type) {
    case 'turn/start': return { kind: 'turn-start', turn: d.turn }
    case 'step/start': return { kind: 'step', turn: d.turn, step: d.step }
    case 'tool/call':
      return { kind: 'tool-call', turn: d.turn, step: d.step, callId: d.callId, tool: d.name, args: clip(d.arguments, 1200) }
    case 'tool/result': {
      const text = textOf(d.message?.content)
      return {
        kind: 'tool-result',
        turn: d.turn,
        step: d.step,
        callId: d.message?.toolCallId ?? d.callId,
        ok: !d.error && !d.message?.isError,
        error: d.error?.reason ?? d.error?.name ?? null,
        text: clip(text, 2000),
      }
    }
    case 'assistant/message': {
      const content = d.message?.content
      return {
        kind: 'assistant',
        turn: d.turn,
        step: d.step,
        text: clip(textOf(content), 8000),
        reasoning: clip(reasoningOf(content), 8000),
        usage: d.usage ?? null,
      }
    }
    case 'turn/end':
      return {
        kind: 'turn-end',
        turn: d.turn,
        reason: d.reason?.kind ?? 'unknown',
        detail: d.reason ? clip(JSON.stringify(d.reason), 800) : null,
      }
    default: return null
  }
}

// ---------- 每 profile 的配置 ----------
/**
 * 插件目录是 `<profile>/node_modules/@dsh-pet/bridge`，所以 profile 目录可以由
 * 自身位置推出（`../../..`）——不需要任何 dsh API，也不用把路径写进 patch（
 * 写死路径就等于所有 profile 共享一份状态）。
 */
function profileDirFromModule() {
  try {
    return resolve(dirname(fileURLToPath(import.meta.url)), '../../..')
  } catch {
    return ''
  }
}

function readJson(file) {
  try {
    const doc = JSON.parse(readFileSync(file, 'utf8'))
    return doc && typeof doc === 'object' && !Array.isArray(doc) ? doc : null
  } catch {
    return null
  }
}

/**
 * 读该 profile 的启用配置。**这是唯一的启用入口**：桌宠侧不写文件，就没有监听。
 * 缺失/不可读/`enabled` 不是严格 true 一律返回 null（不猜、不默认开）。
 */
function loadConfig(dataDir) {
  const raw = readJson(join(dataDir, CONFIG_FILE))
  if (!raw || raw.enabled !== true) return null
  const cfg = { ...DEFAULTS }
  for (const key of Object.keys(DEFAULTS)) {
    if (raw[key] !== undefined) cfg[key] = raw[key]
  }
  cfg.host = String(cfg.host ?? DEFAULTS.host)
  cfg.port = Number(cfg.port)
  cfg.pollMs = Math.max(120, Number(cfg.pollMs) || DEFAULTS.pollMs)
  cfg.maxBodyBytes = Math.max(4096, Number(cfg.maxBodyBytes) || DEFAULTS.maxBodyBytes)
  cfg.grantMinutes = Math.max(1, Number(cfg.grantMinutes) || DEFAULTS.grantMinutes)
  cfg.approvalTimeoutMinutes = Math.max(1, Number(cfg.approvalTimeoutMinutes) || DEFAULTS.approvalTimeoutMinutes)
  cfg.askApproval = cfg.askApproval !== false
  cfg.sandboxMode = String(cfg.sandboxMode ?? '')
  return cfg
}

/** 启动前的硬闸：返回错误码或 null。每一项都是 fail closed。 */
function configProblem(cfg) {
  if (!LOOPBACK_HOSTS.has(cfg.host)) return 'non_loopback_host'
  if (!Number.isInteger(cfg.port) || cfg.port <= 0 || cfg.port > 65535) return 'bad_port'
  if (!ALLOWED_SANDBOX.has(cfg.sandboxMode)) return 'sandbox_override_refused'
  return null
}

function writeJson(file, doc) {
  try {
    mkdirSync(dirname(file), { recursive: true })
    //: 0o600：POSIX 上只有本用户可读；Windows 上 profile 目录本身即在用户
    //: AppData 下（默认不被其他非管理员用户读取），权限位退化为只读标志。
    writeFileSync(file, JSON.stringify(doc, null, 2), { encoding: 'utf8', mode: 0o600 })
    return true
  } catch {
    return false
  }
}

export function applyChannel(ctx, rawConfig = {}) {
  const dataDir = resolve(String(rawConfig?.dataDir || profileDirFromModule() || '.'))
  const live = LIVE_CHANNELS.get(dataDir)
  const cfg = loadConfig(dataDir)

  /** 配置不再允许/不再匹配时，先把在跑的实例收掉（停用要真的停）。 */
  const retire = (why) => {
    if (!live) return
    try { console.error('[pet-channel] retiring live channel:', why) } catch { /* noop */ }
    live.close().catch(() => { /* noop */ })
  }

  if (!cfg) {
    // 没有启用文件 = 没有消费者 = 不监听；已经起来的也要收掉（停用语义）。
    retire('config disabled')
    return null
  }
  const problem = configProblem(cfg)
  if (problem) {
    retire(problem)
    writeJson(join(dataDir, STATUS_FILE), {
      bootId: randomUUID().replace(/-/g, ''),
      listening: false,
      error: problem,
    })
    try { console.error('[pet-channel] refused to start:', problem) } catch { /* noop */ }
    return null
  }
  if (live) {
    //: 同进程重复 apply（cordis HMR/重载）= 幂等：拿回同一个句柄。
    //: 只有**声明端口变了**才重启（端口是契约，换了就必须真换）。
    if (live.port === cfg.port) return live
    live.close().catch(() => { /* noop */ })
  }
  try {
    return start(ctx, cfg, dataDir)
  } catch (err) {
    try { console.error('[pet-channel] start failed', err) } catch { /* noop */ }
    return null
  }
}

function start(ctx, cfg, dataDir) {
  const infoFile = join(dataDir, INFO_FILE)
  const stateFile = join(dataDir, STATE_FILE)
  const statusFile = join(dataDir, STATUS_FILE)

  //: 每次加载（= 每次 DSH 启动）换一把短时 token；只活在内存与 info 文件里。
  const token = randomBytes(24).toString('hex')
  const bootId = randomUUID().replace(/-/g, '')

  const log = (...a) => {
    try {
      if (ctx?.logger?.info) ctx.logger.info('[pet-channel]', ...a)
      else console.log('[pet-channel]', ...a)
    } catch { /* noop */ }
  }

  let state = { sessions: {}, archived: [], approved: 0, rejected: 0 }
  const loaded = readJson(stateFile)
  if (loaded) state = { ...state, ...loaded }
  delete state.token   // 旧版把 token 持久化在 state 里：读进来立刻丢弃

  const saveState = () => {
    const doc = { ...state }
    delete doc.token
    writeJson(stateFile, doc)
  }
  saveState()

  /** key -> { sessionId, agent, watermark, poller, chain } */
  const lanes = new Map()
  /** SSE 客户端 */
  const clients = new Set()
  /** 等桌宠点头的审批：id -> { sessionId, tool, args, at } */
  const pending = new Map()
  /** 一次性通行证：sessionId -> { tool, until } */
  const grants = new Map()
  /** 已经处理过的审批 id（重复 answer 幂等返回 200） */
  const resolvedApprovals = new Set()
  /** 已经挂过闸的会话 */
  const gated = new Set()
  let closed = false

  // ---------- 推送 ----------
  //: 传输层 seq（用于 SSE Last-Event-ID / since 重放）；DSH 自己的事件 seq 放 eventSeq。
  const frameRing = []
  let frameSeq = 0
  function broadcast(frame) {
    const payload = `id: ${frame.seq}\ndata: ${JSON.stringify(frame)}\n\n`
    for (const res of clients) {
      try { res.write(payload) } catch { clients.delete(res) }
    }
  }
  const push = (kind, data = {}) => {
    const frame = { kind, time: Date.now(), ...data }
    if (typeof frame.seq === 'number') frame.eventSeq = frame.seq
    frame.seq = ++frameSeq
    frameRing.push(frame)
    if (frameRing.length > 512) frameRing.shift()
    broadcast(frame)
    return frame
  }

  // ---------- 读事件 ----------
  async function readEvents(sessionId) {
    const q = ctx?.get?.('sessionQuery')
    if (typeof q?.observeSession !== 'function') return []
    let obs
    try { obs = await q.observeSession(sessionId, { projectionMode: 'none' }) } catch { return [] }
    try { return Array.isArray(obs?.events) ? obs.events : [] } finally {
      try { obs?.[Symbol.dispose]?.() } catch { /* noop */ }
    }
  }

  // ---------- 审批闸 ----------
  function clearPending() {
    let cleared = 0
    for (const [id, item] of pending) {
      pending.delete(id)
      clearTimeout(item.timer)
      push('approval-resolved', { id, allow: false, cancelled: true, tool: item.tool })
      cleared += 1
    }
    return cleared
  }

  function gate(exec, next, sessionId) {
    if (!cfg.askApproval) return next()
    if (!needsApproval(exec)) return next()

    const tool = String(exec?.name ?? '')
    const args = clip(JSON.stringify(toolArgs(exec)), 1200)
    const argsHash = approvalFingerprint(exec)
    const command = String(toolArgs(exec).command ?? toolArgs(exec).cmd ?? '')
    const grant = grants.get(sessionId)
    if (grant && grant.until > Date.now() && grant.tool === tool) {
      if (grant.argsHash === argsHash) {
        log('grant consumed', tool)
        return next()
      }
      if (sameCommandFamily(grant.command, command)) {
        // 同一条命令的续跑（DSH 会追加 exit-code 探针）：放行且**保留** grant。
        log('grant continued', tool)
        return next()
      }
    }

    // 同一会话只留一个待审批：旧卡还没点就来了新审批时，取消旧卡再挂新卡。
    for (const [oldId, old] of pending) {
      if (old.sessionId !== sessionId) continue
      pending.delete(oldId)
      clearTimeout(old.timer)
      push('approval-resolved', { id: oldId, allow: false, cancelled: true, tool: old.tool })
    }

    const id = randomUUID()
    const timeoutMs = cfg.approvalTimeoutMinutes * 60_000
    const timer = setTimeout(() => {
      const item = pending.get(id)
      if (!item) return
      pending.delete(id)
      push('approval-resolved', { id, allow: false, cancelled: true, tool: item.tool })
      log('approval timed out', item.tool, id)
      submit('（审批等待超时，这次操作先不做了。如果还需要做，请主人重新发起。）', {
        internal: true,
      }).catch(() => { /* 超时后的收尾失败不致命 */ })
    }, timeoutMs)
    timer.unref?.()
    const expiresAt = Date.now() + timeoutMs
    pending.set(id, {
      sessionId, tool, args, argsHash, command, at: Date.now(), expiresAt, timer,
    })
    push('approval-request', {
      id,
      sessionId,
      tool,
      args,
      argsHash,
      expiresAt,
      grantMinutes: cfg.grantMinutes,
      timeoutMinutes: cfg.approvalTimeoutMinutes,
      title: `要跑一下 ${tool}`,
    })
    log('gated', tool, id)
    return {
      reason: `「${tool}」这类操作我拦下来了，已经推到桌宠上等点同意。`
        + '主人点同意后我会接着做，你不用再问一遍。',
    }
  }

  function attachGate(agent, sessionId) {
    if (!cfg.askApproval || gated.has(sessionId)) return
    const on = agent?.ctx?.on
    if (typeof on !== 'function') return
    try {
      on.call(agent.ctx, 'tools/pre-execute', (exec, next) => gate(exec, next, sessionId))
      gated.add(sessionId)
      log('gate attached', sessionId)
    } catch (e) { log('attach gate failed', String(e?.message ?? e)) }
  }

  function answer(id, allow) {
    const key = String(id ?? '')
    if (resolvedApprovals.has(key)) return 'ok'
    const p = pending.get(key)
    if (!p) return 'expired'
    pending.delete(key)
    resolvedApprovals.add(key)
    if (resolvedApprovals.size > 200) {
      const first = resolvedApprovals.values().next().value
      resolvedApprovals.delete(first)
    }
    clearTimeout(p.timer)
    if (allow) {
      grants.set(p.sessionId, {
        tool: p.tool,
        argsHash: p.argsHash,
        //: 续跑比对用：同一条命令尾部被追加探针时仍算同一个操作。
        command: p.command ?? '',
        until: Date.now() + cfg.grantMinutes * 60_000,
      })
      state.approved = (state.approved ?? 0) + 1
      saveState()
      push('approval-resolved', { id, allow: true, tool: p.tool })
      // 拒绝是「工具被挡下、模型收到 reason」；同意要再推一轮让它接着做
      submit(
        `（主人在桌宠上点了同意，「${p.tool}」已经放行，继续刚才被拦下的那个操作，不用再问一遍。）`,
        { internal: true },
      ).catch((e) => log('resume after approval failed', String(e?.message ?? e)))
    } else {
      state.rejected = (state.rejected ?? 0) + 1
      saveState()
      push('approval-resolved', { id, allow: false, tool: p.tool })
      submit('（主人在桌宠上拒绝了这次操作，别绕开它，说一句你打算怎么换个做法。）', { internal: true })
        .catch(() => { /* 拒绝后的收尾失败不致命 */ })
    }
    return 'ok'
  }

  // ---------- 会话车道 ----------
  async function resolveCwd() {
    if (cfg.cwd) return cfg.cwd
    try {
      const fs = ctx?.get?.('fs')
      if (fs && typeof fs.resolve === 'function') {
        const p = await fs.resolve('.')
        if (typeof fs.processPath === 'function') return fs.processPath(p)
        if (typeof p === 'string') return p
      }
    } catch { /* 落到 process.cwd() */ }
    return process.cwd()
  }

  /**
   * 建会话走 sessionController（GUI 自己的入口）而不是 agents.create：
   * 会话头里带 agentPreset，工具和提示词才按预设装配出来。
   */
  async function createSession(sc) {
    const cwd = await resolveCwd()
    const request = { cwd }
    if (cfg.agentPreset) request.agentPreset = cfg.agentPreset
    try {
      const out = await sc.create(request)
      return out?.sessionId
    } catch (e) {
      // 别人机器上可能没有这个预设：退回 profile 的默认预设。
      if (!request.agentPreset) throw e
      log('agentPreset 不可用，改用 profile 默认：', String(e?.message ?? e))
      const out = await sc.create({ cwd })
      return out?.sessionId
    }
  }

  /**
   * 把车道的权限档位切到 cfg.sandboxMode 对应的那一档。
   *
   * **只在显式配置了安全集合内的档位时才动**（默认空 = 保持 profile 默认）。
   * 作者版默认 `danger-full-access`（因为 workspace-write 下 prepare-workspace
   * 脚本在 Restricted 执行策略的机器上会被拒、shell 起不来），我们不随包下发：
   * 那是 dsh 自己的权限设置，通道不该替用户放宽。写在这里是为了让显式配置
   * （例如用户自己选 workspace-write）能被如实施加。
   */
  let catalogLogged = false

  async function setSandbox(agent) {
    if (!cfg.sandboxMode) return
    const session = agent?.session
    if (!session) return
    const pp = ctx?.get?.('permissionPresets')
    try {
      if (pp && typeof pp.set === 'function' && typeof pp.catalog === 'function') {
        if (!catalogLogged) {
          catalogLogged = true
          try {
            const cat = pp.catalog()
            log('preset catalog', JSON.stringify((cat?.options ?? []).map(o => o.value)), 'default=', cat?.defaultPreset)
          } catch (e) { log('catalog failed', String(e?.message ?? e)) }
        }
        const want = pickPresetFor(pp, cfg.sandboxMode)
        if (want) {
          pp.set(session, want)
          log('permission preset ->', want, 'for', session.id)
          return
        }
        log('permission preset: no match for', cfg.sandboxMode)
      }
    } catch (e) { log('permissionPresets failed', String(e?.message ?? e)) }
    try {
      const mod = await import('@deepseek-ai/dsh-sandbox-policy')
      if (typeof mod.setSandboxMode === 'function') mod.setSandboxMode(session, cfg.sandboxMode)
    } catch { /* 两条路都拿不到就用 profile 默认 */ }
  }

  function pickPresetFor(pp, sandboxMode) {
    try {
      const cat = pp.catalog()
      for (const opt of cat?.options ?? []) {
        try {
          const spec = pp.resolve(opt.value)
          if (spec?.sandbox === sandboxMode) return opt.value
        } catch { /* 这一档解析不了就跳过 */ }
      }
    } catch { /* catalog 不可用 */ }
    return null
  }

  async function createAgentViaAgents(sessionId) {
    const agents = ctx?.get?.('agents')
    if (!agents) throw new ServicesUnavailable('agents 服务不可用')
    const agentOptions = {}
    if (cfg.provider) agentOptions.provider = cfg.provider
    if (cfg.model) agentOptions.model = cfg.model
    if (cfg.reasoningEffort) agentOptions.reasoningEffort = cfg.reasoningEffort
    if (cfg.maxTokens) agentOptions.maxTokens = cfg.maxTokens
    const cwd = await resolveCwd()
    const handle = await agents.create({ sessionId, agentOptions, meta: { cwd } })
    const agent = handle?.agent ?? handle
    await setSandbox(agent)
    return agent
  }

  async function ensureLane(forceNew = false) {
    if (forceNew) {
      const old = lanes.get('pet')
      if (old?.poller) clearInterval(old.poller)
      try { await old?.agent?.cancel?.(new Error('pet-channel: new session')) } catch { /* noop */ }
      // 换会话时旧会话的待审批必须收掉：车道已经走了，再点同意也没有重试。
      clearPending()
      const oldId = old?.sessionId || state.sessions.pet?.id
      if (oldId) {
        state.archived = [
          { id: oldId, title: `DSH ${new Date().toLocaleString()}`, archivedAt: Date.now() },
          ...(Array.isArray(state.archived) ? state.archived : []),
        ].slice(0, 50)
      }
      lanes.delete('pet')
      delete state.sessions.pet
      saveState()
    }
    const live = lanes.get('pet')
    if (live?.agent) return live

    const sc = ctx?.get?.('sessionController')
    const agents = ctx?.get?.('agents')
    let sessionId = state.sessions.pet?.id
    let agent = sessionId ? agents?.get?.(sessionId) : undefined
    agent = agent?.agent ?? agent

    if (!agent && sc && typeof sc.create === 'function') {
      sessionId = await createSession(sc)
      state.sessions.pet = { id: sessionId, createdAt: Date.now(), turns: 0 }
      saveState()
      try {
        const got = await sc.resolveAgent?.(sessionId)
        agent = got?.agent ?? null
      } catch (e) { log('resolveAgent failed', String(e?.message ?? e)) }
      if (agent) await setSandbox(agent)
    }

    if (!agent) {
      if (!agents) throw new ServicesUnavailable('agents 服务不可用')
      sessionId = sessionId || `pet-${Date.now().toString(36)}`
      agent = await createAgentViaAgents(sessionId)
      state.sessions.pet = { id: sessionId, createdAt: Date.now(), turns: 0 }
      saveState()
    }

    // 复用已有 agent 时也要重新钉一次权限档位（显式配置时才有意义）。
    if (agent) await setSandbox(agent)

    const lane = { sessionId, agent, watermark: -1, poller: null, chain: Promise.resolve() }
    lanes.set('pet', lane)
    // 先对齐水位，别把历史整段重放给桌宠
    const events = await readEvents(sessionId)
    lane.watermark = events.reduce((m, ev) => (typeof ev?.seq === 'number' && ev.seq > m ? ev.seq : m), -1)
    attachGate(agent, sessionId)
    log('lane ready', sessionId, 'watermark', lane.watermark)
    push('lane', { sessionId })
    return lane
  }

  async function makeUserMessage(text, opts = {}) {
    const content = [{ type: 'text', text }]
    const source = { kind: opts.internal ? 'plugin' : 'user' }
    try {
      const mod = await import('@deepseek-ai/dsh-llm')
      if (typeof mod.createUserMessage === 'function') {
        return mod.createUserMessage({ content, source })
      }
    } catch { /* 退化成裸对象，DSH 认这个形状 */ }
    return { id: randomUUID(), role: 'user', content, source }
  }

  // ---------- 事件 → 桌宠帧 ----------
  function startPoller(lane) {
    if (lane.poller) return
    lane.polling = true
    lane.poller = setInterval(async () => {
      if (lane.pollingBusy) return
      lane.pollingBusy = true
      try {
        const events = await readEvents(lane.sessionId)
        for (const ev of events) {
          if (typeof ev?.seq !== 'number' || ev.seq <= lane.watermark) continue
          lane.watermark = ev.seq
          const frame = frameOf(ev)
          if (frame) push(frame.kind, { ...frame, sessionId: lane.sessionId, seq: ev.seq })
        }
      } finally {
        lane.pollingBusy = false
      }
    }, cfg.pollMs)
    lane.poller.unref?.()
  }

  async function stopPoller(lane) {
    if (!lane.poller) return
    clearInterval(lane.poller)
    lane.poller = null
    // 最后再补一次，别丢收尾的那条
    const events = await readEvents(lane.sessionId)
    for (const ev of events) {
      if (typeof ev?.seq !== 'number' || ev.seq <= lane.watermark) continue
      lane.watermark = ev.seq
      const frame = frameOf(ev)
      if (frame) push(frame.kind, { ...frame, sessionId: lane.sessionId, seq: ev.seq })
    }
    push('idle', { sessionId: lane.sessionId })
  }

  // ---------- 跑一轮 ----------
  function submit(text, opts = {}) {
    const key = 'pet'
    const existing = lanes.get(key)
    if (existing) return enqueue(existing, text, opts)
    return ensureLane().then((lane) => enqueue(lane, text, opts))
  }

  function enqueue(lane, text, opts) {
    lane.chain = lane.chain.then(async () => {
      const composed = opts.context
        ? `${PET_CONTEXT_MARK}\n${opts.context}\n${USER_TEXT_MARK}\n${text}`
        : text
      const message = await makeUserMessage(composed)
      if (!opts.internal) push('user', { sessionId: lane.sessionId, text: clip(text, 2000) })
      startPoller(lane)
      const t0 = Date.now()
      try {
        await lane.agent.followup(message)
      } catch (e) {
        push('error', { sessionId: lane.sessionId, message: clip(e?.message ?? e, 600) })
        await stopPoller(lane)
        return
      }
      // followup 只代表「收下了」；等它真跑完
      const hb = setInterval(() => {
        push('busy', { sessionId: lane.sessionId, ms: Date.now() - t0 })
      }, 30_000)
      hb.unref?.()
      try {
        await lane.agent.whenIdle?.()
      } catch (e) {
        push('error', { sessionId: lane.sessionId, message: clip(e?.message ?? e, 600) })
      } finally {
        clearInterval(hb)
        await stopPoller(lane)
      }
      const row = state.sessions.pet ?? { id: lane.sessionId, turns: 0 }
      row.turns = (row.turns ?? 0) + 1
      state.sessions.pet = row
      saveState()
      if (cfg.maxTurns > 0 && row.turns >= cfg.maxTurns) {
        log('session hit maxTurns, rolling next turn')
        lanes.delete('pet')
        state.sessions.pet = { id: '', turns: 0 }
        saveState()
      }
    }).catch((e) => log('turn failed', String(e?.message ?? e)))
    return Promise.resolve({ accepted: true, sessionId: lane.sessionId })
  }

  // ---------- HTTP ----------
  //: 只剩请求头一种凭据。作者版还接受 `?token=`（给 EventSource 用），我们的
  //: 客户端能设头，所以整条 query 通道直接不存在——URL 进不了日志/异常/历史。
  const authorized = (req) => {
    const h = req.headers['x-pet-token']
    return typeof h === 'string' && h.length === token.length && h === token
  }

  const json = (res, code, body) => {
    const s = JSON.stringify(body)
    try {
      res.writeHead(code, { 'content-type': 'application/json; charset=utf-8', 'content-length': Buffer.byteLength(s) })
      res.end(s)
    } catch { /* 客户端已断 */ }
  }

  const readBody = (req) => new Promise((resolveBody) => {
    let buf = ''
    req.setEncoding('utf8')
    req.on('data', (c) => {
      buf += c
      if (buf.length > cfg.maxBodyBytes) req.destroy()
    })
    req.on('end', () => {
      try { resolveBody(buf ? JSON.parse(buf) : {}) } catch { resolveBody({}) }
    })
    req.on('error', () => resolveBody({}))
  })

  const server = createServer(async (req, res) => {
    let url
    try { url = new URL(req.url ?? '/', `http://${cfg.host}:${cfg.port}`) } catch { return json(res, 400, { ok: false }) }
    const path = url.pathname
    const lane = lanes.get('pet')

    //: 未鉴权的探活只回「我是谁」，不回任何会话/审批/计数事实（作者版把
    //: sessionId、pending、approved 都给了任何本机进程）。
    if (path === '/' || path === '/pet/ping') {
      const anon = { ok: true, plugin: 'dsh-pet-bridge', version: VERSION, bootId }
      if (!authorized(req)) return json(res, 200, anon)
      return json(res, 200, {
        ...anon,
        ready: Boolean(ctx?.get?.('agents')),
        sessionId: lane?.sessionId ?? null,
        clients: clients.size,
        pending: pending.size,
        approved: state.approved ?? 0,
        rejected: state.rejected ?? 0,
        askApproval: Boolean(cfg.askApproval),
        approvalTimeoutMinutes: cfg.approvalTimeoutMinutes,
        sandboxMode: cfg.sandboxMode,
        sessions: 1 + (Array.isArray(state.archived) ? state.archived.length : 0),
      })
    }

    if (!authorized(req)) return json(res, 401, { ok: false, error: 'bad token' })

    if (path === '/pet/events') {
      if (req.method !== 'GET') return json(res, 405, { ok: false })
      res.writeHead(200, {
        'content-type': 'text/event-stream; charset=utf-8',
        'cache-control': 'no-cache',
        connection: 'keep-alive',
      })
      res.write(': pet-channel\n\n')
      const sinceRaw = url.searchParams.get('since') ?? req.headers['last-event-id']
      const since = Number(sinceRaw)
      const oldest = frameRing.length ? frameRing[0].seq : frameSeq + 1
      //: 两种「对不上」都 reset：游标掉出帧环（`since + 1 < oldest`），以及游标
      //: 超过本代次已发到的 seq（未来游标 = 服务重启/换 boot，帧序号已经从头来）。
      const reset = Number.isFinite(since) && since > 0
        && (since + 1 < oldest || since > frameSeq)
      res.write(`data: ${JSON.stringify({
        kind: 'hello',
        sessionId: lane?.sessionId ?? null,
        version: VERSION,
        bootId,
        reset,
      })}\n\n`)
      if (Number.isFinite(since) && since > 0) {
        for (const frame of frameRing) {
          if (frame.seq <= since) continue
          try { res.write(`id: ${frame.seq}\ndata: ${JSON.stringify(frame)}\n\n`) } catch { break }
        }
      }
      clients.add(res)
      const ka = setInterval(() => { try { res.write(': ka\n\n') } catch { /* noop */ } }, 15_000)
      ka.unref?.()
      req.on('close', () => {
        clearInterval(ka)
        clients.delete(res)
      })
      return
    }

    if (path === '/pet/prompt' && req.method === 'POST') {
      const body = await readBody(req)
      const text = String(body.text ?? '').trim()
      if (!text) return json(res, 400, { ok: false, error: 'empty text' })
      const context = body.context && typeof body.context === 'object'
        ? [body.context.persona, body.context.memory].filter(Boolean).join('\n\n')
        : ''
      try {
        const out = await submit(text, { context })
        return json(res, 200, { ok: true, ...out })
      } catch (e) {
        if (e instanceof ServicesUnavailable) {
          return json(res, 503, { ok: false, error: 'services_unavailable', detail: e.message })
        }
        log('prompt failed', String(e?.message ?? e))
        return json(res, 500, { ok: false, error: String(e?.message ?? e) })
      }
    }

    if (path === '/pet/answer' && req.method === 'POST') {
      const body = await readBody(req)
      const status = answer(String(body.id ?? ''), Boolean(body.allow))
      if (status === 'expired') {
        return json(res, 410, { ok: false, error: 'expired', reason: 'expired' })
      }
      return json(res, 200, { ok: true })
    }

    if (path === '/pet/cancel' && req.method === 'POST') {
      if (!lane) return json(res, 404, { ok: false, error: 'no lane' })
      try {
        lane.agent.cancel?.(new Error('pet-channel: user cancel'))
      } catch (e) { log('cancel failed', String(e?.message ?? e)) }
      const cleared = clearPending()
      // 丢掉已排队的 prompt：DSH 的 agent.cancel 只掐当前轮，chain 里的还会继续跑。
      lane.chain = Promise.resolve()
      return json(res, 200, { ok: true, cleared })
    }

    if (path === '/pet/history' && req.method === 'GET') {
      if (!lane) return json(res, 200, { ok: true, items: [] })
      const requested = String(url.searchParams.get('sessionId') || '')
      if (requested && requested !== lane.sessionId) {
        return json(res, 200, { ok: true, items: [], archived: true })
      }
      const rawLimit = Number(url.searchParams.get('limit') ?? 200)
      const limit = Number.isFinite(rawLimit) ? Math.max(1, Math.min(200, rawLimit)) : 200
      const sinceRaw = Number(url.searchParams.get('sinceSeq') ?? 0)
      const sinceSeq = Number.isFinite(sinceRaw) ? sinceRaw : 0
      const includeInternal = url.searchParams.get('includeInternal') === '1'
      const events = await readEvents(lane.sessionId)
      const items = []
      for (const ev of events) {
        if (Number.isFinite(sinceSeq) && sinceSeq > 0 && Number(ev?.seq ?? 0) <= sinceSeq) continue
        if (ev?.type === 'user/message') {
          if (!includeInternal && isInternalUser(ev)) continue
          const rawText = textOf(ev.data?.content ?? ev.data?.message?.content)
          const t = stripPetContext(rawText)
          if (t) items.push({ role: 'user', text: clip(t, 2000), seq: ev.seq, ts: ev.time ?? 0 })
        } else if (ev?.type === 'assistant/message') {
          const content = ev.data?.message?.content
          const t = textOf(content)
          const reasoning = reasoningOf(content)
          if (t || reasoning) {
            items.push({
              role: 'assistant',
              text: clip(t, 8000),
              reasoning: clip(reasoning, 8000),
              seq: ev.seq,
              ts: ev.time ?? 0,
            })
          }
        } else if (ev?.type === 'tool/call') {
          items.push({
            role: 'tool',
            kind: 'call',
            tool: String(ev.data?.name ?? ''),
            callId: ev.data?.callId ?? null,
            text: clip(ev.data?.arguments, 1200),
            seq: ev.seq,
            ts: ev.time ?? 0,
          })
        } else if (ev?.type === 'tool/result') {
          items.push({
            role: 'tool',
            kind: 'result',
            callId: ev.data?.message?.toolCallId ?? ev.data?.callId ?? null,
            ok: !ev.data?.error && !ev.data?.message?.isError,
            text: clip(textOf(ev.data?.message?.content), 2000),
            seq: ev.seq,
            ts: ev.time ?? 0,
          })
        }
      }
      return json(res, 200, { ok: true, items: items.slice(-limit) })
    }

    if (path === '/pet/approvals' && req.method === 'GET') {
      const items = []
      for (const [id, p] of pending) {
        items.push({
          id,
          sessionId: p.sessionId,
          tool: p.tool,
          args: p.args,
          argsHash: p.argsHash,
          createdAt: p.at,
          expiresAt: p.expiresAt,
          title: `要跑一下 ${p.tool}`,
        })
      }
      return json(res, 200, { ok: true, items })
    }

    if (path === '/pet/sessions' && req.method === 'GET') {
      const items = []
      if (lane) items.push({ id: lane.sessionId, title: 'DSH 当前会话', current: true })
      for (const item of state.archived ?? []) items.push({ ...item, current: false })
      return json(res, 200, { ok: true, items })
    }

    if (path === '/pet/new' && req.method === 'POST') {
      try {
        const created = await ensureLane(true)
        return json(res, 200, { ok: true, sessionId: created.sessionId })
      } catch (e) {
        if (e instanceof ServicesUnavailable) {
          return json(res, 503, { ok: false, error: 'services_unavailable', detail: e.message })
        }
        return json(res, 500, { ok: false, error: String(e?.message ?? e) })
      }
    }

    return json(res, 404, { ok: false, error: 'not found' })
  })

  // ---------- info 文件（token 的唯一落点） ----------
  function writeInfo() {
    writeJson(infoFile, {
      version: VERSION,
      bootId,
      host: cfg.host,
      port: cfg.port,
      origin: `http://${cfg.host}:${cfg.port}`,
      token,
      pid: process.pid,
      startedAt: Date.now(),
      askApproval: Boolean(cfg.askApproval),
    })
  }

  function eraseInfo() {
    try { rmSync(infoFile, { force: true }) } catch { /* noop */ }
  }

  //: 进程退出时把 token 文件擦掉（短时凭据不留在盘上）。钩子由模块级
  //: `installExitHook()` 只装一次，这里只登记本实例的 info 路径。
  installExitHook()

  const ready = new Promise((resolveReady) => {
    let settled = false
    const done = (ok, error) => {
      if (settled) return
      settled = true
      if (ok) {
        writeInfo()
        writeJson(statusFile, { bootId, listening: true, port: cfg.port, error: null })
        log('listening', `http://${cfg.host}:${cfg.port}`, 'askApproval=', cfg.askApproval)
        resolveReady(true)
      } else {
        writeJson(statusFile, { bootId, listening: false, port: cfg.port, error })
        log(`channel refused: ${error} (port ${cfg.port})`)
        //: 起不来的实例不留在登记表里：下一次 apply 必须能重新尝试（端口腾出来
        //: 之后要能起来），而不是永远拿回一个 `ready === false` 的死句柄。
        if (LIVE_CHANNELS.get(dataDir) === handle) LIVE_CHANNELS.delete(dataDir)
        resolveReady(false)
      }
    }
    server.on('error', (e) => {
      //: 端口被占**不许**换端口重试：声明的端口就是契约，抢不到只能失败并如实
      //: 报告（否则两个 profile 会静默地互相顶掉）。
      if (e?.code === 'EADDRINUSE') return done(false, 'port_in_use')
      if (e?.code === 'EACCES') return done(false, 'port_forbidden')
      return done(false, 'listen_failed')
    })
    server.listen(cfg.port, cfg.host, () => done(true, null))
  })

  const handle = {
    version: VERSION,
    bootId,
    host: cfg.host,
    port: cfg.port,
    origin: `http://${cfg.host}:${cfg.port}`,
    //: info 文件路径（exit 钩子按它擦 token）。**不是** token 本身。
    infoPath: infoFile,
    token,
    askApproval: Boolean(cfg.askApproval),
    ready,
    attachGate,
    async close() {
      if (closed) return
      closed = true
      //: 先注销再收：注销后同一个 dataDir 才允许重新启用。
      if (LIVE_CHANNELS.get(dataDir) === handle) LIVE_CHANNELS.delete(dataDir)
      eraseInfo()
      for (const res of clients) { try { res.end() } catch { /* noop */ } }
      clients.clear()
      for (const lane of lanes.values()) {
        if (lane.poller) clearInterval(lane.poller)
        lane.poller = null
      }
      clearPending()
      //: 必须连**在飞的连接**一起收：SSE 客户端被判停后 socket 仍在池里时，
      //: 只调 close() 会一直等它自然断（实测被 abort 的流能挂住整个 close）。
      await new Promise((r) => {
        server.close(() => r())
        server.closeIdleConnections?.()
        server.closeAllConnections?.()
      })
    },
  }

  //: 登记为"这个 profile 的活实例"：同一进程里重复 apply（cordis HMR/重载）
  //: 必须拿回同一个句柄，不能起第二个 server、也不能再加 exit 监听。
  LIVE_CHANNELS.set(dataDir, handle)

  //: cordis 卸载（插件重载/DSH 退出）时同样收手。effect 里只注册清理。
  if (typeof ctx?.effect === 'function') {
    try {
      ctx.effect(() => () => { handle.close().catch(() => {}) })
    } catch { /* noop */ }
  }

  return handle
}

class ServicesUnavailable extends Error {}
