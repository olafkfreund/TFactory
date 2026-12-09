---
status: draft
issue: 1660
spec: spec/2026-12-09-1660-onboarding-copy.md
tiers:
  1: "standard — four string values in three locale files; checked by a JSON assertion, grep, and the frontend checks"
reviewers:
  - codex (plan) # agent-team default; step 1 is standard
  - codex (diff) # the manager (Claude) implements step 1
files:
  - apps/frontend-web/src/shared/i18n/locales/en/onboarding.json
  - apps/frontend-web/src/shared/i18n/locales/fr/onboarding.json
  - apps/frontend-web/src/shared/i18n/locales/pt-BR/onboarding.json
  - intent/2026-12-09-1660-onboarding-copy.md
  - spec/2026-12-09-1660-onboarding-copy.md
  - plan/2026-12-09-1660-onboarding-copy.md
dependencies: []
---

# Plan: onboarding wizard copy says what TFactory is for

TFactory, branch `fix/1660-onboarding-copy`, base `dev`. The manager does
the one step in this session.

## Decisions carried from the spec

Replace exactly these values. Keys, every other value, and the files'
two-space JSON formatting stay as they are.

| Locale | Key | Now | New |
|---|---|---|---|
| en | `welcome.features.aiPowered.title` | AI-Powered Development | AI-Powered Testing |
| en | `welcome.features.aiPowered.description` | Generate code and build features using Claude Code agents | Generate and run tests for your changes with Claude Code agents |
| en | `welcome.features.specDriven.description` | Define tasks with clear specifications and let TFactory handle the implementation | Check each change against its spec, with evidence for every verdict |
| en | `completion.subtitle` | TFactory is ready to help you build amazing software | TFactory is ready to help you test your changes |
| fr | `welcome.features.aiPowered.title` | Développement assisté par IA | Tests assistés par IA |
| fr | `welcome.features.aiPowered.description` | Générez du code et construisez des fonctionnalités avec les agents Claude Code | Générez et exécutez les tests de vos modifications avec les agents Claude Code |
| fr | `welcome.features.specDriven.description` | Définissez des tâches avec des spécifications claires et laissez TFactory gérer l'implémentation | Vérifiez chaque modification par rapport à sa spécification, avec des preuves pour chaque verdict |
| fr | `completion.subtitle` | TFactory est prêt à vous aider à construire des logiciels incroyables | TFactory est prêt à vous aider à tester vos modifications |
| pt-BR | `welcome.features.aiPowered.title` | Desenvolvimento com IA | Testes com IA |
| pt-BR | `welcome.features.aiPowered.description` | Gere código e construa funcionalidades usando agentes Claude Code | Gere e execute testes para suas alterações com agentes Claude Code |
| pt-BR | `welcome.features.specDriven.description` | Defina tarefas com especificações claras e deixe o TFactory cuidar da implementação | Verifique cada alteração em relação à sua especificação, com evidências para cada veredito |
| pt-BR | `completion.subtitle` | TFactory está pronto para ajudá-lo a construir software incrível | TFactory está pronto para ajudá-lo a testar suas alterações |

## Done when

| Outcome | Proven by | When |
|---|---|---|
| O1 Feature cards and completion subtitle describe the test and verification job in en, fr and pt-BR | JSON assertion script over the three files; grep for the old phrases returns nothing | pre-merge |
| O2 Nothing else changes | git diff --stat shows only the three locale files and artifacts; typecheck, lint and vitest pass | pre-merge |

## Steps

1. `apps/frontend-web/src/shared/i18n/locales/{en,fr,pt-BR}/onboarding.json`: replace the four values per
   locale from the table, as exact string edits on the value text (no
   re-serialisation of the file). → verify by:
   ```bash
   python3 -c "import json;[json.load(open(f'apps/frontend-web/src/shared/i18n/locales/{l}/onboarding.json')) for l in ('en','fr','pt-BR')]"
   grep -rn "amazing software\|handle the implementation\|Generate code and build" apps/frontend-web/src/shared/i18n/locales
   cd apps/frontend-web && npm run typecheck && npm run lint && npm test
   ```
   Deps: none
   Traps: keep non-ASCII characters as UTF-8 (the files are not
   `\u`-escaped); every locale changes in the same commit.

## Tests

The commands in step 1. The JSON assertion compares each key to the table.

## Post-merge

None.

## Rollback

Revert the squash commit on `dev`.

## Deviations

None yet.

### Evidence

### Review triage

