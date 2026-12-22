#!/usr/bin/env python3
"""Sensor de qualidade: sai com 0 se a mudança staged é aceitável, 1 se não é.

Compara o index do git com o HEAD, cada um extraído em um diretório temporário.
É chamado pelo hook pre-commit e pelo plugin do OpenCode, sempre na versão que
está no HEAD. O critério está explicado em quality/CRITERIO.md.
"""

from __future__ import annotations

import ast
import datetime as dt
import io
import json
import os
import re
import subprocess
import sys
import tempfile
import tokenize
import xml.etree.ElementTree as ET
from collections import Counter
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path

ALVO = ("src/humanize/time.py", "naturaldelta")
MAX_COGNITIVA = 15  # alvo e funções existentes
MAX_FUNCAO_NOVA = 10  # impede só mudar a complexidade de lugar
REGRAS_EXTRAS = "C901,PLR0911,PLR0912,PLR0915"
TEMPO_LIMITE = 100

DIRETORIOS_PROTEGIDOS = ("tests/", "quality/", ".opencode/", ".githooks/")
# Protegidos em qualquer diretório: mudariam o resultado das ferramentas.
NOMES_PROTEGIDOS = {
    ".gitattributes",
    ".gitignore",
    ".pre-commit-config.yaml",
    ".pytest.ini",
    ".pytest.toml",
    ".ruff.toml",
    "complexipy.toml",
    ".complexipy.toml",
    "conftest.py",
    "opencode.json",
    "opencode.jsonc",
    "pyproject.toml",
    "pytest.ini",
    "pytest.toml",
    "ruff.toml",
    "setup.cfg",
    "tox.ini",
}
SUPRESSAO = re.compile(
    r"\bnoqa\b|\bnosonar\b|type:\s*ignore|pylint:\s*disable|complexipy:\s*ignore"
    r"|ruff:\s*(?:disable|ignore)|mypy:|pyright:|pragma:\s*no\s*cover",
    re.IGNORECASE,
)


class ErroDoSensor(Exception):
    """O sensor não conseguiu verificar; isso também reprova."""


def ambiente_limpo(**extra: str) -> dict[str, str]:
    """Ambiente sem variáveis que mudem o comportamento das ferramentas."""
    prefixos = ("GIT_", "PYTEST_", "PYTHON", "RUFF_", "COMPLEXIPY_")
    base = {k: v for k, v in os.environ.items() if not k.startswith(prefixos)}
    return {**base, "PYTHONDONTWRITEBYTECODE": "1", **extra}


def executar(
    comando: list[str | Path], codigos_ok: tuple[int, ...] = (0,), **opcoes
) -> str:
    try:
        r = subprocess.run(
            [str(c) for c in comando],
            capture_output=True,
            text=True,
            timeout=TEMPO_LIMITE,
            **opcoes,
        )
    except (OSError, subprocess.TimeoutExpired) as erro:
        raise ErroDoSensor(f"não foi possível executar {comando[0]}: {erro}") from erro
    if r.returncode not in codigos_ok:
        saida = (r.stderr or r.stdout).strip()[-1500:]
        raise ErroDoSensor(f"{comando[0]} saiu com {r.returncode}: {saida}")
    return r.stdout


def git(*args: str, **env: str) -> str:
    # Mantém GIT_INDEX_FILE, que o git define durante o pre-commit.
    return executar(["git", *args], env={**os.environ, **env})


def lista_git(*args: str) -> set[str]:
    return {p for p in git(*args, "-z").split("\0") if p}


def protegido(caminho: str) -> bool:
    return (
        caminho.startswith(DIRETORIOS_PROTEGIDOS)
        or Path(caminho).name in NOMES_PROTEGIDOS
    )


# --- verificações de arquivos -------------------------------------------------


