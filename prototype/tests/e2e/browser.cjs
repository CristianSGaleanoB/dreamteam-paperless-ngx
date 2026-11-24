/* Read-only browser scenarios. Uses the existing Playwright package and fixtures. */
const fs = require('node:fs')
const path = require('node:path')
const assert = require('node:assert/strict')
const { performance } = require('node:perf_hooks')

async function main() {
	const output = path.resolve(
		process.env.LAB8_OUTPUT || '/tmp/lab08-browser-evidence'
	)
	if (fs.existsSync(path.join(output, 'browser.json')))
		throw new Error('OUTPUT_ALREADY_EXISTS')
	fs.mkdirSync(output, { recursive: true })
	const { chromium } = require(
		process.env.LAB8_PLAYWRIGHT_MODULE || '@playwright/test'
	)
	const base = process.env.LAB8_BASE_URL || 'http://127.0.0.1:18081'
	const disposable = process.env.LAB8_DISPOSABLE === 'true'
	const searchTerm = disposable ? 'test' : process.env.LAB8_SEARCH_TERM
	if (
		!disposable &&
		(!searchTerm || process.env.LAB8_SYNTHETIC_DOCUMENT !== 'true')
	)
		throw new Error('AUTHORIZED_SYNTHETIC_SCOPE_REQUIRED')
	const documentId = process.env.LAB8_DOCUMENT_ID || (disposable ? '1' : '')
	if (!documentId || !/^\d+$/.test(documentId))
		throw new Error('AUTHORIZED_DOCUMENT_REQUIRED')
	let credentials
	if (disposable)
		credentials = { username: 'playwright', password: 'playwright' }
	else if (process.env.LAB8_AUTH_FILE)
		credentials = JSON.parse(
			fs.readFileSync(process.env.LAB8_AUTH_FILE, 'utf8')
		)
	else throw new Error('AUTHORIZED_CREDENTIALS_REQUIRED')
	const browser = await chromium.launch({ headless: true })
	const context = await browser.newContext({
		viewport: { width: 1440, height: 1000 },
	})
	const page = await context.newPage()
	page.setDefaultTimeout(30000)
	const records = []
	const http = []
	const requests = new WeakMap()
	page.on('request', (request) => requests.set(request, performance.now()))
	page.on('response', (response) => {
		const url = new URL(response.url())
		if (!url.pathname.startsWith('/api/')) return
		// Paths only: query strings, headers, payloads and bodies are excluded.
		http.push({
			stage: 'browser-http',
			method: response.request().method(),
			path: url.pathname,
			status: response.status(),
			response_headers_seconds: Number(
				(
					(performance.now() - requests.get(response.request())) /
					1000
				).toFixed(4)
			),
		})
	})
	async function scenario(name, callback) {
		const start = performance.now()
		const record = {
			test: name,
			timestamp: new Date().toISOString(),
			component: 'Angular/Django',
			environment: disposable
				? 'disposable SQLite; eager Celery; legacy search'
				: 'authorized real stack',
		}
		try {
			await callback()
			record.result = 'passed'
		} catch (error) {
			record.result = 'failed'
			record.error_category = error.name
			record.safe_code = (error.message.match(
				/net::[A-Z_]+|Timeout \d+ms exceeded/
			) || ['BROWSER_ASSERTION'])[0]
			await page
				.screenshot({ path: path.join(output, `failure-${name}.png`) })
				.catch(() => {})
		}
		record.duration_seconds = Number(
			((performance.now() - start) / 1000).toFixed(3)
		)
		records.push(record)
		fs.writeFileSync(
			path.join(output, 'browser.json'),
			JSON.stringify({ records, http }, null, 2) + '\n'
		)
		console.log(JSON.stringify(record))
		return record.result === 'passed'
	}
	try {
		const login = await scenario('browser-session-login', async () => {
			const deadline = performance.now() + 30000
			while (true) {
				try {
					const response = await context.request.get(
						base + '/accounts/login/',
						{ timeout: 2000 }
					)
					if (response.status() === 200) break
				} catch {}
				if (performance.now() >= deadline)
					throw new Error('BACKEND_READINESS_DEADLINE')
				await new Promise((resolve) => setTimeout(resolve, 250))
			}
			await page.goto(base + '/accounts/login/')
			await page.locator('input[name="login"]').fill(credentials.username)
			await page.locator('input[name="password"]').fill(credentials.password)
			await page.locator('button[type="submit"]').click()
			await page.waitForURL(
				(url) => !url.pathname.includes('/accounts/login'),
				{ timeout: 30000 }
			)
			await page.locator('pngx-root').waitFor()
		})
		if (!login) return
		await scenario('browser-document-list-and-legacy-search', async () => {
			await page.goto(
				base + '/documents?query=' + encodeURIComponent(searchTerm)
			)
			await page.locator('pngx-document-list').waitFor()
			const response = await context.request.get(
				base + '/api/documents/?query=' + encodeURIComponent(searchTerm)
			)
			assert.equal(response.status(), 200)
			const body = await response.json()
			assert.ok(body.count > 0)
			await page.waitForFunction(
				(count) =>
					document
						.querySelector('pngx-document-list')
						?.textContent.includes(`${count} documents`),
				body.count
			)
			await page.screenshot({
				path: path.join(output, '01-document-list.png'),
			})
		})
		await scenario('browser-document-detail-and-content', async () => {
			const responsePromise = page.waitForResponse(
				(response) =>
					new URL(response.url()).pathname ===
						`/api/documents/${documentId}/` && response.status() === 200
			)
			responsePromise.catch(() => {})
			await page
				.locator(
					`pngx-document-list a[href="/documents/${documentId}"]:visible`
				)
				.first()
				.click()
			const response = await responsePromise
			const document = await response.json()
			assert.equal(document.id, Number(documentId))
			assert.ok(
				typeof document.content === 'string' && document.content.length > 0
			)
			await page.locator('pngx-document-detail').waitFor()
			await page.getByRole('tab', { name: 'Content', exact: true }).click()
			assert.equal(
				await page
					.getByRole('tab', { name: 'Content', exact: true })
					.getAttribute('aria-selected'),
				'true'
			)
			await page.locator('textarea#content').waitFor({ state: 'visible' })
			assert.equal(
				await page.locator('textarea#content').inputValue(),
				document.content
			)
			await page.screenshot({
				path: path.join(output, '02-document-detail.png'),
			})
		})
		await scenario('browser-document-preview', async () => {
			const started = performance.now()
			const previewResponse = await context.request.get(
				base + `/api/documents/${documentId}/preview/`
			)
			assert.equal(previewResponse.status(), 200)
			http.push({
				stage: 'preview-api',
				method: 'GET',
				path: `/api/documents/${documentId}/preview/`,
				status: previewResponse.status(),
				response_body_seconds: Number(
					((performance.now() - started) / 1000).toFixed(4)
				),
			})
			await page.setViewportSize({ width: 400, height: 1000 })
			await page.getByRole('tab', { name: 'Preview', exact: true }).click()
			await page.locator('pngx-pdf-viewer:visible').first().waitFor()
			await page
				.locator('pngx-pdf-viewer:visible canvas')
				.first()
				.waitFor({ state: 'visible', timeout: 30000 })
			await page.screenshot({
				path: path.join(output, '03-document-preview.png'),
			})
		})
	} finally {
		await context.close()
		await browser.close()
		if (
			!records.length ||
			records.some((record) => record.result === 'failed')
		)
			process.exitCode = 1
	}
}
main().catch((error) => {
	console.error(
		JSON.stringify({ result: 'failed', error_category: error.name })
	)
	process.exitCode = 1
})
