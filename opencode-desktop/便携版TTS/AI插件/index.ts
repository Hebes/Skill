import { spawn } from "node:child_process"
import {
  appendFileSync,
  existsSync,
  mkdirSync,
  readFileSync,
  readdirSync,
  statSync,
  unlinkSync,
  writeFileSync,
} from "node:fs"
import { tmpdir } from "node:os"
import { join } from "node:path"
import { Plugin } from "@opencode/plugin"

/**
 * reply-tts：监听 assistant 回复结束（session.execution.succeeded），
 * 把回复里 「…」 中的台词投递给本地便携版 TTS 服务（POST /v1/say），
 * 由已打开的朗读网页合成并播放。插件不接触音频，不写任何 mp3 文件。
 */

const DEFAULTS = {
  endpoint: "http://127.0.0.1:8765/v1/say",
  launcher: "C:/Users/16073/Desktop/AI技能/Skill/opencode-desktop/便携版TTS/启动.bat",
  voice: "zh-CN-XiaoyiNeural",
  speed: 1.0,
  timeoutMs: 30000,
  debugLog: "",
  portFile: "C:/Users/16073/Desktop/AI技能/Skill/opencode-desktop/便携版TTS/port.txt",
}

const QUOTE_RE = /「([^「」\n]+)」/g
const CLAIM_DIR = join(tmpdir(), "reply-tts-claims")
const CLAIM_TTL_MS = 72 * 60 * 60 * 1000
const MAX_PART_CHARS = 2400

// 把任意字符串转成安全的文件名片段
function safeName(key: string): string {
  return key.replace(/[^a-zA-Z0-9_.-]/g, "_")
}

// 多个位置（location）各加载一份插件时，用原子占位文件保证同一事件/消息只处理一次
function claimOnce(key: string): boolean {
  try {
    mkdirSync(CLAIM_DIR, { recursive: true })
    writeFileSync(join(CLAIM_DIR, `${safeName(key)}.lock`), String(process.pid), { flag: "wx" })
    return true
  } catch {
    return false
  }
}

// 每条 assistant 消息已即时朗读过的台词记录，结尾补发时用来去重
function speechStateFile(sessionID: string, messageID: string): string {
  return join(CLAIM_DIR, `${safeName(`${sessionID}_${messageID}`)}.speech.jsonl`)
}

// 读取某条消息已经朗读过的台词列表
function readSpokenPieces(sessionID: string, messageID: string): string[] {
  if (!messageID) return []
  try {
    const file = speechStateFile(sessionID, messageID)
    if (!existsSync(file)) return []
    const pieces: string[] = []
    for (const line of readFileSync(file, "utf8").split("\n")) {
      if (!line.trim()) continue
      try {
        const piece = (JSON.parse(line) as { piece?: unknown }).piece
        if (typeof piece === "string" && piece) pieces.push(piece)
      } catch {
        // 忽略损坏的行
      }
    }
    return pieces
  } catch {
    return []
  }
}

// 追加记录一条已朗读的台词，用于结尾补发时去重
function appendSpokenPiece(sessionID: string, messageID: string, piece: string): void {
  if (!messageID) return
  try {
    mkdirSync(CLAIM_DIR, { recursive: true })
    appendFileSync(speechStateFile(sessionID, messageID), `${JSON.stringify({ piece })}\n`)
  } catch {
    // 记录失败不影响朗读
  }
}

// 清理过期占位文件，避免无限堆积
function pruneClaims(): void {
  try {
    const now = Date.now()
    for (const name of readdirSync(CLAIM_DIR)) {
      if (!name.endsWith(".lock") && !name.endsWith(".speech.jsonl")) continue
      const file = join(CLAIM_DIR, name)
      try {
        if (now - statSync(file).mtimeMs > CLAIM_TTL_MS) unlinkSync(file)
      } catch {
        // 单个文件清理失败不影响朗读
      }
    }
  } catch {
    // 目录不存在等
  }
}

// 台词过长时按换行/标点切成服务端可接受的段
function splitSpeech(text: string, max: number): string[] {
  if (text.length <= max) return [text]
  const parts: string[] = []
  let rest = text
  while (rest.length > max) {
    let cut = -1
    for (const sep of ["\n", "。", "！", "？", "!", "?", "；", ";", "，", ",", " "]) {
      const at = rest.lastIndexOf(sep, max - 1)
      if (at >= 0 && at + sep.length > cut) cut = at + sep.length
    }
    if (cut <= 0) cut = max
    parts.push(rest.slice(0, cut).trim())
    rest = rest.slice(cut).trim()
  }
  if (rest) parts.push(rest)
  return parts.filter(Boolean)
}

