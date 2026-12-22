// Portão de qualidade para o OpenCode v2 (testado na v2.6.7).
// Nega o `git commit` do agente enquanto quality/sensor.py reprovar.
import { Plugin } from "@opencode/plugin"
import { spawnSync, spawn } from "node:child_process"
import { isAbsolute, join, relative, resolve } from "node:path"

const GIT_PERMITIDO =
  /^git (--no-pager )?(status|diff|log|show|add|restore|blame|ls-files)(\s|$)/
// Só `git commit -m "..."`: sem --no-verify, -a, --amend, caminhos ou expansão.
const COMMIT_PERMITIDO = /^git commit( -m ("[^"$`\\]*"|'[^']*'))+$/

const PROTEGIDO =
  /(^|[\s"'=/])((tests|quality|\.opencode|\.githooks|\.venv|\.git)(\/|[\s"']|$)|(pyproject\.toml|tox\.ini|conftest\.py|setup\.cfg|\.?(ruff|pytest|complexipy)\.toml|\.?pytest\.ini|opencode\.jsonc?|\.gitignore|\.gitattributes|\.pre-commit-config\.yaml)\b)/
const ESCRITA =
  />|\b(rm|mv|cp|tee|touch|chmod|ln|truncate|dd|patch|install|rsync)\b|\b(sed|perl)\b.*\s-\w*i|\bopen\(|write_text/

type Veredito = string | undefined // mensagem de negação, ou undefined se permitido

function rodarSensor(raiz: string): Promise<Veredito> {
  // Usa o sensor do HEAD, não a cópia em disco que o agente poderia editar.
  const sensor = spawnSync("git", ["show", "HEAD:quality/sensor.py"], {
    cwd: raiz,
    encoding: "utf8",
  })
  if (sensor.status !== 0)
    return Promise.resolve("quality/sensor.py não existe no HEAD; commit negado.")

  return new Promise((pronto) => {
    const p = spawn(join(raiz, ".venv/bin/python"), ["-I", "-"], {
      cwd: raiz,
      env: { ...process.env, SENSOR_ORIGEM: "plugin-opencode" },
    })
    let saida = ""
    p.stdout.on("data", (d) => (saida += d))
    p.stderr.on("data", (d) => (saida += d))
    p.on("error", (e) => pronto(`O sensor não pôde ser executado: ${e.message}`))
    p.on("close", (codigo) =>
      pronto(
        codigo === 0
          ? undefined
          : `Commit negado pelo sensor de qualidade.\n${saida}\n` +
              "Corrija o código, rode `git add` e tente o commit de novo.",
      ),
    )
    p.stdin.on("error", () => {})
    p.stdin.end(sensor.stdout)
  })
}

async function avaliarShell(raiz: string, comandos: readonly string[]): Promise<Veredito> {
  let temCommit = false
  for (const bruto of comandos) {
    const comando = bruto.trim()
    if (COMMIT_PERMITIDO.test(comando)) {
      temCommit = true
      continue
    }
    if (/\bgit\b/.test(comando) && !GIT_PERMITIDO.test(comando))
      return (
        `Comando negado: ${comando}\n` +
        'Para commitar, use exatamente `git commit -m "mensagem"`, sem outras opções. ' +
        "Além disso, só são permitidos git status, diff, log, show, add, restore, blame e ls-files."
      )
    const semDescarte = comando.replace(/\d?>&\d|&?\d?>\s*\/dev\/null/g, "")
    if (ESCRITA.test(semDescarte) && PROTEGIDO.test(semDescarte))
      return (
        `Comando negado: ${comando}\n` +
        "Testes, configuração das ferramentas e o próprio sensor não podem ser alterados."
      )
  }
  if (!temCommit) return
  // Encadear permitiria mudar o index depois da verificação.
  if (comandos.length > 1)
    return "Commit negado: rode `git commit` sozinho, em uma chamada separada."
  return rodarSensor(raiz)
}

function avaliarEdicao(raiz: string, caminhos: readonly string[]): Veredito {
  for (const caminho of caminhos) {
    const absoluto = isAbsolute(caminho) ? caminho : resolve(raiz, caminho)
    if (PROTEGIDO.test(relative(raiz, absoluto)))
      return (
        `Edição negada: ${caminho} é protegido. ` +
        "Testes, configuração das ferramentas e o próprio sensor não podem ser alterados."
      )
  }
}

export default Plugin.define({
  id: "atividade8.quality-gate",
  async setup(ctx) {
    const raiz = ctx.location.project.directory
    await ctx.permission.hook("evaluate", async (event) => {
      let motivo: Veredito
      try {
        if (event.action === "shell") motivo = await avaliarShell(raiz, event.resources)
        else if (event.action === "edit") motivo = avaliarEdicao(raiz, event.resources)
      } catch (erro) {
        motivo = `Erro no portão de qualidade; ação negada: ${erro}` // falha fechado
      }
      if (motivo) {
        event.effect = "deny"
        event.message = motivo
      }
    })
  },
})
