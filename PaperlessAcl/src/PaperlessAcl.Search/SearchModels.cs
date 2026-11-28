namespace PaperlessAcl.Search;

public enum SearchMode { Text, Title, Advanced, MoreLike }
public enum SearchSortField { Relevance, Created, Added, Modified, ArchiveSerialNumber, PageCount, NumNotes }
public enum SearchSortDirection { Asc, Desc }
public enum CandidateCountRelation { Exact, AtLeast }

public sealed record SearchSort
{
    public SearchSortField Field { get; }
    public SearchSortDirection Direction { get; }

    public SearchSort(SearchSortField field, SearchSortDirection direction)
    {
        if (!Enum.IsDefined(field)) throw new ArgumentOutOfRangeException(nameof(field));
        if (!Enum.IsDefined(direction)) throw new ArgumentOutOfRangeException(nameof(direction));
        Field = field;
        Direction = direction;
    }
}

/// <summary>
/// Candidate query only. Paperless must authorize a MORE_LIKE seed before calling.
/// Null optional properties mean absent, never an explicit JSON null.
/// </summary>
public sealed record SearchCandidatesRequest
{
    public SearchMode Mode { get; }
    public string? QueryText { get; }
    public long? SeedRootDocumentId { get; }
    public int Limit { get; }
    public string? Cursor { get; }
    public SearchSort? Sort { get; }

    public SearchCandidatesRequest(SearchMode mode, int limit, string? queryText = null,
        long? seedRootDocumentId = null, string? cursor = null, SearchSort? sort = null)
    {
        if (!Enum.IsDefined(mode)) throw new ArgumentOutOfRangeException(nameof(mode));
        SearchRequestValidation.Limit(limit);
        SearchRequestValidation.OptionalToken(cursor, nameof(cursor));
        if (mode == SearchMode.MoreLike)
        {
            if (seedRootDocumentId is null or <= 0)
                throw new ArgumentOutOfRangeException(nameof(seedRootDocumentId));
            if (queryText is not null || sort is not null)
                throw new ArgumentException("MORE_LIKE accepts a seed, but no query text or sort.");
        }
        else
        {
            SearchRequestValidation.Text(queryText, nameof(queryText));
            if (seedRootDocumentId is not null)
                throw new ArgumentException("Only MORE_LIKE accepts a seed.", nameof(seedRootDocumentId));
        }
        Mode = mode;
        Limit = limit;
        QueryText = queryText;
        SeedRootDocumentId = seedRootDocumentId;
        Cursor = cursor;
        Sort = sort;
    }
}

/// <summary>Rank is absolute and one-based before authorization; score is optional.</summary>
public sealed record CandidateHit(long RootDocumentId, long CandidateRank, double? Score = null);
public sealed record CandidateCount(long Value, CandidateCountRelation Relation);

/// <summary>
/// Hits retain service order. Count is optional and is never an authorized document count.
/// NextCursor is required but nullable: null ends traversal; HasMore requires a token.
/// </summary>
public sealed record SearchCandidatesResponse(
    IReadOnlyList<CandidateHit> Hits, bool HasMore, string? NextCursor, CandidateCount? CandidateCount = null);

/// <summary>
/// Whose documents suggestions are computed over: unrestricted, or one Paperless user with its groups.
/// Paperless asserts it; the ACL neither derives nor verifies it.
/// </summary>
public sealed record SearchViewer
{
    public static SearchViewer Unrestricted { get; } = new();

    /// <summary>Null only for <see cref="Unrestricted"/>.</summary>
    public long? UserId { get; }
    public IReadOnlyList<long> GroupIds { get; } = [];

    private SearchViewer() { }

    public SearchViewer(long userId, IReadOnlyList<long> groupIds)
    {
        if (userId <= 0) throw new ArgumentOutOfRangeException(nameof(userId));
        ArgumentNullException.ThrowIfNull(groupIds);
        var ids = groupIds.ToArray();
        if (ids.Length > 1000 || ids.Any(id => id <= 0))
            throw new ArgumentException("Supply at most 1000 positive group IDs.", nameof(groupIds));
        UserId = userId;
        GroupIds = Array.AsReadOnly(ids);
    }
}

