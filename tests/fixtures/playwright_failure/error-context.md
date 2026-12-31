# Instructions

- Following Playwright test failed.
- Explain why, be concise, respect Playwright best practices.
- Provide a snippet of code with the fix, if possible.

# Test info

- Name: a.spec.js >> pause is offered
- Location: tests/a.spec.js:2:1

# Error details

```
Error: expect(locator).toBeVisible() failed

Locator: getByText('Broken').last().getByRole('button', { name: 'Pause' })
Expected: visible
Timeout: 800ms
Error: element(s) not found

Call log:
  - Expect "toBeVisible" with timeout 800ms
  - waiting for getByText('Broken').last().getByRole('button', { name: 'Pause' })

```

```yaml
- heading "Monitors" [level=1]
- table:
  - rowgroup:
    - row "Broken Pause":
      - cell "Broken"
      - cell "Pause":
        - button "Pause"
- list:
  - listitem: Broken went down
```

# Test source

```ts
  1 | const { test, expect } = require('@playwright/test');
  2 | test('pause is offered', async ({ page }) => {
  3 |   await page.goto('file://' + process.cwd() + '/page.html');
> 4 |   await expect(page.getByText('Broken').last().getByRole('button', { name: 'Pause' })).toBeVisible({ timeout: 800 });
    |                                                                                        ^ Error: expect(locator).toBeVisible() failed
  5 | });
  6 | 
```