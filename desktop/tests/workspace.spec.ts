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
  await page.route('**/api/v1/study', async route => {
    expect(route.request().postDataJSON()).toEqual({
      repository: 'https://github.com/example/calculator',
      goal: 'Explain the app and propose a fix for addition.',
    })
    await route.fulfill({json: {
      purpose: 'A small calculator.',
      approach: 'Add the operands.',
      findings: [{observation: 'Subtracts the operands.', action: 'Use addition.', path: 'calculator.py', start: 1}],
      verification: ['Run the addition test.'],
      patch: '',
      omitted_edits: 0,
      files_discovered: 2,
      files_studied: 2,
      input_tokens: 100,
      output_tokens: 20,
    }})
  })
  await page.goto('/')
  await page.getByRole('textbox', {name: 'GitHub link or workspace path'}).fill('https://github.com/example/calculator')
  await page.getByRole('textbox', {name: 'What should it do?'}).fill('Explain the app and propose a fix for addition.')
  await page.getByRole('button', {name: 'Run study'}).click()
  await expect(page.getByText('A small calculator.')).toBeVisible()
  await expect(page.getByText('calculator.py:1')).toBeVisible()
})
