# Search ACL HTTP query adapter

## Purpose and architecture

The adapter can optionally request a client-credentials token for each Search request.
Enable `Acl:Search:Authentication:Enabled` and configure `TokenEndpoint`, `ClientId`,
`ClientSecret`, and `Scope` under that section. Both the token endpoint and Search URL
must use HTTPS. Supply the secret through private configuration; do not commit it.
This does not provision a Keycloak identity. The ACL host registers the adapter only
for its [query routes](#acl-host-query-routes).

The ACL host also provides a separate, default-off inbound authentication policy.
`Acl:SearchInbound:Enabled` enables it with `Authority`, `Audience`, `ClientId`,
`DispatchScope`, `ClockSkewSeconds`, `MetadataTimeoutSeconds`,
`RefreshIntervalSeconds`, and `AutomaticRefreshIntervalSeconds`. The current
policy accepts the Search-specific values `paperless-search-acl`,
`paperless-django-search`, and `search.request`, respectively, for audience,
client, and scope. The issuer must use HTTPS. Enabling the policy alone adds no
route; the query routes below apply it, and an approved IAM client must be
configured before enabling delegation. OCR and Search service tokens are not
interchangeable. The policy does not authorize access to individual documents.

## ACL host query routes

`PaperlessAcl.Service` exposes the four Search query operations with the same
request and response JSON as the Search contract:

| `POST` route                                      | Adapter method              | Code for oversized input |
| ------------------------------------------------- | --------------------------- | ------------------------ |
| `/api/v1/search/candidates`                       | `SearchCandidatesAsync`     | `QUERY_TOO_LONG`         |
| `/api/v1/search/highlights`                       | `GetHighlightsAsync`        | `QUERY_TOO_LONG`         |
| `/api/v1/search/suggestions`                      | `SuggestTermsAsync`         | `INVALID_QUERY`          |
| `/api/v1/search/suggestions/supporting-documents` | `GetSuggestionSupportAsync` | `INVALID_QUERY`          |

All four are off by default and `Acl:Search:Enabled=true` is the only switch that
adds them. They share one pipeline and always require the `SearchInbound` policy.
Startup fails when the switch is on and inbound authentication is disabled or
invalid, outbound authentication is disabled, or any outbound setting is invalid.

Responses are re-serialized from the validated models, so they are equivalent JSON
rather than the same bytes. For example, a suggestion `expiresAt` ending in `Z` is
returned with `+00:00`. Highlight fragments are passed through unmodified and must
be treated as untrusted. Highlight and suggestion results are not authorization
decisions; Paperless performs the checks described under
[security and authorization](#security-and-authorization-boundary).

### Suggestion viewer and document counts

A suggestion request requires a `viewer` naming whose documents Search computes
terms and counts over. It takes exactly one of two forms:

```json
{"prefix": "invo", "limit": 10, "viewer": {"unrestricted": true}}
{"prefix": "invo", "limit": 10, "viewer": {"userId": 3, "groupIds": [7, 9]}}
```

`userId` and group IDs are positive Int64 Paperless IDs. `groupIds` is required with
`userId`, may be empty and holds at most 1000 entries. A missing, null, mixed or
otherwise invalid viewer is a 400 `INVALID_QUERY` and Search is not called. Send the
same viewer on continuation requests: Search binds the session, term tokens and cursor
to it and answers a changed viewer with `INVALID_CURSOR`. Supporting-document requests
carry no viewer; the session already holds it.

Each suggestion in the response carries `documentCount`, an Int64 of at least 1:

```json
{ "term": "invoice", "termToken": "opaque", "documentCount": 4 }
```

A Search response without it, or with a smaller value, is a 500 `INTERNAL_ERROR`.
The ACL passes `viewer` and `documentCount` through unchanged. It does not check that
the viewer matches any user: only an authenticated Paperless service may call the
route, and Paperless owns that assertion.

Configuration keys (environment variables use `__` instead of `:`):

| Key                                                 | Value                                                                       |
| --------------------------------------------------- | --------------------------------------------------------------------------- |
| `Acl:Search:Enabled`                                | `true` adds the routes; default `false`                                     |
| `Acl:Search:BaseUrl`                                | Search Service origin, HTTPS                                                |
| `Acl:Search:RequestTimeout`                         | Optional TimeSpan, default `00:00:30`; covers token request and Search call |
| `Acl:Search:MaxResponseBytes`                       | Optional, default `4194304`                                                 |
| `Acl:Search:Authentication:Enabled`                 | Must be `true`                                                              |
| `Acl:Search:Authentication:TokenEndpoint`           | HTTPS token endpoint                                                        |
| `Acl:Search:Authentication:ClientId`                | ACL identity, for example `paperless-acl-search`                            |
| `Acl:Search:Authentication:ClientSecret`            | Private; never commit it                                                    |
| `Acl:Search:Authentication:Scope`                   | One scope, for example `search.query`                                       |
| `Acl:SearchInbound:Enabled`                         | Must be `true`                                                              |
| `Acl:SearchInbound:Authority`                       | HTTPS issuer                                                                |
| `Acl:SearchInbound:Audience`                        | `paperless-search-acl`                                                      |
| `Acl:SearchInbound:ClientId`                        | `paperless-django-search`                                                   |
| `Acl:SearchInbound:DispatchScope`                   | `search.request`                                                            |
| `Acl:SearchInbound:ClockSkewSeconds`                | 0 to 300                                                                    |
| `Acl:SearchInbound:MetadataTimeoutSeconds`          | 1 to 30                                                                     |
| `Acl:SearchInbound:RefreshIntervalSeconds`          | 1 to 3600                                                                   |
| `Acl:SearchInbound:AutomaticRefreshIntervalSeconds` | 300 to 86400                                                                |

A host that only serves search can set `Acl:Historical:Enabled=false` to leave out the
OCR adapters. The process must trust the certificate authority of both HTTPS
endpoints. The routes do not enforce HTTPS on inbound requests; the deployment must
protect the bearer token in transit.

Each request needs `Authorization: Bearer` and exactly one `X-Correlation-Id` UUID in
`8-4-4-4-12` form. The UUID is echoed in the response header and sent to Search.
Request bodies are limited to 128 KiB and validated against the contract before any
call to Search.

Errors use `{code, message, retryable, correlationId}` with fixed messages. No remote
text or exception detail is returned, and a failure is never an empty success.

| Status | `code`                    | Cause                                                                               |
| ------ | ------------------------- | ----------------------------------------------------------------------------------- |
| 400    | `INVALID_MODE`            | Candidates or highlights: missing or unknown mode; highlights also reject MORE_LIKE |
| 400    | `QUERY_TOO_LONG`          | Candidates or highlights: query over 4096 code points or body over 128 KiB          |
| 400    | `INVALID_QUERY`           | Any other violation, oversized suggestion input, or a bad correlation header        |
| 400    | Code returned by Search   | Search rejected the request with a code its operation declares                      |
| 401    | `UNAUTHENTICATED_SERVICE` | Missing or invalid caller token                                                     |
| 403    | `FORBIDDEN_SERVICE`       | Valid token without the approved client or scope                                    |
| 410    | `CURSOR_EXPIRED`          | Search expired the cursor or suggestion session; not declared for highlights        |
| 429    | `OVERLOADED`              | Search is overloaded                                                                |
| 500    | `INTERNAL_ERROR`          | Search server error, unexpected status, invalid or oversized response, or ACL fault |
| 503    | `SERVICE_UNAVAILABLE`     | Search or token endpoint unreachable or refused the ACL identity                    |
| 504    | `TIMEOUT`                 | Search reported a timeout or the ACL deadline expired                               |

`retryable` is `true` only for a 429, 503 or 504 that Search itself marked retryable
with a matching correlation ID. A missing or invalid correlation header gets a new
UUID in the error body and no response header.

To exercise both authentication boundaries against a real Keycloak and Search
Service, run `SearchKeycloakIntegrationTests` with these environment variables:
`US049_AUTHORITY`, `US049_SEARCH_URL`, `US049_DJANGO_SECRET_FILE`,
`US049_ACL_SECRET_FILE`, and `US049_OCR_SECRET_FILE`. The test process must trust
the Keycloak CA and resolve the issuer hostname. Secret variables contain file
paths, not credentials. The test creates a protected in-process ACL probe; it does
not enable a production Search route. The Search URL must point to a separately
configured test instance whose candidate endpoint uses the Search authentication
policy. The test is skipped when `US049_AUTHORITY` is not set.

```sh
dotnet test PaperlessAcl/tests/PaperlessAcl.Tests/PaperlessAcl.Tests.csproj \
  --filter FullyQualifiedName~SearchKeycloakIntegrationTests
```

The Search ACL adapts canonical query JSON and HTTP responses into domain-facing
models. `SearchHttpAdapter` implements `ISearchAclAdapter`; a single private send
method owns shared HTTP behavior and each operation supplies its canonical path,
serializer and response reader. The internal `SearchJson` mapper keeps transport
details out of domain models.

## Canonical contract

The authoritative US-024 query contract is
`search-service/docs/interfaces/search/search-api.v1.yaml` (merged into Search
`sprint-1` at `101788f`). The source remains a review draft, not operational
approval. The ACL host exposes the four query operations, default off. Django
delegation is controlled by `PAPERLESS_SEARCH_ACL_ENABLED`; see
`docs/configuration.md` for the operations it uses. No indexing or OCR behavior is
introduced here.

## Query operations

| US-024 schema / operation                                        | ACL model / method                                               |
| ---------------------------------------------------------------- | ---------------------------------------------------------------- |
| TEXT, TITLE, ADVANCED, MORE_LIKE candidates                      | `SearchCandidatesRequest`, `SearchMode`, `SearchCandidatesAsync` |
| Sort                                                             | `SearchSort`, `SearchSortField`, `SearchSortDirection`           |
| CandidateHit / CandidateCount                                    | `CandidateHit`, `CandidateCount`, `CandidateCountRelation`       |
| SearchCandidatesResponse                                         | `SearchCandidatesResponse`                                       |
| SuggestTermsRequest / Response / TermSuggestion                  | Same-named models, `SuggestTermsAsync`                           |
| Suggestion viewer                                                | `SearchViewer`                                                   |
| SuggestionSupportRequest / Response                              | Same-named models, `GetSuggestionSupportAsync`                   |
| GetHighlightsRequest / Response / HighlightHit / HighlightFields | Same-named models, `GetHighlightsAsync`                          |

IDs and counts use `long`. Candidate rank also uses `long` to avoid an artificial
32-bit traversal limit (the schema does not specify an integer format for rank).
Responses retain service order and absolute ranks; callers must not re-sort or
reconstruct ranking. Scores and candidate counts are optional. Counts and ranks
are computed before Paperless authorization, never public authorized totals.
Supporting roots and suggested terms require Paperless checks; autocomplete also
requires current term freshness, not just visibility. MORE_LIKE seed authorization
belongs to Paperless. A suggestion's `documentCount` reflects the viewer's documents
as Search last indexed them, so it is not an authorized total either. See
[viewer and document counts](#suggestion-viewer-and-document-counts).

## JSON validation

Request constructors validate local structural invariants: known modes/sorts,
positive seed IDs, required text (including valid empty text), limits 1–1000,
Unicode code-point lengths, nonempty opaque tokens, paired suggestion continuation
tokens, a required suggestion viewer (positive user ID, at most 1000 positive group
IDs), and 1–100 distinct positive highlight IDs. MORE_LIKE forbids query text
and sorting; highlights forbid MORE_LIKE. Requests expose get-only properties so
record copies cannot bypass validation. Highlight and viewer group IDs are
defensively copied.

Domain models are not JSON DTOs. Null optional properties mean **omitted**, not
explicit JSON null: query/seed alternatives, cursor, sort, session token, score,
count and highlight fields. `NextCursor` is different: it is a **required nullable**
response field with no constructor default. Empty highlight text is present and
is distinct from an omitted field. The internal `Transport.SearchJson` mapper enforces this wire distinction before
constructing domain records. Domain models carry no JSON attributes. Request
serialization uses `Utf8JsonWriter` with explicit camelCase names and enum values;
response mapping uses `JsonDocument` with per-object allowlists and required-field
checks. No duplicate transport DTO hierarchy is needed. `InternalsVisibleTo` exposes
the mapper to the test assembly and to the ACL host, which uses the four `Read*Request`
methods and the response `Serialize` overloads for the inbound side of its routes.

On the adapter side, `Serialize` overloads cover the four request types. `ReadCandidates`,
`ReadSuggestions`, `ReadSupport` and `ReadHighlights` return fully validated response
models or throw `JsonException`; they never manufacture successful empty results.
Returned arrays are wrapped as read-only lists. Correlation UUID stays outside the
body. The HTTP adapter uses the existing `ISearchAclAdapter` interface.

Validation rejects missing fields, disallowed nulls, unknown/case-mismatched or
duplicate object keys, incorrect JSON types, nonpositive IDs/ranks/document counts,
negative counts,
unknown count relations, nonfinite scores, duplicate support IDs, invalid token
lengths, invalid timestamps and inconsistent pagination. `hasMore: true` requires a
nonempty cursor; false requires an explicit null. All strings use Unicode code-point
lengths. Terms have no maximum length in US-024; highlight strings may be empty.
Integers are parsed exactly from decimal/exponent notation without floating-point
rounding (e.g. `42.0` and `4.2e1` are valid JSON Schema integers).
No sorting, deduplication or rank reconstruction occurs. No additional constraints
on score sign, hit uniqueness, rank gaps or count-vs-page-size are invented.

### Representation limits and unresolved contract details

US-024 does not bound rank or number precision. Domain models use Int64 ranks and
double scores: out-of-range ranks, overflowing scores and nonzero scores
underflowing to zero are rejected. Finite scores
use normal IEEE-754 precision, not arbitrary precision. IDs/counts preserve Int64
precision exactly. Confirm these representational limits before operational use.

`expiresAt` requires an RFC 3339 shape with timezone, valid calendar date/time, and
uses invariant parsing (including lowercase t/z). `DateTimeOffset` cannot represent
leap seconds, offsets beyond +/-14 hours, year zero or fractional precision beyond
seven digits. These inputs are rejected explicitly rather than silently truncated;
this is a domain representation limitation, not an additional US-024 schema rule.
The team must agree a representable timestamp profile or extend the domain model.
Duplicate JSON names are rejected as ambiguous input rather than using last-key-wins;
US-024 does not explicitly specify duplicate-name handling. Escaped unpaired Unicode
surrogates rejected by System.Text.Json are reported as malformed strings.

ADVANCED syntax, date/number semantics, cursor context/expiry and session/term-token
validity belong to Search Service. Tokens are never decoded, trimmed or normalized.
No local permission or query parser is introduced. Service budgets, IAM and public
autocomplete semantics remain unresolved in US-024.

## Compatibility

The unused legacy `LegacySearchQuery`, `LegacySearchResult`,
`SearchDocumentsAsync` and `RequestIndexAsync` are removed. Repository-wide C#
inspection found no consumers outside the placeholder. External callers must
migrate; indexing is not part of this query interface. `SearchAclAdapterStub`
keeps its class name but every query now returns `SEARCH_NOT_IMPLEMENTED`, with
zero attempts and no retry, instead of fabricated success. This is a local ACL
error, not a new US-024 service error code. Pre-canceled calls return canceled tasks.

## HTTP behavior

`SearchHttpAdapter` accepts a caller-owned `HttpClient` with a BaseAddress.
All query operations send POST to canonical absolute paths, using the origin even
if BaseAddress contains a path prefix:

| Method                    | Path                                            | Response reader |
| ------------------------- | ----------------------------------------------- | --------------- |
| SearchCandidatesAsync     | /api/v1/search/candidates                       | ReadCandidates  |
| SuggestTermsAsync         | /api/v1/search/suggestions                      | ReadSuggestions |
| GetSuggestionSupportAsync | /api/v1/search/suggestions/supporting-documents | ReadSupport     |
| GetHighlightsAsync        | /api/v1/search/highlights                       | ReadHighlights  |

`SearchJson.Serialize` builds application/json UTF-8 bodies. The corresponding
reader strictly validates HTTP 200 payloads. Every other status, including 204,
fails. Requests and responses are disposed; the injected client is not. Returned
suggestions retain order, document counts, session/term tokens, expiration and
pagination. Supporting
roots retain IDs and ordering; highlight fields preserve absent versus empty text.
Each operation also has a [host route](#acl-host-query-routes).

## Result model and compatibility

`ISearchAclAdapter` returns `SearchResult<T>`. Its typed `SearchError` exposes Kind,
StatusCode, RemoteCode, CorrelationId, RemoteCorrelationId and IsRetryable. Callers
can classify failures without parsing strings. Value is absent on failure; successful
responses carry no error. Attempts is one for a dispatched call and zero for the stub.
ErrorCode and ErrorMessage are convenience projections with controlled content.
The public Search result type replaces AclResult<T> because the latter cannot hold
Search diagnostics without misusing JobId or changing shared OCR behavior. Consumers
with explicit AclResult<T> declarations must migrate. OCR abstractions are unchanged.

## Error handling

Canonical error bodies require code, message, retryable and a UUID correlationId.
Optional details must be an array of objects containing message and an optional
non-null field. Unknown/duplicate properties, invalid types/nulls, missing fields,
unknown codes and incompatible status/code combinations are rejected. Message and
details are validated then discarded. No remote text, query, token, content, reason
phrase or exception message is exposed or logged.

| HTTP / condition                                        | Canonical code                                                                            | SearchErrorKind        |
| ------------------------------------------------------- | ----------------------------------------------------------------------------------------- | ---------------------- |
| 400                                                     | INVALID_MODE, INVALID_QUERY, QUERY_TOO_LONG, INVALID_DATE, INVALID_NUMBER, INVALID_CURSOR | InvalidRequest         |
| 401                                                     | UNAUTHENTICATED_SERVICE                                                                   | ServiceUnauthenticated |
| 403                                                     | FORBIDDEN_SERVICE                                                                         | ServiceForbidden       |
| 410                                                     | CURSOR_EXPIRED                                                                            | CursorExpired          |
| 429                                                     | OVERLOADED                                                                                | Overloaded             |
| 500                                                     | INTERNAL_ERROR                                                                            | ServerFailure          |
| 503                                                     | SERVICE_UNAVAILABLE                                                                       | Unavailable            |
| 504                                                     | TIMEOUT                                                                                   | RemoteTimeout          |
| Other non-200 status                                    | None                                                                                      | UnexpectedStatus       |
| Invalid HTTP 200 JSON/schema/UTF-8                      | None                                                                                      | InvalidResponse        |
| Invalid canonical error body or status/code combination | None                                                                                      | InvalidErrorResponse   |
| HTTP or I/O exception                                   | None                                                                                      | TransportFailure       |
| Adapter deadline reached                                | None                                                                                      | LocalTimeout           |
| Non-caller cancellation not caused by the deadline      | None                                                                                      | RequestInterrupted     |
| Response exceeds configured bytes                       | None                                                                                      | ResponseTooLarge       |

Allowed 400 codes are operation-specific: suggestions and support accept only
INVALID_QUERY/INVALID_CURSOR; highlights accepts the text-query validation codes but
not INVALID_CURSOR. US-024 does not declare 410 for highlights, so a 410 highlights
response is classified InvalidErrorResponse, retaining its HTTP status. Expired
cursors/sessions are never restarted. 401/403 describe service identity/access,
never document permissions. Request constructors continue to throw argument exceptions
for invalid local models before any HTTP call.

Retryability is advisory and never initiates a retry. It is true only for valid,
status-consistent 429/503/504 errors whose remote retryable flag is true and whose
body correlation matches the caller UUID. Validation errors, expiry, 401/403, 500,
malformed errors, local timeouts and transport failures conservatively return false.
This narrows remote hints because US-024 does not fully specify local retry policy.

## Correlation and cancellation

The original caller UUID is sent in the per-request X-Correlation-Id header.
Shared client headers are not modified. Missing/mismatched response headers remain
tolerated: US-024 describes the echo but does not prescribe client rejection.
The error body's correlationId is required and must be a UUID. A valid mismatched
UUID is retained as RemoteCorrelationId while CorrelationId remains the caller's
UUID; retryability is suppressed. Missing/invalid UUIDs make the error incompatible.
This preserves safe diagnostics without trusting remote correlation as caller identity.
No logging is introduced.

Caller cancellation propagates as OperationCanceledException with the caller token,
including during body reads; it takes precedence over a simultaneously expired
adapter deadline. Pre-canceled requests do not dispatch. The adapter deadline yields
LocalTimeout, distinct from a remote 504 and unrelated cancellation. There is no
fallback search, silent cursor restart, automatic retry or fabricated empty success.

## Timeout and response-size policies

`SearchHttpOptions` is immutable and constructor-validated. Defaults are a 30-second
request timeout and a 4 MiB response-body limit. Timeout must be between 1 ms and
5 minutes inclusive; body size between 1 byte and 64 MiB inclusive. These are local
resource policies, not US-024 schema limits, and must be qualified for deployment.
The constructor accepts an optional TimeProvider for deterministic deadline tests.

The injected HttpClient must have Timeout.InfiniteTimeSpan; the adapter rejects a
finite client timeout instead of mutating a shared client or running overlapping
deadlines. One linked cancellation token covers send, headers and body transfer.
JSON mapping is synchronous and size-bounded, with deadline checks after mapping;
it is not preempted mid-parse.

Responses use ResponseHeadersRead and bounded stream reads rather than unbounded
ReadAsStringAsync. Content-Length can reject an oversized response early, but the
actual byte count is enforced even without that header. At most one byte beyond the
limit is read to detect overflow. Both successful and error bodies share this limit;
oversize classification takes precedence over remote error parsing. UTF-8 decoding
is strict. Requests, responses and streams are disposed on all completion paths;
the caller owns HttpClient. Memory remains proportional to the configured byte limit
(including the decoded string and JSON model). Response Content-Type is not an
independent rejection gate; payloads must pass the appropriate strict JSON reader.

Example construction, without operational service registration:

```csharp
using var client = new HttpClient
{
    BaseAddress = new Uri("https://search.example.invalid"),
    Timeout = Timeout.InfiniteTimeSpan
};
var adapter = new SearchHttpAdapter(client, new SearchHttpOptions(
    requestTimeout: TimeSpan.FromSeconds(30), maxResponseBytes: 4 * 1024 * 1024));
```

## Configuration and operational limitations

There is no retry policy or circuit breaker. The caller controls configuration and handler settings. Error-code/status restrictions follow the
current draft, so future contract changes require coordinated mapping updates.
Remote 500 retry hints are deliberately not honored; unexpected statuses and header
correlation discrepancies require deployment policy decisions before cutover.

### Explicit dependency injection

`AddSearchAcl(configuration)` reads `Acl:Search:BaseUrl`,
`Acl:Search:RequestTimeout` (TimeSpan, default `00:00:30`) and
`Acl:Search:MaxResponseBytes` (integer, default `4194304`). Registration validates
immediately: BaseUrl is required and must be absolute HTTP(S) with a host and without
userinfo, query or fragment; malformed values and out-of-range budgets fail without
including supplied values in error messages. Budget validation uses SearchHttpOptions.
A path is allowed but canonical query paths are root-relative. Values are captured at
registration; configuration changes require rebuilding the container.

```csharp
// Only in a composition root with approved service authentication:
services.AddSearchAcl(configuration);
```

The extension is in the Search assembly and uses the shared ASP.NET Core framework
for Microsoft.Extensions.Http and configuration; no custom factory is introduced.
HttpClientFactory creates transient typed adapters and manages handler lifetimes. It
sets BaseAddress and disables HttpClient's timeout; the adapter applies its own deadline.
The method adds client-credentials authentication only when
`Acl:Search:Authentication:Enabled` is true. A base URL does not authorize traffic:
the ACL host calls this method only when `Acl:Search:Enabled` is true and requires
authentication in that case. Integration approval is still required for operational
traffic.

## Security and authorization boundary

All responses remain untrusted candidates, not authorized user results. Paperless
owns current user permissions, MORE_LIKE seed authorization and public autocomplete
visibility and term-freshness checks. Supporting documents and highlights do not
establish permission to disclose their content. This adapter does not query Django,
filter/materialize documents or apply final authorization. The query routes stay
off until an approved authenticated service integration enables them.

## Testing

Run focused tests from the workspace root:

```sh
dotnet test paperless-ngx/PaperlessAcl/tests/PaperlessAcl.Tests/PaperlessAcl.Tests.csproj --filter 'FullyQualifiedName~SearchConfigurationTests|FullyQualifiedName~SearchResilienceTests|FullyQualifiedName~SearchAuxiliaryHttpTests|FullyQualifiedName~SearchHttpAdapterTests|FullyQualifiedName~SearchJsonTests|FullyQualifiedName~SearchModelsTests|FullyQualifiedName~SearchAclStubTests|FullyQualifiedName~SearchGatewayTests'
```

Run the same command without `--filter` for the existing ACL test suite.

HTTP tests use controlled HttpMessageHandler implementations, with no live Search,
Django or search-engine dependency. They cover canonical requests, mapping, empty
results, correlation, transport failures and cancellation. `SearchGatewayTests`
covers the host routes, their default-off switch, authentication and error mapping with
synthetic signing keys and stubbed Search and token endpoints. Model and JSON
tests cover structural validation and the representation limits described above.

Resilience tests use a manually triggered TimeProvider and controlled response
streams to verify deadlines, cancellation during transfer, size bounds, disposal,
canonical error validation and conservative retryability without wall-clock delays.
