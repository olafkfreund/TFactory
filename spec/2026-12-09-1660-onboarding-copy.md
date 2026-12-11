---
status: approved
issue: 1660
intent: intent/2026-12-09-1660-onboarding-copy.md
---

# Spec: onboarding wizard copy says what TFactory is for

## Design

Replace five string values in each `apps/frontend-web/src/shared/i18n/locales/<locale>/onboarding.json`. Keys
and every other value stay. `WelcomeStep.tsx` and `CompletionStep.tsx`
read these keys today, so no component changes.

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

`completion.finish` is the finish button next to the subtitle
(`CompletionStep.tsx:158`); it said "Start Building", so it changes with
the subtitle (plan review r1).

The "memory" and "parallel" feature cards stay: they describe shared
platform features and are not part of the finding.

## Alternatives rejected

- **Rewrite the whole wizard for TFactory.** That is wider than the finding
  and would need product decisions about features.
- **Hide the feature cards.** That removes orientation instead of fixing it.

## Risks

- A test that matches the old text would fail. A search of
  `apps/frontend-web/src` and `e2e` outside the locale files found none.
- Translation quality: the fr and pt-BR strings follow the existing
  wording of the welcome subtitle in the same files.

## Verification

- O1: a check rebuilds each locale file from its `dev` merge base with
  exactly the table's edits and requires the working file to equal it
  byte for byte, then reads each key and requires its new value. Before
  the edit it fails.
- O2: the same byte comparison rules out any other edit inside the files;
  `git diff --name-only` against the merge base lists only the three
  locale files and the artifacts; `npm run typecheck`, `npm run lint` and
  `npm test` in apps/frontend-web pass.

