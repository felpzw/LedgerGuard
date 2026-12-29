# Contribuindo com o LedgerGuard

Obrigado por contribuir com o **LedgerGuard**! Este guia define o fluxo de branches (**GitFlow Enxuto**), o padrão de commits, as invariantes arquiteturais obrigatórias e os quality gates exigidos antes de qualquer merge.

---

## 1. Fluxo de Branches (GitFlow Enxuto)

O repositório mantém duas branches de longa duração protegidas (`main` e `develop`):

| Branch | Propósito | Estratégia de Merge |
|---|---|---|
| `main` | Releases estáveis (com tags semânticas `v0.x.0`) | Apenas PRs **`develop → main`** via **Merge Commit tradicional** (`--merge`) |
| `develop` | Integração contínua de novas entregas | Apenas PRs **`<tipo>/* → develop`** via **Squash & Merge** (`--squash`) |

### Regras do Fluxo
1. **Crie toda branch de trabalho a partir de `develop` atualizada:**
   ```bash
   git checkout develop
   git pull origin develop
   git checkout -b <tipo>/<descricao-curta>
   ```
   Prefixos aceitos: `feat/*`, `fix/*`, `docs/*`, `test/*`, `chore/*`.
2. **Integre `<tipo>/* → develop` via Squash & Merge:**
   - Aguarde o check obrigatório **`quality-gates`** (`LedgerGuard CI`) ficar verde.
   - Faça o merge usando **Squash & Merge**.
   - A branch temporária é deletada automaticamente (`delete_branch_on_merge: true`).
3. **Promova releases `develop → main` exclusivamente via Merge Commit tradicional:**
   - **Nunca** use *Squash & Merge* de `develop` para `main` (isso quebra a ancestralidade comum e gera conflitos/PRs duplicadas nas próximas releases).
   - Aguarde o check **`quality-gates`** ficar verde e execute o merge tradicional (`--merge`).
   - Crie uma tag semântica após a release (ex.: `git tag -a v0.2.0 -m "release: v0.2.0" && git push origin v0.2.0`).

> **Proteções ativas no GitHub:** tanto `main` quanto `develop` exigem o status check `quality-gates` (`strict: true`), bloqueiam *force push* e deleção, e não exigem aprovação de revisor externo (permitindo fluxo ágil em contribuição solo).

---

## 2. Conventional Commits

Todos os commits e títulos de PR devem seguir o padrão:

```text
<tipo>(<escopo-opcional>): <descrição imperativa curta>
```

Tipos comuns: `feat`, `fix`, `docs`, `test`, `chore`, `ci`, `refactor`.

Exemplos:
- `feat(ollama): add optional OpenAI-compatible base_url support`
- `fix(webhooks): serialize Decimal validation errors in HTTP 422`
- `docs(gitflow): add CONTRIBUTING.md and link from README`
- `ci(gitflow): cancel redundant pull_request workflow runs`

---

## 3. Invariantes Arquiteturais Obrigatórias

Antes de editar código, respeite integralmente [`AGENTS.md`](AGENTS.md) e [`DOMAIN.md`](DOMAIN.md):

1. **Python 3.12 + Tipagem Estrita:** `from __future__ import annotations` em todo módulo e conformidade total com `mypy --strict app`.
2. **Fronteiras Pydantic v2:** nunca trafegue `dict` cru entre API, domínio, RAG e adapters.
3. **Dinheiro sem `float`:** valores monetários sempre em `Decimal` (domínio) ou `int` em centavos (banco/ERP).
4. **Isolamento de `app/domain/`:** proibido importar `fastapi`, `langgraph`, `langchain`, `psycopg`, `httpx` ou SDKs externos na camada de domínio.
5. **Fail-Closed Absoluto:** qualquer exceção, falha de RAG, timeout/erro de schema de LLM, política expirada/inexistente ou citação inválida deve resultar em `NEEDS_REVIEW` — nunca em `AUTO_APPROVED`.
6. **Pureza no `interrupt()`:** `await_human_decision` deve permanecer 100% puro (zero rede, escrita em banco ou logs com efeito colateral).
7. **Zero PII em Claro:** CPF, CNPJ, chaves Pix e IBAN devem ser mascarados antes de sair do domínio para Telegram, Slack, prompts ou logs JSON.
8. **Testes Determinísticos:** nunca dependa de API externa nos testes; use `FakeStructuredLLM`, `httpx.MockTransport` e doubles determinísticos.

---

## 4. Setup Local e Quality Gates

```bash
cp .env.example .env
docker compose up -d postgres
python3.12 -m venv .venv
source .venv/bin/activate
pip install -e ".[dev]"
alembic upgrade head
```

Antes de abrir ou atualizar uma PR, execute obrigatoriamente:

```bash
ruff check .
mypy --strict app
pytest -q -W default
```

*(O CI executa os mesmos três comandos no job `quality-gates` usando o serviço `pgvector/pgvector:pg16`.)*

---

## 5. Checklist Rápido Antes de Abrir PR

- [ ] Branch criada a partir de `develop` usando prefixo válido (`feat/*`, `fix/*`, `docs/*`, `test/*`, `chore/*`).
- [ ] Título e commits seguem Conventional Commits.
- [ ] `ruff check .` sem erros.
- [ ] `mypy --strict app` sem erros.
- [ ] `pytest -q -W default` 100% verde (ou testes unitários locais + `quality-gates` verde no GitHub Actions se o Postgres local estiver desligado).
- [ ] Invariantes de *fail-closed*, pureza do `interrupt()`, `Decimal`/centavos, isolamento de `app/domain/` e mascaramento de PII preservadas.
- [ ] Documentação atualizada (`README.md`, `.env.example`, `DOMAIN.md`, `AGENTS.md`) quando aplicável.
- [ ] PR de `<tipo>/* → develop` marcada para **Squash & Merge**; PR de release `develop → main` marcada para **Merge Commit** (`--merge`).