// 从文本中提取所有「…」内的台词（空白折叠、去空）
function extractPieces(text: string): string[] {
  const pieces: string[] = []
  const re = new RegExp(QUOTE_RE.source, "g")
  let match: RegExpExecArray | null
  while ((match = re.exec(text)) !== null) {
    const piece = match[1].replace(/\s+/g, " ").trim()
    if (piece) pieces.push(piece)
  }
  return pieces
}

// 统一目录路径格式，便于比较事件位置和插件位置
function normalizeDir(dir: unknown): string {
  return typeof dir === "string" ? dir.replace(/\\/g, "/").replace(/\/+$/, "").toLowerCase() : ""
}

// 合并默认值和插件配置，并校验各字段取值范围
function readOptions(raw: Record<string, unknown>) {
  const endpoint =
    typeof raw.endpoint === "string" && raw.endpoint.trim()
      ? raw.endpoint.trim()
      : DEFAULTS.endpoint
  const launcher =
    typeof raw.launcher === "string" && raw.launcher.trim() ? raw.launcher.trim() : DEFAULTS.launcher
  const voice =
    typeof raw.voice === "string" && raw.voice.trim() ? raw.voice.trim() : DEFAULTS.voice
  const speedNum = Number(raw.speed)
  const speed = Number.isFinite(speedNum) && speedNum > 0 ? Math.min(2, Math.max(0.5, speedNum)) : DEFAULTS.speed
  const timeoutNum = Number(raw.timeoutMs)
  const timeoutMs = Number.isFinite(timeoutNum) && timeoutNum >= 500 ? timeoutNum : DEFAULTS.timeoutMs
  const debugLog = typeof raw.debugLog === "string" ? raw.debugLog.trim() : DEFAULTS.debugLog
  const portFile =
    typeof raw.portFile === "string" && raw.portFile.trim() ? raw.portFile.trim() : DEFAULTS.portFile
  return { endpoint, launcher, voice, speed, timeoutMs, debugLog, portFile }
}

