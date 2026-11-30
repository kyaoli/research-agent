import { defineConfig } from '@playwright/test'

export default defineConfig({
  testDir: './tests',
  timeout: 180_000,
  workers: 1,
  outputDir: process.env.STAGE3_FIXTURES || process.env.STAGE3_URL ? '../../artifacts/stage3/browser-tests'
    : process.env.STAGE2B_FIXTURES || process.env.STAGE2B_URL ? '../../artifacts/stage2b/browser-tests'
    : process.env.STAGE2A_URL ? '../../artifacts/stage2a/browser-tests' : '../../artifacts/stage1/browser-tests',
  use: {
    storageState: process.env.RESEARCH_TEST_STORAGE_STATE,
    baseURL: process.env.STAGE3_URL || process.env.STAGE2B_URL || process.env.STAGE2A_URL || process.env.STAGE1_URL,
    channel: process.env.STAGE1_BROWSER_CHANNEL || 'chrome',
    headless: process.env.STAGE1_HEADED !== '1',
    launchOptions: { args: ['--no-proxy-server'] },
    viewport: { width: 1440, height: 900 },
  },
})
