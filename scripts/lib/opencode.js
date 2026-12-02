// OpenCode V2 server plugin. agentdev init installs a project-scoped copy.
import { Plugin } from "@opencode/plugin"
import { execFile } from "node:child_process"
import { existsSync } from "node:fs"
import { readFile } from "node:fs/promises"
import { dirname, isAbsolute, join } from "node:path"

const project = "__AGENTDEV_PROJECT__"
const envDir = "agent-workspace/.agent/env"

function workspaceRoot(directory) {
  for (let path = directory; ; path = dirname(path)) {
    if (existsSync(join(path, envDir, "python-path"))) return path
    if (existsSync(join(path, ".git")) || dirname(path) === path) return undefined
  }
}

async function runSkill(script, signal) {
  const [python, app] = await Promise.all(["python-path", "agentskill-path"].map(async (name) => {
    const value = (await readFile(join(project, envDir, name), "utf8")).trim()
    if (!isAbsolute(value)) throw new Error(`${name} 无效，请重新执行 agentdev init`)
    return value
  }))
  return new Promise((resolve, reject) => {
    const args = ["-B", join(app, "scripts/lib/run_skill.py"), "--agentdev", "--client", "opencode",
      "--project", project, script]
    const child = execFile(python, args, { cwd: project, signal, timeout: 60_000 }, (error, stdout, stderr) => {
      if (error && error.code !== 2) reject(new Error(stderr.trim() || error.message))
      else resolve({ stdout: stdout.trim(), stderr: stderr.trim(), code: error?.code ?? 0 })
    })
    child.stdin.on("error", () => {}) // The child may exit without reading stdin.
    child.stdin.end("{}")
  })
}

async function startContext(script, signal) {
  try {
    const { stdout, stderr, code } = await runSkill(script, signal)
    if (code) throw new Error(stderr || stdout || `退出码 ${code}`)
    if (!stdout) return ""
    const payload = JSON.parse(stdout)
    return [payload.systemMessage, payload.hookSpecificOutput?.additionalContext]
      .filter((text) => typeof text === "string" && text).join("\n\n")
  } catch (error) {
    return `AgentDevWorkSpace ${script} 执行失败：${error.message}`
  }
}

async function stopContext(signal) {
  const messages = []
  for (const script of ["notes/verify.py", "sdd/check_layout.py"]) {
    try {
      const { stdout, stderr, code } = await runSkill(script, signal)
      const text = [stdout, stderr].filter(Boolean).join("\n")
      if (text || code) messages.push(text || `${script} 退出码 ${code}`)
    } catch (error) {
      if (signal.aborted) break
      messages.push(`${script} 执行失败：${error.message}`)
    }
  }
  return messages.length ? `AgentDevWorkSpace 上一轮结束校验：\n${messages.join("\n\n")}` : ""
}

export default Plugin.define({
  id: "agentdev-workspace",
  async setup(ctx) {
    const location = ctx.location.directory
    // OpenCode discovers project plugins in ancestor directories as well.
    if (workspaceRoot(location) !== project) return
    const controller = new AbortController()
    const { signal } = controller
    const sessions = new Map()
    let pendingStop = Promise.resolve()
    const append = (event, text) => { if (text) event.system.push({ type: "text", text }) }
    const constraints = () => startContext("sdd/load_constraints.py", signal)
    const externalSkills = () => startContext("sdd/load_external_skills.py", signal)

    await ctx.session.hook("context", async (event) => {
      let state = sessions.get(event.sessionID)
      if (!state) {
        const session = await ctx.session.get({ sessionID: event.sessionID })
        if (session.parentID) {
          const [rules, ext] = await Promise.all([constraints(), externalSkills()])
          append(event, rules)
          append(event, ext)
          return
        }
        state = { welcome: startContext("sdd/welcome.py", signal) }
        sessions.set(event.sessionID, state)
      }
      const [rules, ext, welcome, stop] = await Promise.all([constraints(), externalSkills(), state.welcome, state.stop])
      state.welcome = state.stop = undefined
      state.active = true
      append(event, rules)
      append(event, ext)
      append(event, welcome)
      append(event, stop)
    })
    await ctx.session.hook("compaction", async (event) => {
      const [rules, ext] = await Promise.all([constraints(), externalSkills()])
      append(event, rules)
      append(event, ext)
    })

    void (async () => {
      for await (const event of ctx.event.subscribe({ signal, types: ["session.idle", "session.deleted", "session.moved"] })) {
        const id = event.data.sessionID
        const state = sessions.get(id)
        if (!state) continue
        if (event.type !== "session.idle") {
          sessions.delete(id)
        } else if (state.active && (!event.location || event.location.directory === location)) {
          // Idle is a notification, not a blocking Stop hook. Never submit a new turn.
          state.active = false
          state.stop = pendingStop = pendingStop.then(() => signal.aborted ? "" : stopContext(signal))
        }
      }
    })().catch((error) => { if (!signal.aborted) console.error("AgentDevWorkSpace OpenCode:", error) })

    return () => controller.abort()
  },
})
