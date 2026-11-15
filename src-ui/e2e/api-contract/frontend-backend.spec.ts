/**
 * Lab 7, Activity 1.1 - REAL frontend and REAL backend.
 *
 * A real Chromium drives the real Angular application (ng serve, e2e
 * configuration), which talks over HTTP to a real Django instance started with
 * e2e/backend.py (disposable SQLite database, seeded data). Nothing in this
 * file mocks the API. Every assertion is made on the response that the browser
 * actually received.
 *
 * Out of scope here (see docs): the upload endpoint. e2e/backend.py runs Celery
 * eagerly, so an upload executes the OCR pipeline in-process and needs the
 * system OCR toolchain (unpaper, tesseract, ghostscript). Upload is covered by
 * the HTTP tier (src/documents/tests/test_api_frontend_backend_contract.py)
 * and the simulated Angular tier (upload-documents.http-status.spec.ts).
 *
 * Run: see src-ui/playwright.integration.config.ts
 */
import { APIResponse, Page, Response, expect, test } from '@playwright/test'

const BACKEND = 'http://localhost:8001'
const API_VERSION_HEADER = { Accept: 'application/json; version=10' }

type FieldSpec = Record<
  string,
  'number' | 'string' | 'boolean' | 'array' | 'object'
>

/** Field presence and JSON type check, with null accepted for nullable fields. */
function expectShape(
  body: Record<string, unknown>,
  required: FieldSpec,
  nullable: string[] = []
) {
  for (const [field, type] of Object.entries(required)) {
    expect(body, `missing field "${field}"`).toHaveProperty(field)
    const value = body[field]
    if (value === null && nullable.includes(field)) continue
    const actual = Array.isArray(value) ? 'array' : typeof value
    expect(actual, `field "${field}" has type ${actual}`).toBe(type)
  }
}

const DOCUMENT_FIELDS: FieldSpec = {
  id: 'number',
  title: 'string',
  content: 'string',
  tags: 'array',
  created: 'string',
  added: 'string',
  modified: 'string',
  mime_type: 'string',
  original_file_name: 'string',
}

function logExchange(
  id: string,
  method: string,
  response: Response | APIResponse
) {
  const path = new URL(response.url()).pathname
  // Plain log line, captured as execution evidence.
  console.log(`[${id}] ${method} ${path} -> ${response.status()}`)
}

function isApi(response: Response, method: string, pattern: RegExp) {
  return response.request().method() === method && pattern.test(response.url())
}

async function waitForApi(page: Page, method: string, pattern: RegExp) {
  return page.waitForResponse((r) => isApi(r, method, pattern))
}

test('E2E-01 document list: UI request is answered 200 with documents', async ({
  page,
}) => {
  const listResponse = waitForApi(page, 'GET', /\/api\/documents\/\?/)
  await page.goto('/documents')
  const response = await listResponse
  logExchange('E2E-01', 'GET', response)

  expect(response.status()).toBe(200)
  expect(response.headers()['content-type']).toContain('application/json')
  const body = await response.json()
  expect(typeof body.count).toBe('number')
  expect(body.count).toBe(61)
  expect(Array.isArray(body.results)).toBe(true)
  expectShape(body.results[0], DOCUMENT_FIELDS, ['original_file_name'])
  await expect(page.locator('pngx-document-list')).toHaveText(/61 documents/)
})

test('E2E-02 document detail: UI request is answered 200 with the document', async ({
  page,
}) => {
  const detailResponse = waitForApi(page, 'GET', /\/api\/documents\/1\/\?/)
  await page.goto('/documents/1/details')
  const response = await detailResponse
  logExchange('E2E-02', 'GET', response)

  expect(response.status()).toBe(200)
  const body = await response.json()
  expect(body.id).toBe(1)
  expectShape(body, DOCUMENT_FIELDS, ['original_file_name'])
})

test('E2E-03 unknown document: backend answers 404 with a detail message', async ({
  page,
}) => {
  const missingResponse = waitForApi(
    page,
    'GET',
    /\/api\/documents\/999999\/(\?|$)/
  )
  await page.goto('/documents/999999/details')
  const response = await missingResponse
  logExchange('E2E-03', 'GET', response)

  expect(response.status()).toBe(404)
  const body = await response.json()
  expect(Object.keys(body)).toEqual(['detail'])
  expect(typeof body.detail).toBe('string')
})

test('E2E-04 anonymous API call is answered 401, UI origin is auto-authenticated (DEBUG only)', async ({
  request,
}) => {
  const anonymous = await request.get(`${BACKEND}/api/documents/`, {
    headers: API_VERSION_HEADER,
  })
  logExchange('E2E-04a', 'GET', anonymous)
  expect(anonymous.status()).toBe(401)
  expect(anonymous.headers()['www-authenticate']).toBe('Token')
  expect(await anonymous.json()).toEqual({
    detail: 'Authentication credentials were not provided.',
  })

  // AngularApiAuthenticationOverride authenticates requests whose Referer is the
  // Angular dev server, but only while DEBUG is on. This is why the UI works here.
  const fromDevServer = await request.get(`${BACKEND}/api/documents/`, {
    headers: { ...API_VERSION_HEADER, Referer: 'http://localhost:4200/' },
  })
  logExchange('E2E-04b', 'GET', fromDevServer)
  expect(fromDevServer.status()).toBe(200)
})

test('E2E-05 tag created from the UI (201) and deleted from the UI (204)', async ({
  page,
}) => {
  const tagName = `lab7-e2e-${Date.now()}`
  await page.goto('/attributes/tags')

  await page.getByRole('button', { name: 'Create' }).click()
  await page
    .locator('pngx-tag-edit-dialog')
    .getByRole('textbox')
    .first()
    .fill(tagName)
  const created = waitForApi(page, 'POST', /\/api\/tags\/$/)
  await page.getByRole('button', { name: 'Save' }).click()
  const createResponse = await created
  logExchange('E2E-05a', 'POST', createResponse)

  // Remove the tag through the API if any later step fails, so a failed run
  // does not leave data behind in the disposable instance.
  const tag = await createResponse.json()
  let deletedFromUi = false
  try {
    expect(createResponse.status()).toBe(201)
    expectShape(tag, { id: 'number', name: 'string', slug: 'string' })
    expect(tag.name).toBe(tagName)

    const row = page.getByRole('row').filter({ hasText: tagName })
    await expect(row).toBeVisible()
    await row.getByRole('button', { name: 'Delete' }).click()
    const deleted = waitForApi(
      page,
      'DELETE',
      new RegExp(`/api/tags/${tag.id}/$`)
    )
    await page
      .getByRole('dialog')
      .getByRole('button', { name: 'Delete' })
      .click()
    const deleteResponse = await deleted
    logExchange('E2E-05b', 'DELETE', deleteResponse)

    expect(deleteResponse.status()).toBe(204)
    expect(await deleteResponse.body()).toHaveLength(0)
    deletedFromUi = true
  } finally {
    if (!deletedFromUi) {
      await page.request.delete(`${BACKEND}/api/tags/${tag.id}/`, {
        headers: { ...API_VERSION_HEADER, Referer: 'http://localhost:4200/' },
      })
    }
  }
})
