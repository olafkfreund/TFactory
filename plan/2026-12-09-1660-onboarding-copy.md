---
status: approved
issue: 1660
spec: spec/2026-12-09-1660-onboarding-copy.md
tiers:
  1: "standard — five string values in three locale files; checked by a JSON assertion, grep, and the frontend checks"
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
| en | `welcome.features.specDriven.description` | Define tasks with clear specifications and let TFactory handle the implementation | Check your changes against the spec and review the test results |
| en | `completion.subtitle` | TFactory is ready to help you build amazing software | TFactory is ready to help you test your changes |
| en | `completion.finish` | Finish & Start Building | Finish & Start Testing |
| fr | `welcome.features.aiPowered.title` | Développement assisté par IA | Tests assistés par IA |
| fr | `welcome.features.aiPowered.description` | Générez du code et construisez des fonctionnalités avec les agents Claude Code | Générez et exécutez les tests de vos modifications avec les agents Claude Code |
| fr | `welcome.features.specDriven.description` | Définissez des tâches avec des spécifications claires et laissez TFactory gérer l'implémentation | Vérifiez vos modifications par rapport à la spécification et examinez les résultats des tests |
| fr | `completion.subtitle` | TFactory est prêt à vous aider à construire des logiciels incroyables | TFactory est prêt à vous aider à tester vos modifications |
| fr | `completion.finish` | Terminer et commencer à construire | Terminer et commencer à tester |
| pt-BR | `welcome.features.aiPowered.title` | Desenvolvimento com IA | Testes com IA |
| pt-BR | `welcome.features.aiPowered.description` | Gere código e construa funcionalidades usando agentes Claude Code | Gere e execute testes para suas alterações com agentes Claude Code |
| pt-BR | `welcome.features.specDriven.description` | Defina tarefas com especificações claras e deixe o TFactory cuidar da implementação | Verifique suas alterações em relação à especificação e revise os resultados dos testes |
| pt-BR | `completion.subtitle` | TFactory está pronto para ajudá-lo a construir software incrível | TFactory está pronto para ajudá-lo a testar suas alterações |
| pt-BR | `completion.finish` | Finalizar e Começar a Construir | Finalizar e Começar a Testar |

The same table, read by the step 1 check:

```json copy-table
{
 "en": [
  [
   "welcome.features.aiPowered.title",
   "AI-Powered Development",
   "AI-Powered Testing"
  ],
  [
   "welcome.features.aiPowered.description",
   "Generate code and build features using Claude Code agents",
   "Generate and run tests for your changes with Claude Code agents"
  ],
  [
   "welcome.features.specDriven.description",
   "Define tasks with clear specifications and let TFactory handle the implementation",
   "Check your changes against the spec and review the test results"
  ],
  [
   "completion.subtitle",
   "TFactory is ready to help you build amazing software",
   "TFactory is ready to help you test your changes"
  ],
  [
   "completion.finish",
   "Finish & Start Building",
   "Finish & Start Testing"
  ]
 ],
 "fr": [
  [
   "welcome.features.aiPowered.title",
   "Développement assisté par IA",
   "Tests assistés par IA"
  ],
  [
   "welcome.features.aiPowered.description",
   "Générez du code et construisez des fonctionnalités avec les agents Claude Code",
   "Générez et exécutez les tests de vos modifications avec les agents Claude Code"
  ],
  [
   "welcome.features.specDriven.description",
   "Définissez des tâches avec des spécifications claires et laissez TFactory gérer l'implémentation",
   "Vérifiez vos modifications par rapport à la spécification et examinez les résultats des tests"
  ],
  [
   "completion.subtitle",
   "TFactory est prêt à vous aider à construire des logiciels incroyables",
   "TFactory est prêt à vous aider à tester vos modifications"
  ],
  [
   "completion.finish",
   "Terminer et commencer à construire",
   "Terminer et commencer à tester"
  ]
 ],
 "pt-BR": [
  [
   "welcome.features.aiPowered.title",
   "Desenvolvimento com IA",
   "Testes com IA"
  ],
  [
   "welcome.features.aiPowered.description",
   "Gere código e construa funcionalidades usando agentes Claude Code",
   "Gere e execute testes para suas alterações com agentes Claude Code"
  ],
  [
   "welcome.features.specDriven.description",
   "Defina tarefas com especificações claras e deixe o TFactory cuidar da implementação",
   "Verifique suas alterações em relação à especificação e revise os resultados dos testes"
  ],
  [
   "completion.subtitle",
   "TFactory está pronto para ajudá-lo a construir software incrível",
   "TFactory está pronto para ajudá-lo a testar suas alterações"
  ],
  [
   "completion.finish",
   "Finalizar e Começar a Construir",
   "Finalizar e Começar a Testar"
  ]
 ]
}
```

