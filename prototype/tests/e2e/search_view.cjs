/* Render genuine Search HTTP observations; this is not a document search client. */
const fs = require('node:fs')
const path = require('node:path')
const assert = require('node:assert/strict')
const { performance } = require('node:perf_hooks')

async function main() {
	const [reportPath, outputPath] = process.argv.slice(2)
	if (!reportPath || !outputPath) throw new Error('REPORT_AND_OUTPUT_REQUIRED')
	const report = JSON.parse(fs.readFileSync(reportPath, 'utf8'))
	assert.equal(report.engine.cluster_name, 'lab08-search')
	assert.ok(report.operational_unchanged)
	assert.equal(
		report.records.filter((row) => row.result === 'passed').length,
		7
	)
	const output = path.resolve(outputPath)
	if (fs.existsSync(output)) throw new Error('USE_FRESH_OUTPUT')
	fs.mkdirSync(output, { recursive: true })
	const started = performance.now()
	const timestamp = new Date().toISOString()
	const escape = (value) =>
		String(value ?? 'Not available').replace(
			/[&<>"']/g,
			(character) =>
				({
					'&': '&amp;',
					'<': '&lt;',
					'>': '&gt;',
					'"': '&quot;',
					"'": '&#39;',
				})[character]
		)
	const rows = report.records
		.map(
			(
				row
			) => `<tr><td>${escape(row.test)}</td><td>${escape(row.http_status)}</td>
    <td>${escape(row.result)}</td><td>${row.response_seconds == null ? 'Not measured' : (row.response_seconds * 1000).toFixed(3)}</td>
    <td>${escape(row.error_category || 'None')}</td></tr>`
		)
		.join('')
	const html = `<!doctype html><html lang="en"><meta charset="utf-8"><title>Lab 8 Search HTTP evidence</title>
    <style>body{font:16px system-ui;margin:40px;color:#183042;background:#f5f8fb}main{background:white;padding:28px;border:1px solid #ccd9e2;border-radius:10px}
    h1{margin-top:0}table{border-collapse:collapse;width:100%;font-size:14px}td,th{padding:12px;text-align:left;border-bottom:1px solid #dbe4eb}
    .note{padding:16px;background:#fff4cf;border-left:4px solid #c98b00}small{color:#486272}</style><main>
    <h1>Lab 8 — Search HTTP diagnostics</h1><p>Real Search Service host → isolated Elasticsearch ${escape(report.engine.version)}</p>
    <p class="note">Recorded HTTP evidence. Indexing and query endpoints are not implemented.
    This view displays diagnostic outcomes, not document search results or production frontend integration.</p>
    <table><thead><tr><th>Scenario</th><th>HTTP</th><th>Outcome</th><th>Response (ms)</th><th>Safe category</th></tr></thead><tbody>${rows}</tbody></table>
    <p>Index writes: ${escape(report.index_writes)}. Operational containers unchanged: ${escape(report.operational_unchanged)}.</p>
    <small>Execution report: ${escape(report.timestamp)}</small></main></html>`
	const { chromium } = require(
		process.env.LAB8_PLAYWRIGHT_MODULE || '@playwright/test'
	)
	const browser = await chromium.launch({ headless: true })
	try {
		const page = await browser.newPage({
			viewport: { width: 1450, height: 950 },
		})
		await page.setContent(html)
		assert.equal(await page.locator('tbody tr').count(), report.records.length)
		assert.ok(
			await page
				.getByText('search-http-real-engine-readiness', { exact: true })
				.isVisible()
		)
		await page.screenshot({
			path: path.join(output, 'search-http-diagnostics.png'),
			fullPage: true,
		})
		const result = {
			test: 'search-http-diagnostic-visualization',
			timestamp,
			result: 'passed',
			duration_seconds: Number(
				((performance.now() - started) / 1000).toFixed(3)
			),
			scope:
				'rendering recorded HTTP evidence; no document query or live frontend integration',
			source_report: reportPath,
		}
		fs.writeFileSync(
			path.join(output, 'search-view.json'),
			JSON.stringify(result, null, 2) + '\n'
		)
		console.log(JSON.stringify(result))
	} finally {
		await browser.close()
	}
}
main().catch((error) => {
	console.error(
		JSON.stringify({ result: 'failed', error_category: error.name })
	)
	process.exitCode = 1
})