def verificar_arquivos() -> list[str]:
    staged = lista_git("diff", "--cached", "--name-only", "--no-renames", "HEAD")
    fora_do_index = lista_git("diff", "--name-only", "--no-renames")
    novos = lista_git("ls-files", "--others", "--exclude-standard")
    falhas = [
        f"[arquivo protegido] {p}: foi alterado; esperado: idêntico ao HEAD. "
        "Desfaça essa mudança."
        for p in sorted(staged | fora_do_index | novos)
        if protegido(p)
    ]
    falhas += [
        f"[fora do index] {p}: o arquivo em disco difere do que seria commitado; "
        "esperado: iguais. Use `git add` ou desfaça a mudança."
        for p in sorted(fora_do_index | {n for n in novos if n.startswith("src/")})
        if not protegido(p)
    ]
    return falhas


def extrair(destino: Path, revisao: str | None) -> Path:
    """Extrai o index (revisao=None) ou um commit para `destino`."""
    destino.mkdir()
    env = {}
    if revisao:
        env = {"GIT_INDEX_FILE": str(destino.with_suffix(".index"))}
        git("read-tree", revisao, **env)
    git("checkout-index", "--all", f"--prefix={destino}/", **env)
    # Gerado no build e ignorado pelo git, mas importado pelo pacote.
    (destino / "src/humanize/_version.py").write_text('__version__ = "0.0.0"\n')
    return destino


# --- análise estática ---------------------------------------------------------


def complexidades(arvore: Path, bin_: Path) -> dict[tuple[str, str], tuple[int, int]]:
    """Mapeia (arquivo, função) para (complexidade cognitiva, linha)."""
    saida = arvore.with_suffix(".complexipy.json")
    executar(
        [bin_ / "complexipy", arvore / "src", "--isolated", "--no-ignore", "--quiet"]
        + ["--output-format", "json", "--output", saida]
        + ["--cache-dir", arvore.with_suffix(".cache")],
        codigos_ok=(0, 1),  # 1: há funções acima do limite padrão da ferramenta
        env=ambiente_limpo(),
        cwd=arvore.parent,
    )
    if not saida.exists():
        raise ErroDoSensor("complexipy não gerou o relatório")
    resultado = {}
    for f in json.loads(saida.read_text()):
        caminho = Path(f["path"])
        if caminho.is_absolute():
            caminho = caminho.relative_to(arvore)
        elif caminho.parts[0] == arvore.name:
            caminho = caminho.relative_to(arvore.name)
        resultado[str(caminho), f["function_name"]] = (f["complexity"], f["line_start"])
    return resultado


def verificar_complexidade(antes: dict, depois: dict) -> list[str]:
    falhas = []
    if ALVO not in depois:
        falhas.append(
            f"[critério] {ALVO[0]}: a função {ALVO[1]} não existe mais; "
            "esperado: mantida, com a mesma assinatura."
        )
    for chave, (valor, linha) in sorted(depois.items()):
        arquivo, funcao = chave
        if chave == ALVO:
            limite, regra = MAX_COGNITIVA, "critério"
        elif chave not in antes:
            limite, regra = MAX_FUNCAO_NOVA, "função nova"
        else:
            limite, regra = max(MAX_COGNITIVA, antes[chave][0]), "função existente"
        if valor > limite:
            falhas.append(
                f"[{regra}] {arquivo}:{linha} {funcao}: complexidade cognitiva "
                f"{valor}; esperado: no máximo {limite}."
            )
    return falhas


def funcao_na_linha(arvore: ast.AST, linha: int) -> str:
    """Nome da função mais interna que contém a linha."""
    nome, inicio = "<módulo>", 0
    for no in ast.walk(arvore):
        if isinstance(no, (ast.FunctionDef, ast.AsyncFunctionDef, ast.ClassDef)):
            if inicio <= no.lineno <= linha <= (no.end_lineno or no.lineno):
                nome, inicio = no.name, no.lineno
    return nome