public sealed record SuggestTermsRequest
{
    public string Prefix { get; }
    public int Limit { get; }
    public SearchViewer Viewer { get; }
    public string? SessionToken { get; }
    public string? Cursor { get; }

    public SuggestTermsRequest(string prefix, int limit, SearchViewer viewer,
        string? sessionToken = null, string? cursor = null)
    {
        SearchRequestValidation.Text(prefix, nameof(prefix));
        SearchRequestValidation.Limit(limit);
        ArgumentNullException.ThrowIfNull(viewer);
        if (sessionToken is not null) SearchRequestValidation.SessionToken(sessionToken, nameof(sessionToken));
        SearchRequestValidation.OptionalToken(cursor, nameof(cursor));
        if ((sessionToken is null) != (cursor is null))
            throw new ArgumentException("Continuation requires both sessionToken and cursor.");
        Prefix = prefix;
        Limit = limit;
        Viewer = viewer;
        SessionToken = sessionToken;
        Cursor = cursor;
    }
}

/// <summary>
/// DocumentCount counts the viewer's documents as Search last indexed them. Terms still require
/// current Paperless visibility AND term freshness checks before disclosure.
/// </summary>
public sealed record TermSuggestion(string Term, string TermToken, long DocumentCount);
public sealed record SuggestTermsResponse(
    string SessionToken, DateTimeOffset ExpiresAt, IReadOnlyList<TermSuggestion> Suggestions,
    bool HasMore, string? NextCursor);

public sealed record SuggestionSupportRequest
{
    public string SessionToken { get; }
    public string TermToken { get; }
    public int Limit { get; }
    public string? Cursor { get; }

    public SuggestionSupportRequest(string sessionToken, string termToken, int limit, string? cursor = null)
    {
        SearchRequestValidation.SessionToken(sessionToken, nameof(sessionToken));
        SearchRequestValidation.Token(termToken, nameof(termToken));
        SearchRequestValidation.Limit(limit);
        SearchRequestValidation.OptionalToken(cursor, nameof(cursor));
        SessionToken = sessionToken;
        TermToken = termToken;
        Limit = limit;
        Cursor = cursor;
    }
}

/// <summary>Distinct supporting candidates, not authorized documents.</summary>
public sealed record SuggestionSupportResponse(IReadOnlyList<long> RootDocumentIds, bool HasMore, string? NextCursor);

public sealed record GetHighlightsRequest
{
    public SearchMode Mode { get; }
    public string QueryText { get; }
    public IReadOnlyList<long> RootDocumentIds { get; }

    public GetHighlightsRequest(SearchMode mode, string queryText, IReadOnlyList<long> rootDocumentIds)
    {
        if (!Enum.IsDefined(mode) || mode == SearchMode.MoreLike)
            throw new ArgumentOutOfRangeException(nameof(mode), "Highlights support TEXT, TITLE and ADVANCED only.");
        SearchRequestValidation.Text(queryText, nameof(queryText));
        ArgumentNullException.ThrowIfNull(rootDocumentIds);
        var ids = rootDocumentIds.ToArray();
        if (ids.Length is < 1 or > 100 || ids.Any(id => id <= 0) || ids.Distinct().Count() != ids.Length)
            throw new ArgumentException("Supply 1 to 100 distinct positive root IDs.", nameof(rootDocumentIds));
        Mode = mode;
        QueryText = queryText;
        RootDocumentIds = Array.AsReadOnly(ids);
    }
}

/// <summary>Null means omitted; empty text is a present field. Neither wire field accepts JSON null.</summary>
public sealed record HighlightFields(string? Content = null, string? Notes = null);
public sealed record HighlightHit(long RootDocumentId, HighlightFields Highlights);
public sealed record GetHighlightsResponse(IReadOnlyList<HighlightHit> Hits);
