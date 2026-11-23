/* Actual compiled Angular modal; only the disposable settings response is varied. */
const fs = require('node:fs')
const path = require('node:path')
const assert = require('node:assert/strict')

async function main() {
  const base = process.env.LAB8_BASE_URL || 'http://127.0.0.1:18084'
  const url = new URL(base)
  assert.equal(url.hostname, '127.0.0.1')
  assert.equal(process.env.LAB8_DISPOSABLE, 'true')
  const out = path.resolve(process.env.LAB8_OUTPUT)
  fs.mkdirSync(out, { recursive: true })
  assert.ok(!fs.existsSync(path.join(out, 'frontend.json')))
  const { chromium } = require(process.env.LAB8_PLAYWRIGHT_MODULE || '@playwright/test')
  const browser = await chromium.launch({ headless: true })
  const records = []
  const stages = [
    ['unconfigured', false, 'workflow_only', false],
    ['configured-always', true, 'always', false],
    ['configured-selective', true, 'workflow_only', true],
    ['restored-unconfigured', false, 'workflow_only', false],
  ]
  try {
    for (const [name, configured, mode, visible] of stages) {
      const context = await browser.newContext({ viewport: { width: 1440, height: 1000 } })
      const page = await context.newPage()
      let injected = 0
      let writes = 0
      await page.route('**/api/**', async route => {
        const request = route.request()
        if (request.method() !== 'GET') {
          writes++
          return route.abort()
        }
        if (new URL(request.url()).pathname === '/api/ui_settings/') {
          const response = await route.fetch()
          const body = await response.json()
          body.settings.remote_ocr = { configured, mode }
          injected++
          return route.fulfill({ response, json: body })
        }
        return route.continue()
      })
      const record = { stage: name, configured, mode, expected_checkbox: visible,
        settings_source: 'laboratory interception of disposable GET /api/ui_settings/',
        timestamp: new Date().toISOString() }
      try {
        await page.goto(base + '/accounts/login/')
        await page.locator('input[name="login"]').fill('playwright')
        await page.locator('input[name="password"]').fill('playwright')
        await page.locator('button[type="submit"]').click()
        await page.waitForURL(u => !u.pathname.includes('/accounts/login'))
        await page.locator('pngx-root').waitFor()
        await page.goto(base + '/documents?query=test')
        await page.locator('pngx-document-list a[href="/documents/1"]:visible').first().click()
        await page.locator('pngx-document-detail').waitFor()
        await page.waitForFunction(() =>
          document.querySelector('pngx-document-detail')?.textContent.includes('test document 1'))
        await page.locator('#actionsDropdown').click()
        await page.getByRole('button', { name: 'Reprocess', exact: true }).click()
        const modal = page.locator('ngb-modal-window')
        await modal.waitFor()
        await page.waitForFunction(() => {
          const modal = document.querySelector('ngb-modal-window')
          return modal && getComputedStyle(modal).opacity === '1'
        })
        assert.ok(injected > 0)
        assert.equal(await modal.locator('#reprocessRemoteOcr').count(), visible ? 1 : 0)
        if (visible) {
          const checkbox = modal.locator('#reprocessRemoteOcr')
          assert.equal(await checkbox.isChecked(), false)
          await checkbox.check()
          assert.equal(await checkbox.isChecked(), true)
        }
        await page.screenshot({ path: path.join(out, name + '.png'), animations: 'disabled' })
        await modal.getByRole('button', { name: 'Close', exact: true }).click()
        assert.equal(writes, 0)
        record.result = 'passed'
        record.api_write_attempts = writes
      } catch (error) {
        record.result = 'failed'
        record.error_category = error.name
        await page.screenshot({ path: path.join(out, name + '-failure.png') }).catch(() => {})
        process.exitCode = 1
      } finally {
        records.push(record)
        await context.close()
        console.log(JSON.stringify(record))
      }
    }
  } finally {
    await browser.close()
    fs.writeFileSync(path.join(out, 'frontend.json'), JSON.stringify({
      scope: 'real compiled Angular; synthetic settings; no configured cloud engine; no OCR submission',
      dotnet_service_selector_in_frontend: false, records,
    }, null, 2) + '\n')
  }
}
main().catch(error => { console.error(JSON.stringify({ result: 'failed', error_category: error.name })); process.exitCode = 1 })
