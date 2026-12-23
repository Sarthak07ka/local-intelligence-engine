import { expect, test } from '@playwright/test'

test('runs a Docker repair, reviews evidence and approves a patch', async ({page}) => {
  await page.goto('/')
  await page.getByRole('button', {name: 'Command Centre'}).click()
  await page.getByRole('textbox', {name: 'Goal'}).fill('Repair calculator addition')
  await page.getByRole('button', {name: 'Start repair'}).click()
  await expect(page.getByRole('button', {name: 'Approve export'})).toBeVisible({timeout: 20_000})
  await expect(page.locator('pre.diff')).toContainText('+    return a + b')
  await expect(page.locator('pre').first()).toContainText('Ran 2 tests')
  await page.getByRole('button', {name: 'Approve export'}).click()
  await expect(page.getByText('Exported to')).toBeVisible()
  await page.getByRole('button', {name: 'Code Intelligence'}).click()
  await page.getByRole('textbox', {name: 'Symbol or keyword'}).fill('add')
  await page.getByRole('button', {name: 'Search', exact: true}).click()
  await expect(page.getByText('return a - b')).toBeVisible()
})

test('uses memory and research library at a narrow viewport', async ({page}) => {
  await page.setViewportSize({width: 390, height: 844})
  await page.goto('/')
  await page.getByRole('button', {name: 'Memory', exact: true}).click()
  await page.getByRole('textbox', {name: 'Project'}).fill('calculator')
  await page.getByRole('button', {name: 'Open project'}).click()
  await page.getByRole('textbox', {name: 'Note'}).fill('Check negative input')
  await page.getByRole('textbox', {name: 'Provenance'}).fill('Browser acceptance test')
  await page.getByRole('button', {name: 'Add note'}).click()
  await expect(page.getByText('Check negative input', {exact: true})).toBeVisible()
  await page.getByRole('button', {name: 'Delete'}).click()
  await expect(page.getByText('No notes in this project.')).toBeVisible()
  await page.getByRole('button', {name: 'Research Studio'}).click()
  await page.getByRole('textbox', {name: 'Project'}).fill('calculator')
  await page.getByRole('button', {name: 'Open project'}).click()
  await page.getByRole('button', {name: 'View cited report'}).click()
  await expect(page.locator('pre')).toContainText('Research Evidence Report')
  expect(await page.evaluate(() => document.documentElement.scrollWidth)).toBeLessThanOrEqual(390)
})

test('takes a repository URL and plain-language goal without requiring keywords', async ({page}) => {
  const jobId = 'a'.repeat(32)
  const result = {
    purpose: 'A small calculator.',
    approach: 'Add the operands and keep the API surface in calculator.py.',
    findings: [{observation: 'Subtracts the operands.', action: 'Use addition.', path: 'calculator.py', start: 1}],
    verification: ['Run the addition test.'],
    patch: '',
    omitted_edits: 0,
    files_discovered: 3,
    files_mapped: 3,
    files_seen: 4,
    files_studied: 2,
    files_read: 2,
    files_skipped: 3,
    files_map_skipped: 1,
    module_count: 2,
    modules: [
      {id: '.', file_count: 1, files: ['README.md'], summary: 'Root documentation explains the calculator.', key_files: ['README.md'], cached: true, input_tokens: 0, output_tokens: 0},
      {id: 'app', file_count: 2, files: ['calculator.py', 'test_calculator.py'], summary: 'Calculator logic and unittest coverage.', key_files: ['calculator.py'], cached: false, input_tokens: 120, output_tokens: 30},
    ],
    read_files: [
      {path: 'calculator.py', module: 'app', lines: 12, bytes: 240, reason: 'Chosen from the module summary for the addition bug.'},
      {path: 'README.md', module: '.', lines: 4, bytes: 80, reason: 'Added from module-summary ranking to reach the minimum full-read set.'},
    ],
    skipped_files: [
      {path: '.env', reason: 'hidden or environment file'},
      {path: 'test_calculator.py', reason: 'Not selected: lower summary-based relevance to this goal'},
      {path: 'requirements.txt', reason: 'Not selected: lower summary-based relevance to this goal'},
    ],
    excluded_directories: [{path: '.git', reason: 'hidden directory'}, {path: '__pycache__', reason: 'excluded directory (__pycache__)'}],
    selection_method: 'local_model',
    input_tokens: 520,
    output_tokens: 90,
    model_calls: 4,
    cached_modules: 1,
    cache_misses: 1,
    elapsed_seconds: 1.8,
  }
  let polls = 0
  await page.route('**/api/v1/study/jobs**', async route => {
    const url = new URL(route.request().url())
    if (route.request().method() === 'POST') {
      expect(url.pathname).toBe('/api/v1/study/jobs')
      expect(route.request().postDataJSON()).toEqual({
        repository: 'https://github.com/example/calculator',
        goal: 'Explain the app and propose a fix for addition.',
      })
      await route.fulfill({status: 202, json: {id: jobId, state: 'running'}})
      return
    }
    expect(url.pathname).toBe(`/api/v1/study/jobs/${jobId}`)
    polls += 1
    if (polls <= 2) {
      await route.fulfill({json: {
        id: jobId,
        state: 'running',
        progress: {stage: 'summarizing', message: 'Summarized 1 of 2 modules.', done: 1, total: 2},
        result: null,
        error: null,
        created_at: '2026-01-01T00:00:00+00:00',
      }})
      return
    }
    await route.fulfill({json: {
      id: jobId,
      state: 'complete',
      progress: {stage: 'complete', message: 'Study complete'},
      result,
      error: null,
      created_at: '2026-01-01T00:00:00+00:00',
    }})
  })
  await page.goto('/')
  await page.getByRole('textbox', {name: 'GitHub link or workspace path'}).fill('https://github.com/example/calculator')
  await page.getByRole('textbox', {name: 'What should it do?'}).fill('Explain the app and propose a fix for addition.')
  await page.getByRole('button', {name: 'Run study'}).click()
  await expect(page.getByRole('status')).toContainText('Summarized 1 of 2 modules.')
  await expect(page.getByText('A small calculator.')).toBeVisible()
  await expect(page.getByText('calculator.py:1')).toBeVisible()
  await expect(page.getByRole('heading', {name: 'Repository map'})).toBeVisible()
  await expect(page.locator('.badge[data-kind=cached]')).toHaveText('Cached')
  await expect(page.locator('.badge[data-kind=new]')).toHaveText('New')
  const modules = page.locator('.module-list')
  await expect(modules).toContainText('Root documentation explains the calculator.')
  await expect(modules).toContainText('Calculator logic and unittest coverage.')
  const readTable = page.locator('.read-table')
  await expect(readTable).toContainText('calculator.py')
  await expect(readTable).toContainText('Chosen from the module summary for the addition bug.')
  const skipped = page.locator('.skip-groups')
  await expect(skipped).toContainText('hidden or environment file')
  await expect(skipped).toContainText('.env')
  await expect(skipped).toContainText('test_calculator.py')
  await expect(skipped).toContainText('requirements.txt')
  await expect(page.getByRole('heading', {name: 'Excluded directories'})).toBeVisible()
  await expect(page.getByText('Static study. Tests were not run.')).toBeVisible()
  await expect(page.getByText(/Local model tokens: 520 in, 90 out across 4 calls/)).toBeVisible()
  await page.setViewportSize({width: 390, height: 844})
  expect(await page.evaluate(() => document.documentElement.scrollWidth)).toBeLessThanOrEqual(390)
})
