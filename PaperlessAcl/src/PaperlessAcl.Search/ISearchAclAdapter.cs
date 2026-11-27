namespace PaperlessAcl.Search;

/// <summary>
/// Query boundary; results remain candidates requiring Paperless authorization.
/// Correlation is call metadata, separate from the query payload.
/// </summary>
public interface ISearchAclAdapter
{
    Task<SearchResult<SearchCandidatesResponse>> SearchCandidatesAsync(
        SearchCandidatesRequest request, Guid correlationId, CancellationToken ct = default);
    Task<SearchResult<SuggestTermsResponse>> SuggestTermsAsync(
        SuggestTermsRequest request, Guid correlationId, CancellationToken ct = default);
    Task<SearchResult<SuggestionSupportResponse>> GetSuggestionSupportAsync(
        SuggestionSupportRequest request, Guid correlationId, CancellationToken ct = default);
    Task<SearchResult<GetHighlightsResponse>> GetHighlightsAsync(
        GetHighlightsRequest request, Guid correlationId, CancellationToken ct = default);
}
