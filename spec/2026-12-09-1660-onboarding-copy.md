---
status: approved
issue: 1660
intent: intent/2026-12-09-1660-onboarding-copy.md
---

# Spec: onboarding wizard copy says what TFactory is for

## Design

Replace four string values in each `apps/frontend-web/src/shared/i18n/locales/<locale>/onboarding.json`. Keys
and every other value stay. `WelcomeStep.tsx` and `CompletionStep.tsx`
read these keys today, so no component changes.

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

- O1: a script loads each locale file and asserts the four keys equal the
  table's new values; `grep -rn "amazing software\|handle the implementation\|Generate code and build" apps/frontend-web/src/shared/i18n/locales` → no output.
- O2: `git diff --stat` lists only the three locale files and the artifacts;
  `npm run typecheck`, `npm run lint` and `npm test` in apps/frontend-web pass.