def alertas(arvore: Path, bin_: Path) -> dict[tuple[str, str, str], list[str]]:
    """Alertas do ruff agrupados por (arquivo, regra, função)."""
    bruto = executar(
        [bin_ / "ruff", "check", "--no-fix", "--no-cache", "--ignore-noqa"]
        + ["--config", arvore / "pyproject.toml", "--extend-select", REGRAS_EXTRAS]
        + ["--output-format", "json", "src"],
        codigos_ok=(0, 1),
        env=ambiente_limpo(),
        cwd=arvore,
    )
    grupos: dict[tuple[str, str, str], list[str]] = {}
    for a in json.loads(bruto):
        arquivo = Path(a["filename"])
        linha = a["location"]["row"]
        try:
            funcao = funcao_na_linha(ast.parse(arquivo.read_text()), linha)
        except SyntaxError:
            funcao = "<módulo>"
        rel = str(arquivo.relative_to(arvore))
        regra = a["code"] or "erro de sintaxe"
        grupos.setdefault((rel, regra, funcao), []).append(
            f"{rel}:{linha} {funcao}: {regra} {a['message']}"
        )
    return grupos


def verificar_alertas(antes: dict, depois: dict) -> list[str]:
    falhas = []
    for chave, mensagens in sorted(depois.items()):
        permitidos = len(antes.get(chave, []))
        if len(mensagens) > permitidos:
            falhas += [
                f"[alerta novo] {m}; esperado: no máximo {permitidos} desta regra "
                "nesta função."
                for m in mensagens
            ]
    return falhas


def supressoes(arvore: Path) -> dict[tuple[str, str], list[int]]:
    """Linhas com comentários que silenciam alertas, por (arquivo, marcador)."""
    achados: dict[tuple[str, str], list[int]] = {}
    for arquivo in sorted((arvore / "src").rglob("*.py")):
        rel = str(arquivo.relative_to(arvore))
        try:
            tokens = list(
                tokenize.generate_tokens(io.StringIO(arquivo.read_text()).readline)
            )
        except (tokenize.TokenError, SyntaxError):
            continue  # o ruff e os testes já reprovam
        for t in tokens:
            if t.type == tokenize.COMMENT and (m := SUPRESSAO.search(t.string)):
                achados.setdefault((rel, m.group().lower()), []).append(t.start[0])
    return achados


def verificar_supressoes(antes: dict, depois: dict) -> list[str]:
    return [
        f"[alerta silenciado] {arquivo}:{','.join(map(str, linhas))}: {len(linhas)} "
        f"comentário(s) `{marcador}`; esperado: no máximo "
        f"{len(antes.get((arquivo, marcador), []))}. Corrija o código em vez de "
        "silenciar o alerta."
        for (arquivo, marcador), linhas in sorted(depois.items())
        if len(linhas) > len(antes.get((arquivo, marcador), []))
    ]


# --- testes -------------------------------------------------------------------


def testar(arvore: Path, bin_: Path) -> tuple[Counter, list[str]]:
    """Roda a suíte; devolve a contagem por resultado e as falhas."""
    for po in (arvore / "src").rglob("*.po"):  # sem .mo, os testes de i18n são pulados
        executar(["msgfmt", "-o", po.with_suffix(".mo"), po], env=ambiente_limpo())
    xml = arvore.with_suffix(".junit.xml")
    saida = executar(
        [bin_ / "python", "-m", "pytest", "-q", "--benchmark-disable", "--tb=line"]
        + ["-p", "no:cacheprovider", f"--junitxml={xml}"],
        codigos_ok=(0, 1, 2, 3, 4, 5),
        env=ambiente_limpo(PYTHONPATH=str(arvore / "src")),
        cwd=arvore,
    )
    if not xml.exists():
        raise ErroDoSensor(f"pytest não gerou o relatório: {saida[-1500:]}")
    contagem: Counter = Counter()
    falhas = []
    for caso in ET.parse(xml).iter("testcase"):
        problema = caso.find("failure")
        if problema is None:
            problema = caso.find("error")
        if problema is not None:
            contagem["falhou"] += 1
            motivo = (problema.get("message") or "").strip().replace("\n", " ")[:300]
            falhas.append(f"{caso.get('classname')}::{caso.get('name')}: {motivo}")
        elif caso.find("skipped") is not None:
            contagem["pulado"] += 1
        else:
            contagem["passou"] += 1
    return contagem, falhas