## Done when

| Outcome | Proven by | When |
|---|---|---|
| O1 Feature cards, completion subtitle and finish button describe the test and verification job in en, fr and pt-BR | step 1 check: each locale equals its dev base plus exactly the planned edits, and each key holds its new value | pre-merge |
| O2 Nothing else changes | the same byte comparison (no other edit inside the files); git diff --name-only against the merge base lists only the three locale files and the artifacts; typecheck, lint and vitest pass | pre-merge |

## Steps

1. `apps/frontend-web/src/shared/i18n/locales/{en,fr,pt-BR}/onboarding.json`: replace the five values per
   locale from the table, as exact string edits on the value text (no
   re-serialisation of the file). → verify by:
   ```bash
   python3 - <<'PY'
   import json, pathlib, re, subprocess
   plan = pathlib.Path("plan/2026-12-09-1660-onboarding-copy.md").read_text()
   table = json.loads(re.search(r"```json copy-table\n(.*?)\n```", plan, re.S).group(1))
   base_ref = subprocess.run(["git", "merge-base", "origin/dev", "HEAD"], capture_output=True, text=True, check=True).stdout.strip()
   for loc, edits in table.items():
       path = f"apps/frontend-web/src/shared/i18n/locales/{loc}/onboarding.json"
       want = subprocess.run(["git", "show", f"{base_ref}:{path}"], capture_output=True, text=True, check=True).stdout
       for key, old, new in edits:
           o, n = json.dumps(old, ensure_ascii=False), json.dumps(new, ensure_ascii=False)
           assert want.count(o) == 1, (loc, key, "old value not found exactly once")
           want = want.replace(o, n)
       got = pathlib.Path(path).read_text()
       assert got == want, (loc, "file is not the base plus exactly the planned edits")
       data = json.loads(got)
       for key, _, new in edits:
           value = data
           for part in key.split("."):
               value = value[part]
           assert value == new, (loc, key)
   print("ok")
   PY
   git diff --name-only "$(git merge-base origin/dev HEAD)" HEAD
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

- 1: step 1 check (copy-table byte comparison) → `ok` (before the edit: AssertionError ('en', 'file is not the base plus exactly the planned edits'))
- 1: `git diff --stat` → 3 files changed, 15 insertions(+), 15 deletions(-)
- O1: step 1 check → ok for en, fr, pt-BR (five keys each)
- O2: `npm run typecheck` → ok; `npm run lint` → 0 errors; `npm test` → 540 passed (42 files)

### Review triage

- codex-plan r1: 3 findings
- codex-plan r1 F1 [blocker] "with evidence for every verdict" overclaims: the verdict validator accepts a verdict with no evidence => fixed (spec: "Check your changes against the spec and review the test results")
- codex-plan r1 F2 [blocker] the JSON-parse and grep checks pass before any copy changes => fixed (step 1 check compares every keyed value and the whole file)
- codex-plan r1 F3 [blocker] git diff --stat cannot see an unrelated edit inside an allowed file, and plain git diff shows nothing once committed => fixed (byte comparison against the merge base; git diff --name-only against the merge base)
- manager addition: completion.finish "Finish & Start Building" changes with the subtitle (found by the PFactory review)
- codex-diff r1: 1 finding
- codex-diff r1 F1 [blocker] the vitest pass is unverified: the reviewer's read-only sandbox could not write Vite's temp config (EROFS); step 1 check, scope, typecheck and lint confirmed => fixed (settled by the PR's CI frontend test job on the reviewed head; the manager's local run passed)
