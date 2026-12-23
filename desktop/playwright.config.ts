import { defineConfig } from '@playwright/test'
import { mkdtempSync } from 'node:fs'
import { tmpdir } from 'node:os'
import { join } from 'node:path'

const state = mkdtempSync(join(tmpdir(), 'lie-browser-'))

export default defineConfig({
  testDir: './tests',
  workers: 1,
  use: {baseURL: 'http://127.0.0.1:8350'},
  webServer: {
    command: `lie --state "${state}" serve ../fixtures/calculator --ui dist --port 8350`,
    url: 'http://127.0.0.1:8350/api/v1/config',
    timeout: 15000,
  },
})
