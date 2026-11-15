import { defineConfig } from '@playwright/test'
import baseConfig from './playwright.config'

/**
 * Lab 7 integration run: same disposable backend and Angular dev server as the
 * regular e2e suite, but only the API contract specs, one worker, and reuse of
 * an already running backend (useful when the backend runs in WSL/Docker, where
 * `npm run e2e:backend` cannot use the repository virtualenv).
 *
 *   npx playwright test --config playwright.integration.config.ts
 */
export default defineConfig({
  ...baseConfig,
  testDir: './e2e/api-contract',
  fullyParallel: false,
  workers: 1,
  reporter: [['list']],
  use: { ...baseConfig.use, screenshot: 'on' },
  webServer: (baseConfig.webServer as Array<Record<string, unknown>>).map(
    (server) => ({ ...server, reuseExistingServer: true })
  ) as typeof baseConfig.webServer,
})