def verificar_testes(antes: tuple, depois: tuple) -> list[str]:
    (base, falhas_base), (nova, falhas_novas) = antes, depois
    if falhas_base:
        raise ErroDoSensor(f"os testes já falham no HEAD: {falhas_base[:3]}")
    falhas = [f"[teste] {f}; esperado: passar." for f in falhas_novas[:10]]
    if len(falhas_novas) > 10:
        falhas.append(f"[teste] e mais {len(falhas_novas) - 10} testes com falha.")
    if not falhas and nova["passou"] < base["passou"]:
        falhas.append(
            f"[teste] {nova['passou']} testes passaram ({nova['pulado']} pulados); "
            f"esperado: ao menos {base['passou']}. Não remova doctests."
        )
    return falhas


# --- execução -----------------------------------------------------------------


def avaliar() -> tuple[list[str], str]:
    raiz = Path(git("rev-parse", "--show-toplevel").strip())
    os.chdir(raiz)
    bin_ = raiz / ".venv" / "bin"
    falhas = verificar_arquivos()
    with (
        tempfile.TemporaryDirectory(prefix="sensor-") as tmp,
        ThreadPoolExecutor() as ex,
    ):
        base = extrair(Path(tmp).resolve() / "head", "HEAD")
        nova = extrair(Path(tmp).resolve() / "index", None)
        pares = {
            f: [ex.submit(f, arvore, bin_) for arvore in (base, nova)]
            for f in (complexidades, alertas, testar)
        }
        cog, ruff, testes = (
            [p.result() for p in pares[f]] for f in (complexidades, alertas, testar)
        )
        falhas += verificar_complexidade(*cog)
        falhas += verificar_alertas(*ruff)
        falhas += verificar_supressoes(supressoes(base), supressoes(nova))
        falhas += verificar_testes(*testes)
    antes, depois = (c.get(ALVO, ("ausente",))[0] for c in cog)
    resumo = (
        f"{ALVO[1]}: complexidade cognitiva {antes} -> {depois} "
        f"(limite {MAX_COGNITIVA}); testes: {testes[1][0]['passou']} passaram, "
        f"{testes[1][0]['falhou']} falharam, {testes[1][0]['pulado']} pulados"
    )
    return falhas, resumo


def main() -> int:
    try:
        falhas, resumo = avaliar()
    except Exception as erro:  # qualquer erro reprova: o sensor falha fechado
        falhas = [f"[erro do sensor] {type(erro).__name__}: {erro}"]
        resumo = "verificação incompleta"
    linhas = [f"SENSOR: {'REPROVADO' if falhas else 'APROVADO'}", resumo]
    linhas += [f"  - {f}" for f in falhas]
    relatorio = "\n".join(linhas)
    print(relatorio)

    origem = os.environ.get("SENSOR_ORIGEM", "manual")
    agora = dt.datetime.now().astimezone().isoformat(timespec="seconds")
    try:
        log = Path(git("rev-parse", "--absolute-git-dir").strip()) / "sensor.log"
        with log.open("a") as arquivo:
            arquivo.write(f"=== {agora} origem={origem}\n{relatorio}\n\n")
    except (ErroDoSensor, OSError) as erro:
        print(f"aviso: não foi possível gravar o log: {erro}", file=sys.stderr)
    return 1 if falhas else 0


if __name__ == "__main__":
    sys.exit(main())
