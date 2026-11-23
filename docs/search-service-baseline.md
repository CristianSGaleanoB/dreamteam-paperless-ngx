# Search service baseline

The extracted Search service must preserve Paperless document-search semantics while returning document candidates only. Paperless remains the authority for the final document visibility check and for rendering the response.

## Quick path

1. Keep `text`, `title_search`, `query`, and `more_like_id` mutually exclusive.
2. Preserve the current search mode, ordering, rank, pagination, and root-document behavior.
3. Intersect candidate IDs with Paperless permissions before returning any document.

## Behavior to preserve

| Boundary                 | Contract                                                                                                                                                                                                               | Existing characterization                                                                                                                                                                                     |
| ------------------------ | ---------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------- | ------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------- |
| Query selection          | Exactly one of `text`, `title_search`, `query`, or `more_like_id` may be sent.                                                                                                                                         | `src/documents/tests/test_api_search.py::TestDocumentSearchApi::test_search_rejects_multiple_search_modes`                                                                                                    |
| Query length             | Each textual mode accepts up to 4096 characters inclusive and rejects longer input before parsing.                                                                                                                     | `src/documents/tests/test_api_search_query_length.py::TestGetSearchEndpointEnforcesTheCap`                                                                                                                    |
| Text mode                | `text` searches title and effective content, without structured field syntax.                                                                                                                                          | `src/documents/tests/test_api_search.py::TestDocumentSearchApi::test_simple_text_search`; `src/documents/tests/search/test_backend.py::TestSearch::test_text_mode_limits_default_search_to_title_and_content` |
| Title mode               | `title_search` searches title only, including supported substring matching.                                                                                                                                            | `src/documents/tests/test_api_search.py::TestDocumentSearchApi::test_simple_title_search`; `src/documents/tests/search/test_backend.py::TestSearch::test_title_mode_limits_default_search_to_title_only`      |
| Advanced mode            | `query` retains structured-query parsing and metadata fields.                                                                                                                                                          | `src/documents/tests/search/test_backend.py::TestSearch::test_cjk_metadata_search_via_query_mode`; `src/documents/tests/test_api_search_errors.py`                                                            |
| Ordering and pagination  | Result order is retained through the ORM intersection; `score` is relevance order and page slices do not overlap.                                                                                                      | `src/documents/tests/test_api_search.py::TestDocumentSearchApi::test_search_ordering_by_score`; `src/documents/tests/test_api_search.py::TestDocumentSearchApi::test_search_page_2_returns_correct_slice`     |
| Root and current version | Only root documents are returned. A root is searchable by its newest version's effective content; versions are not independent search results.                                                                         | `src/documents/tests/search/test_backend.py::TestVersionIndexing`; `src/documents/tests/search/test_backend.py::TestEffectiveContentIndexing`                                                                 |
| Final authorization      | Candidate IDs are rechecked by Paperless. Owners, direct viewers, group viewers, and unowned documents are visible as permitted; an unrelated user sees only the unowned candidate. Missing candidate IDs are ignored. | `src/documents/tests/search/test_paperless_authorization_boundary.py`                                                                                                                                         |

## Ownership and timing

The query path is synchronous: Paperless requests candidate IDs and applies its own final ORM permission filter before serialization. A Search service must therefore not become the authorization authority; it may narrow candidates, but it cannot grant visibility.

Projection updates are asynchronous. Indexing may lag document writes, so consumers must tolerate eventual search visibility and use document IDs to retrieve authoritative metadata and permissions from Paperless.

Search projection events contain only searchable metadata and text needed to build the projection, plus identifiers and version information. They must never contain original files, archive files, thumbnails, or any other binary document payload.

## Checkpoint

- [ ] Candidate output preserves the listed query and result semantics.
- [ ] Paperless filters every candidate set before a document reaches the API response.
- [ ] Projection events remain metadata/text-only and are processed asynchronously.
