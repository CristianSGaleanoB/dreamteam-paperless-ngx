namespace PaperlessAcl.Search;

/// <summary>
/// Legacy search query from the monolith. Phase 2.
/// </summary>
public sealed record LegacySearchQuery(
    string QueryText,
    string UserId,
    IReadOnlyList<string>? RequiredTags = null,
    int Page = 1,
    int PageSize = 25);

/// <summary>
/// Result after applying the permission filter in the monolith. Phase 2.
/// </summary>
public sealed record LegacySearchResult(
    IReadOnlyList<int> FilteredDocumentIds,
    int TotalCount,
    TimeSpan SearchDuration);
