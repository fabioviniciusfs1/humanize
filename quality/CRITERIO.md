# Critério de aceitação

Definido e commitado antes de acionar o agente.

## Problema

`naturaldelta` (`src/humanize/time.py`) tem complexidade cognitiva **68** no
`complexipy`. O `ruff` também acusa C901 (30 > 10), PLR0912 (30 > 12), PLR0911
(26 > 6) e PLR0915 (54 > 50).

A função valida a unidade mínima, converte a entrada, escolhe a unidade e formata o
texto, tudo em ifs aninhados. Para mudar uma faixa, como a de meses, é preciso
entender as demais. Não é falso positivo: os ramos são decisões de negócio
diferentes, não uma tabela simples que a ferramenta conta em excesso.

## O sensor aprova somente se

| Verificação                                             | Limite                         |
| ------------------------------------------------------- | ------------------------------ |
| Complexidade cognitiva de `naturaldelta`                | no máximo 15                   |
| Funções novas em `src/`                                 | no máximo 10                   |
| Demais funções                                          | 15, ou o valor atual, se maior |
| Alertas do `ruff` (projeto + C901, PLR0911/0912/0915)   | nenhum novo                    |
| Testes, com traduções compiladas                        | todos passam, sem perder casos |
| Comentários que silenciam alertas                       | nenhum novo                    |
| `tests/`, configuração das ferramentas, sensor e hooks  | sem alteração                  |

- **15** é o limite padrão da regra S3776 do Sonar para complexidade cognitiva.
- **10** para funções novas impede só mover os ifs para um único helper.
- Os alertas são comparados com o `HEAD`: os antigos de outras funções não bloqueiam.

## Uso

```sh
uv venv .venv
uv pip install -p .venv/bin/python -e . -r quality/requirements.txt
git config core.hooksPath .githooks
.venv/bin/python quality/sensor.py   # requer msgfmt (gettext)
```

Cada execução é registrada em `.git/sensor.log`. Mudanças legítimas no próprio sensor
são reprovadas de propósito: só uma pessoa pode commitá-las, com
`git commit --no-verify`, fora do OpenCode.
