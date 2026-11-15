/**
 * Lab 7, Activity 1.1 - Angular tier (SIMULATED backend).
 *
 * These tests feed UploadDocumentsService with HTTP responses that have the
 * exact status code, content type and body shape that the real backend was
 * observed to return for POST /api/documents/post_document/ (see
 * src/documents/tests/test_api_frontend_backend_contract.py, cases FB-04, FB-08,
 * FB-09 and FB-11, which verify those shapes against the real Django stack).
 *
 * HttpTestingController does not open a socket, so this file alone does NOT
 * prove communication with a real backend. It proves how the Angular client
 * reacts to each documented status code.
 */
import {
  HttpEventType,
  provideHttpClient,
  withInterceptorsFromDi,
} from '@angular/common/http'
import {
  HttpTestingController,
  provideHttpClientTesting,
} from '@angular/common/http/testing'
import { TestBed } from '@angular/core/testing'
import { environment } from 'src/environments/environment'
import { UploadDocumentsService } from './upload-documents.service'
import {
  FileStatusPhase,
  WebsocketStatusService,
} from './websocket-status.service'

const UPLOAD_URL = `${environment.apiBaseUrl}documents/post_document/`
const TASK_ID = '0b1c5f04-7c4e-4d34-9a4c-3a8f4a1f2b10'

describe('UploadDocumentsService HTTP status handling (simulated backend)', () => {
  let httpTestingController: HttpTestingController
  let uploadDocumentsService: UploadDocumentsService
  let websocketStatusService: WebsocketStatusService

  const file = () =>
    new File([new Blob(['testing'], { type: 'application/pdf' })], 'file.pdf')

  beforeEach(() => {
    TestBed.configureTestingModule({
      providers: [
        UploadDocumentsService,
        WebsocketStatusService,
        provideHttpClient(withInterceptorsFromDi()),
        provideHttpClientTesting(),
      ],
    })
    httpTestingController = TestBed.inject(HttpTestingController)
    uploadDocumentsService = TestBed.inject(UploadDocumentsService)
    websocketStatusService = TestBed.inject(WebsocketStatusService)
  })

  afterEach(() => {
    httpTestingController.verify()
  })

  it('sends a multipart POST with the document and from_webui fields', () => {
    uploadDocumentsService.uploadFile(file())
    const req = httpTestingController.expectOne(UPLOAD_URL)

    expect(req.request.method).toEqual('POST')
    const body = req.request.body as FormData
    expect(body.get('from_webui')).toEqual('true')
    expect((body.get('document') as File).name).toEqual('file.pdf')
    req.flush(TASK_ID)
  })

  it('200: stores the bare string body as the task id (upload answers 200, not 201)', () => {
    uploadDocumentsService.uploadFile(file())
    // HttpClient hands the already parsed JSON value to the service: the wire
    // body is `"<uuid>"` and the service receives the string <uuid>.
    httpTestingController
      .expectOne(UPLOAD_URL)
      .flush(TASK_ID, { status: 200, statusText: 'OK' })

    const [status] = websocketStatusService.getConsumerStatus()
    expect(status.taskId).toEqual(TASK_ID)
    expect(status.phase).not.toEqual(FileStatusPhase.FAILED)
  })

  it('200: also accepts an object body carrying task_id', () => {
    uploadDocumentsService.uploadFile(file())
    httpTestingController
      .expectOne(UPLOAD_URL)
      .flush({ task_id: TASK_ID }, { status: 200, statusText: 'OK' })

    expect(websocketStatusService.getConsumerStatus()[0].taskId).toEqual(
      TASK_ID
    )
  })

  it('reports upload progress events before the final response', () => {
    uploadDocumentsService.uploadFile(file())
    const req = httpTestingController.expectOne(UPLOAD_URL)
    req.event({ type: HttpEventType.UploadProgress, loaded: 50, total: 100 })

    expect(
      websocketStatusService.getConsumerStatus(FileStatusPhase.UPLOADING)
    ).toHaveLength(1)
    req.flush(TASK_ID)
  })

  it('400: surfaces the field errors returned for the document field', () => {
    uploadDocumentsService.uploadFile(file())
    httpTestingController.expectOne(UPLOAD_URL).flush(
      { document: ['No file was submitted.'] },
      {
        status: 400,
        statusText: 'Bad Request',
      }
    )

    const [status] = websocketStatusService.getConsumerStatus(
      FileStatusPhase.FAILED
    )
    expect(status.message).toEqual(['No file was submitted.'])
  })

  it.each([
    [
      401,
      'Unauthorized',
      { detail: 'Authentication credentials were not provided.' },
    ],
    [403, 'Forbidden', 'Insufficient permissions'],
    [500, 'Internal Server Error', '<h1>Server Error (500)</h1>'],
  ])(
    '%i: marks the upload as failed with a generic HTTP error message',
    (code, statusText, body) => {
      uploadDocumentsService.uploadFile(file())
      httpTestingController
        .expectOne(UPLOAD_URL)
        .flush(body, { status: code, statusText })

      const [status] = websocketStatusService.getConsumerStatus(
        FileStatusPhase.FAILED
      )
      expect(status.message).toEqual(`HTTP error: ${code} ${statusText}`)
      // The raw server body must not be shown to the user for these codes.
      expect(String(status.message)).not.toContain('Server Error (500)')
    }
  )
})
