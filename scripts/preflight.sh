#!/usr/bin/env bash
set -u

FAIL=0
WARN=0

ok()   { printf "  [OK]   %s\n" "$1"; }
warn() { printf "  [WARN] %s\n" "$1"; WARN=$((WARN + 1)); }
fail() { printf "  [FAIL] %s\n" "$1"; FAIL=$((FAIL + 1)); }

echo "=== LedgerGuard: Pré-verificação de Ambiente ==="

# 1. Python 3.12
if command -v python3.12 >/dev/null 2>&1; then
  ok "Python encontrado: $(python3.12 --version)"
elif command -v python3 >/dev/null 2>&1 && python3 --version | grep -qE "Python 3\.12\."; then
  ok "Python encontrado: $(python3 --version)"
else
  fail "Python 3.12 não encontrado (atual: $(python3 --version 2>/dev/null || echo 'nenhum'))"
fi

# 2. Docker & Docker Compose
if command -v docker >/dev/null 2>&1; then
  if docker info >/dev/null 2>&1; then
    ok "Docker daemon ativo ($(docker --version | cut -d',' -f1))"
  else
    fail "Docker instalado, mas o daemon não está rodando"
  fi
  if docker compose version >/dev/null 2>&1; then
    ok "Docker Compose disponível ($(docker compose version --short))"
  else
    fail "Plugin 'docker compose' não encontrado"
  fi
else
  fail "Docker não instalado"
fi

# 3. Git & Repositório
if command -v git >/dev/null 2>&1; then
  ok "Git encontrado: $(git --version)"
  if git rev-parse --is-inside-work-tree >/dev/null 2>&1; then
    ok "Diretório atual é um repositório Git"

    if [ -n "$(git config user.name)" ] && [ -n "$(git config user.email)" ]; then
      ok "Identidade Git configurada ($(git config user.name) <$(git config user.email)>)"
    else
      fail "Configure git user.name e user.email antes de iniciar"
    fi

    if [ -z "$(git status --porcelain)" ]; then
      ok "Working tree limpo"
    else
      warn "Working tree possui alterações não commitadas"
    fi

    if git remote get-url origin >/dev/null 2>&1; then
      ok "Remote 'origin' configurado: $(git remote get-url origin)"
    else
      warn "Remote 'origin' não configurado (o agente usará fallback de merge local)"
    fi
  else
    fail "Diretório atual não é um repositório Git (rode 'git init')"
  fi
else
  fail "Git não instalado"
fi

# 4. Branch develop
if git rev-parse --is-inside-work-tree >/dev/null 2>&1; then
  if git show-ref --verify --quiet refs/heads/develop; then
    ok "Branch local 'develop' existe"
  else
    warn "Branch local 'develop' não existe (crie com: git checkout -b develop && git push -u origin develop)"
  fi

  if git show-ref --verify --quiet refs/remotes/origin/develop; then
    ok "Branch remota 'origin/develop' existe"
  else
    warn "Branch remota 'origin/develop' não encontrada (será criada no primeiro push)"
  fi
fi

# 5. GitHub CLI (gh)
if command -v gh >/dev/null 2>&1; then
  if gh auth status >/dev/null 2>&1; then
    ok "GitHub CLI autenticado ($(gh --version | head -n1))"
    if gh repo view >/dev/null 2>&1; then
      ok "Acesso ao repositório remoto via 'gh' confirmado"
    else
      warn "'gh' autenticado, mas este diretório não aponta para um repo GitHub acessível"
    fi
  else
    fail "GitHub CLI instalado, mas não autenticado (rode 'gh auth login')"
  fi
else
  warn "GitHub CLI ('gh') não instalado (sem ele, PRs no GitHub não serão abertos automaticamente)"
fi

echo "------------------------------------------------"
echo "Resultado: ${FAIL} falha(s), ${WARN} aviso(s)"

if [ "$FAIL" -gt 0 ]; then
  echo "Corrija os itens [FAIL] antes de disparar o prompt mestre."
  exit 1
fi

echo "Ambiente pronto para executar o prompt mestre do LedgerGuard."
exit 0