export default Plugin.define({
  id: "reply-tts",
  // 插件入口：初始化配置、状态和事件订阅循环
  async setup(ctx) {
    // 读取配置并初始化闭包内的运行状态
    const opts = readOptions((ctx.options ?? {}) as Record<string, unknown>)
    const controller = new AbortController()
    const lastPlayed = new Map<string, string>()
    const sayUrl = new URL(opts.endpoint)
    let origin = sayUrl.origin // 实际服务地址；端口被占用时通过 port.txt 自动切换
    const sayPath = sayUrl.pathname
    const port = sayUrl.port || (sayUrl.protocol === "https:" ? "443" : "80")
    let maxPartChars = MAX_PART_CHARS // 从 /health 读取服务端字数上限后再更新
    const sleep = (ms: number) => new Promise((resolve) => setTimeout(resolve, ms))

    // 同时输出到控制台和可选的调试日志文件
    function log(line: string) {
      if (opts.debugLog) {
        try {
          appendFileSync(opts.debugLog, `${new Date().toISOString()} ${line}\n`)
        } catch {
          // 日志失败不影响朗读
        }
      }
      console.log(`[reply-tts] ${line}`)
    }

    // 请求指定地址的 /health，失败返回 null
    async function fetchHealthAt(base: string): Promise<{ subscribers: number; maxTextLength: number } | null> {
      try {
        const res = await fetch(`${base}/health`, { signal: AbortSignal.timeout(1500) })
        if (!res.ok) return null
        const data = (await res.json().catch(() => null)) as {
          say_subscribers?: unknown
          max_text_length?: unknown
        } | null
        return {
          subscribers: Number(data?.say_subscribers) || 0,
          maxTextLength: Number(data?.max_text_length) || 0,
        }
      } catch {
        return null
      }
    }

    // 服务端端口被占用时会自动换端口并写入 port.txt，这里按文件回退探测
    function portFallbackOrigin(): string | null {
      try {
        if (!existsSync(opts.portFile)) return null
        const text = readFileSync(opts.portFile, "utf8").trim()
        if (!/^\d{1,5}$/.test(text)) return null
        const candidate = `${sayUrl.protocol}//${sayUrl.hostname}:${text}`
        return candidate === origin ? null : candidate
      } catch {
        return null
      }
    }

    // 查询服务健康状态，当前地址无响应时按 port.txt 回退探测并切换地址
    async function fetchHealth(): Promise<{ subscribers: number; maxTextLength: number } | null> {
      let health = await fetchHealthAt(origin)
      if (health) return health
      const alt = portFallbackOrigin()
      if (!alt) return null
      health = await fetchHealthAt(alt)
      if (health) {
        log(`服务端口已变化，切换到 ${alt}（原 ${origin} 无响应）`)
        origin = alt
        return health
      }
      return null
    }

    // 根据服务端字数上限更新单段最大字数（留 100 字余量）
    function learnLimit(health: { maxTextLength: number } | null) {
      if (health && health.maxTextLength > 0) {
        maxPartChars = Math.max(200, health.maxTextLength - 100)
      }
    }

    // 轮询等待至少一个朗读网页连上服务，超时或插件卸载返回 false
    async function waitSubscribers(ms: number): Promise<boolean> {
      const deadline = Date.now() + ms
      while (Date.now() < deadline) {
        await sleep(500)
        if (controller.signal.aborted) return false
        const h = await fetchHealth()
        learnLimit(h)
        if (h && h.subscribers > 0) return true
      }
      return false
    }

    // 确保 TTS 服务已启动且朗读网页已连接（必要时拉起启动脚本）
    async function doEnsureReady(): Promise<boolean> {
      let health = await fetchHealth()
      if (!health) {
        log("TTS 服务未启动，正在启动…")
        if (!existsSync(opts.launcher)) {
          log(`启动脚本不存在: ${opts.launcher}`)
          return false
        }
        spawn("cmd", ["/c", opts.launcher, "--port", port, "--no-browser"], {
          detached: true,
          stdio: "ignore",
        }).unref()
        const deadline = Date.now() + 15000
        while (Date.now() < deadline) {
          await sleep(500)
          if (controller.signal.aborted) return false
          health = await fetchHealth()
          if (health) break
        }
        if (!health) {
          log("等待 TTS 服务启动超时，跳过本轮朗读")
          return false
        }
        log("TTS 服务已启动")
      }
      learnLimit(health)
      // 服务端已改为本地播放（LocalPlayer），不再依赖朗读网页连接
      return true
    }

    let ensuring: Promise<boolean> | null = null
    // 合并并发的就绪检查，避免同时拉起多个服务进程
    function ensureReady(): Promise<boolean> {
      if (!ensuring) {
        ensuring = doEnsureReady().finally(() => {
          ensuring = null
        })
      }
      return ensuring
    }

    // 把一段台词 POST 给服务，失败重试最多 3 次，返回是否投递成功
    async function deliver(speech: string, group: string, part: number): Promise<boolean> {
      for (let attempt = 0; attempt < 3; attempt++) {
        if (controller.signal.aborted) return false
        try {
          const res = await fetch(`${origin}${sayPath}`, {
            method: "POST",
            headers: { "Content-Type": "application/json" },
            body: JSON.stringify({ text: speech, voice: opts.voice, speed: opts.speed, group, part }),
            signal: AbortSignal.timeout(opts.timeoutMs),
          })
          if (res.ok) {
            const data = (await res.json().catch(() => null)) as { delivered?: number; local?: boolean } | null
            if (data && data.delivered === 0) {
              log("本地播放合成失败，台词已丢弃")
            } else if (data?.local) {
              log(`已投递 ${speech.length} 字（第 ${part + 1} 段）-> 本地播放`)
            } else {
              log(`已投递 ${speech.length} 字（第 ${part + 1} 段）-> ${data?.delivered ?? "?"} 个网页`)
            }
            return true
          }
          const body = await res.text().catch(() => "")
          log(`投递失败 HTTP ${res.status}: ${body.slice(0, 160)}`)
          if (res.status < 500) return false
        } catch (err) {
          if (controller.signal.aborted) return false
          log(`投递异常: ${err instanceof Error ? err.message : String(err)}`)
        }
        if (attempt < 2) await sleep(400 * (attempt + 1))
      }
      return false
    }

    // 确保服务就绪后，按顺序把多段台词投递给同一分组
    async function speakPieces(pieces: string[], group: string, startPart: number): Promise<void> {
      if (!(await ensureReady())) return
      for (let i = 0; i < pieces.length; i++) {
        const ok = await deliver(pieces[i], group, startPart + i)
        if (!ok || controller.signal.aborted) break
      }
    }

    // 读取会话上下文消息列表，兼容不同的返回结构
    async function readMessages(sessionID: string): Promise<Record<string, unknown>[]> {
      const rawMessages = (await ctx.session.context({ sessionID })) as any
      return Array.isArray(rawMessages)
        ? rawMessages
        : Array.isArray(rawMessages?.data)
          ? rawMessages.data
          : Array.isArray(rawMessages?.messages)
            ? rawMessages.messages
            : []
    }

    const subagentCache = new Map<string, boolean>()
    // 判断会话是否为子智能体会话（结果带缓存）
    async function isSubagent(sessionID: string): Promise<boolean> {
      const cached = subagentCache.get(sessionID)
      if (cached !== undefined) return cached
      try {
        const sessionRaw = (await ctx.session.get({ sessionID })) as Record<string, any> | undefined
        const sessionInfo = sessionRaw?.parentID !== undefined || sessionRaw?.id
          ? sessionRaw
          : (sessionRaw?.data ?? sessionRaw?.info)
        const sub = !!sessionInfo?.parentID
        if (subagentCache.size > 500) subagentCache.clear()
        subagentCache.set(sessionID, sub)
        return sub
      } catch {
        return false
      }
    }

    const groupCache = new Map<string, string>()
    // 同一轮用户消息里的多个 assistant 步骤共用同一个 group，网页端按顺序续播而不互相打断
    async function turnGroup(sessionID: string, messageID: string, fallbackID: string): Promise<string> {
      const cacheKey = `${sessionID}_${messageID}`
      const cached = groupCache.get(cacheKey)
      if (cached) return cached
      let group = `${sessionID}_${messageID || fallbackID}`
      try {
        const messages = await readMessages(sessionID)
        let idx = -1
        for (let i = messages.length - 1; i >= 0; i--) {
          const msg = messages[i] as Record<string, unknown>
          if ((msg?.type ?? msg?.role) === "assistant" && String(msg?.id ?? "") === messageID) {
            idx = i
            break
          }
        }
        for (let i = idx - 1; i >= 0; i--) {
          const msg = messages[i] as Record<string, unknown>
          if ((msg?.type ?? msg?.role) === "user" && msg?.id) {
            group = `${sessionID}_${String(msg.id)}`
            break
          }
        }
      } catch {
        // 读不到上下文时退回消息 ID 分组
      }
      if (groupCache.size > 500) groupCache.clear()
      groupCache.set(cacheKey, group)
      return group
    }

    // 读取会话最后一条 assistant 消息的 ID 和其中的台词
    async function readLastSpeech(sessionID: string): Promise<{ messageID: string; pieces: string[] }> {
      const messages = await readMessages(sessionID)
      let lastAssistant: Record<string, unknown> | undefined
      for (let i = messages.length - 1; i >= 0; i--) {
        const msg = messages[i] as Record<string, unknown>
        const type = msg?.type ?? msg?.role
        if (type === "assistant") {
          lastAssistant = msg
          break
        }
      }
      if (!lastAssistant) return { messageID: "", pieces: [] }

      const content = Array.isArray(lastAssistant.content)
        ? (lastAssistant.content as Record<string, unknown>[])
        : Array.isArray(lastAssistant.parts)
          ? (lastAssistant.parts as Record<string, unknown>[])
          : []
      const text = content
        .filter((part) => part && part.type === "text" && typeof part.text === "string")
        .map((part) => String(part.text))
        .join("\n")
      return { messageID: String(lastAssistant.id ?? ""), pieces: extractPieces(text) }
    }

    const sessionChains = new Map<string, Promise<void>>()
    // 同一会话的事件按到达顺序串行处理，避免即时投递和结尾补发抢跑
    function enqueue(sessionID: string, task: () => Promise<void>) {
      const prev = sessionChains.get(sessionID) ?? Promise.resolve()
      const next = prev.then(task, task).catch((err) => {
        if (!controller.signal.aborted) log(`任务异常: ${err instanceof Error ? err.message : String(err)}`)
      })
      sessionChains.set(sessionID, next)
      void next.finally(() => {
        if (sessionChains.get(sessionID) === next) sessionChains.delete(sessionID)
      })
    }

    // 处理文本段结束事件：即时提取并投递该段新出现的台词
    async function handleTextEnded(event: any) {
      if (controller.signal.aborted) return
      try {
        const data = event?.data ?? {}
        const sessionID = String(data.sessionID ?? "")
        const messageID = String(data.assistantMessageID ?? "")
        const ordinal = Number(data.ordinal ?? 0)
        const text = typeof data.text === "string" ? data.text : ""
        if (!sessionID || !messageID || !text) return
        if (await isSubagent(sessionID)) return

        const pieces = extractPieces(text)
        if (!pieces.length) return
        const fresh: string[] = []
        for (let i = 0; i < pieces.length; i++) {
          // 多实例收到同一事件时只让一份投递
          if (claimOnce(`${sessionID}_q_${messageID}_${ordinal}_${i}`)) fresh.push(pieces[i])
        }
        if (!fresh.length) return

        const part = readSpokenPieces(sessionID, messageID).length
        for (const piece of fresh) appendSpokenPiece(sessionID, messageID, piece)
        log(`会话 ${sessionID} 消息 ${messageID} 文本段 ${ordinal} 即时提取到 ${fresh.length} 句`)
        const group = await turnGroup(sessionID, messageID, String(event?.id ?? ""))
        await speakPieces(fresh, group, part)
      } catch (err) {
        if (controller.signal.aborted) return
        log(`即时朗读处理失败: ${err instanceof Error ? err.message : String(err)}`)
      }
    }

    // 处理回复结束事件：补发尚未即时朗读的台词（按次数去重）
    async function handleDone(sessionID: string, eventID: string) {
      if (controller.signal.aborted) return
      try {
        // 同一事件会被多份插件实例收到，先抢占，只有一份继续处理
        if (eventID && !claimOnce(`${sessionID}_ev_${eventID}`)) return
        if (await isSubagent(sessionID)) {
          return // 跳过子智能体会话
        }

        let { messageID, pieces } = await readLastSpeech(sessionID)
        const stale = !pieces.length || (!!messageID && lastPlayed.get(sessionID) === messageID)
        if (stale) {
          // 事件可能早于最终消息落盘，稍等后再读一次
          await new Promise((resolve) => setTimeout(resolve, 350))
          if (controller.signal.aborted) return
          ;({ messageID, pieces } = await readLastSpeech(sessionID))
        }
        if (!pieces.length) return
        if (messageID && lastPlayed.get(sessionID) === messageID) {
          log(`重复消息 ${messageID}，跳过`)
          return
        }
        if (messageID) {
          if (lastPlayed.size > 500) lastPlayed.clear()
          lastPlayed.set(sessionID, messageID)
        }
        if (messageID && !claimOnce(`${sessionID}_${messageID}`)) {
          log(`消息 ${messageID} 已被其他插件实例处理，跳过重复投递`)
          return
        }

        // 去掉已由 session.text.ended 即时朗读过的句子（按出现次数扣减）
        const spoken = readSpokenPieces(sessionID, messageID)
        const counts = new Map<string, number>()
        for (const piece of spoken) counts.set(piece, (counts.get(piece) ?? 0) + 1)
        const remaining: string[] = []
        for (const piece of pieces) {
          const count = counts.get(piece) ?? 0
          if (count > 0) {
            counts.set(piece, count - 1)
            continue
          }
          remaining.push(piece)
        }
        if (!remaining.length) {
          log(`会话 ${sessionID} 消息 ${messageID} 台词已即时朗读，跳过补发`)
          return
        }

        for (const piece of remaining) appendSpokenPiece(sessionID, messageID, piece)
        const speech = remaining.join("\n")
        const parts = splitSpeech(speech, maxPartChars)
        log(`会话 ${sessionID} 消息 ${messageID} 补发未读 ${speech.length} 字（${parts.length} 段）`)
        const group = await turnGroup(sessionID, messageID, eventID)
        await speakPieces(parts, group, spoken.length)
      } catch (err) {
        if (controller.signal.aborted) return
        const message = err instanceof Error ? err.message : String(err)
        log(`处理失败: ${message}`)
      }
    }

    // 全局插件会在每个打开过的位置各加载一份，只让事件所在位置的那一份处理，避免重复投递
    const ownDir = normalizeDir(ctx.location?.directory)
    const loop = (async () => {
      for await (const event of ctx.event.subscribe({
        types: ["session.execution.succeeded", "session.text.ended"],
        signal: controller.signal,
      })) {
        const eventDir = normalizeDir((event as { location?: { directory?: string } }).location?.directory)
        if (ownDir && eventDir && eventDir !== ownDir) continue
        if (event.type === "session.text.ended") {
          const ev = event as any
          const sessionID = String(ev?.data?.sessionID ?? "")
          if (sessionID) enqueue(sessionID, () => handleTextEnded(ev))
          continue
        }
        if (event.type !== "session.execution.succeeded") continue
        const sessionID = (event as { data?: { sessionID?: string } }).data?.sessionID
        const eventID = String((event as { id?: unknown }).id ?? "")
        if (sessionID) enqueue(sessionID, () => handleDone(sessionID, eventID))
      }
    })()
    loop.catch((err) => {
      if (!controller.signal.aborted) {
        log(`事件订阅中断: ${err instanceof Error ? err.message : String(err)}`)
      }
    })

    pruneClaims()
    log(`已加载，投递地址 ${opts.endpoint}，音色 ${opts.voice}，位置 ${ctx.location?.directory ?? "?"}`)
    return () => {
      controller.abort()
    }
  },
})
