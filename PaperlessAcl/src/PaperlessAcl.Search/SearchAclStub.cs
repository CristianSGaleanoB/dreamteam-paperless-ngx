namespace PaperlessAcl.Search;

/// <summary>Explicitly unavailable until the query adapter is implemented. Not registered for operational traffic.</summary>
public sealed class SearchAclAdapterStub : ISearchAclAdapter
{
    public Task<SearchResult<SearchCandidatesResponse>> SearchCandidatesAsync(
        SearchCandidatesRequest request, Guid correlationId, CancellationToken ct = default) =>
        NotImplemented<SearchCandidatesResponse>(correlationId, ct);

    public Task<SearchResult<SuggestTermsResponse>> SuggestTermsAsync(
        SuggestTermsRequest request, Guid correlationId, CancellationToken ct = default) =>
        NotImplemented<SuggestTermsResponse>(correlationId, ct);

    public Task<SearchResult<SuggestionSupportResponse>> GetSuggestionSupportAsync(
        SuggestionSupportRequest request, Guid correlationId, CancellationToken ct = default) =>
        NotImplemented<SuggestionSupportResponse>(correlationId, ct);

    public Task<SearchResult<GetHighlightsResponse>> GetHighlightsAsync(
        GetHighlightsRequest request, Guid correlationId, CancellationToken ct = default) =>
        NotImplemented<GetHighlightsResponse>(correlationId, ct);

    private static Task<SearchResult<T>> NotImplemented<T>(Guid correlationId, CancellationToken ct) =>
        ct.IsCancellationRequested
            ? Task.FromCanceled<SearchResult<T>>(ct)
            : Task.FromResult(SearchResult<T>.Failure(
                new(SearchErrorKind.NotImplemented, correlationId), attempts: 0));
}
