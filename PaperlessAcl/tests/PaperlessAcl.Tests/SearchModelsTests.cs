using PaperlessAcl.Search;

namespace PaperlessAcl.Tests;

public sealed class SearchModelsTests
{
    [Theory]
    [InlineData(SearchMode.Text)]
    [InlineData(SearchMode.Title)]
    [InlineData(SearchMode.Advanced)]
    public void TextModes_RequireTextButAcceptEmptyText(SearchMode mode)
    {
        var sort = new SearchSort(SearchSortField.Created, SearchSortDirection.Desc);
        var request = new SearchCandidatesRequest(mode, 25, "", cursor: "opaque /+= cursor", sort: sort);
        Assert.Equal(mode, request.Mode);
        Assert.Equal("", request.QueryText);
        Assert.Null(request.SeedRootDocumentId);
        Assert.Same(sort, request.Sort);
        Assert.Equal("opaque /+= cursor", request.Cursor);
        Assert.Throws<ArgumentNullException>(() => new SearchCandidatesRequest(mode, 25));
        Assert.Throws<ArgumentException>(() => new SearchCandidatesRequest(mode, 25, "text", 42));
        Assert.Equal(mode, new GetHighlightsRequest(mode, "", [long.MaxValue]).Mode);
    }

    [Fact]
    public void MoreLike_RequiresPositive64BitSeedAndForbidsQueryAndSort()
    {
        var request = new SearchCandidatesRequest(SearchMode.MoreLike, 1000, seedRootDocumentId: long.MaxValue);
        Assert.Equal(SearchMode.MoreLike, request.Mode);
        Assert.Equal(long.MaxValue, request.SeedRootDocumentId);
        Assert.Null(request.QueryText);
        Assert.Null(request.Sort);
        Assert.Throws<ArgumentOutOfRangeException>(() => new SearchCandidatesRequest(SearchMode.MoreLike, 1));
        Assert.Throws<ArgumentOutOfRangeException>(() => new SearchCandidatesRequest(SearchMode.MoreLike, 1, seedRootDocumentId: 0));
        Assert.Throws<ArgumentOutOfRangeException>(() => new SearchCandidatesRequest(SearchMode.MoreLike, 1, seedRootDocumentId: -1));
        Assert.Throws<ArgumentException>(() => new SearchCandidatesRequest(SearchMode.MoreLike, 1, "", 42));
        Assert.Throws<ArgumentException>(() => new SearchCandidatesRequest(SearchMode.MoreLike, 1,
            seedRootDocumentId: 42, sort: new(SearchSortField.Relevance, SearchSortDirection.Desc)));
        Assert.Throws<ArgumentOutOfRangeException>(() => new GetHighlightsRequest(SearchMode.MoreLike, "text", [42]));
    }

    [Theory]
    [InlineData(0)]
    [InlineData(1001)]
    public void Requests_RejectOutOfRangeLimits(int limit)
    {
        Assert.Throws<ArgumentOutOfRangeException>(() => new SearchCandidatesRequest(SearchMode.Text, limit, ""));
        Assert.Throws<ArgumentOutOfRangeException>(() => new SuggestTermsRequest("", limit, SearchViewer.Unrestricted));
        Assert.Throws<ArgumentOutOfRangeException>(() => new SuggestionSupportRequest("s", "t", limit));
    }

    [Fact]
    public void TextAndTokenLengths_UseUnicodeCodePointsWithoutNormalizing()
    {
        var text = string.Concat(Enumerable.Repeat("\U00010400", 4096));
        Assert.Equal(text, new SearchCandidatesRequest(SearchMode.Text, 1, text, cursor: text).QueryText);
        Assert.Equal(text, new SuggestTermsRequest(text, 1, SearchViewer.Unrestricted).Prefix);
        Assert.Throws<ArgumentException>(() => new SearchCandidatesRequest(SearchMode.Text, 1, text + "x"));
        Assert.Throws<ArgumentException>(() => new SearchCandidatesRequest(SearchMode.Text, 1, "", cursor: text + "x"));
        Assert.Throws<ArgumentException>(() => new GetHighlightsRequest(SearchMode.Text, text + "x", [42]));
        Assert.Throws<ArgumentException>(() => new SuggestTermsRequest(text + "x", 1, SearchViewer.Unrestricted));
        Assert.Equal(" ", new SuggestionSupportRequest(" ", " ", 1).TermToken);
    }

    [Fact]
    public void Suggestions_RequireBothContinuationTokensAndPreserveOpaqueValues()
    {
        var viewer = SearchViewer.Unrestricted;
        var first = new SuggestTermsRequest("", 10, viewer);
        Assert.Same(viewer, first.Viewer);
        Assert.Null(first.SessionToken);
        Assert.Null(first.Cursor);
        var next = new SuggestTermsRequest("invo", 10, viewer, "session/+==", "cursor ?=");
        Assert.Equal("session/+==", next.SessionToken);
        Assert.Equal("cursor ?=", next.Cursor);
        Assert.Throws<ArgumentException>(() => new SuggestTermsRequest("invo", 10, viewer, "session"));
        Assert.Throws<ArgumentException>(() => new SuggestTermsRequest("invo", 10, viewer, cursor: "cursor"));
        Assert.Throws<ArgumentException>(() => new SuggestTermsRequest("invo", 10, viewer, "", "cursor"));
        Assert.Throws<ArgumentNullException>(() => new SuggestTermsRequest(null!, 10, viewer));
        var expires = DateTimeOffset.Parse("2030-01-01T12:05:00Z");
        var response = new SuggestTermsResponse("session/+==", expires,
            [new("invoice", "term /+=", 3)], true, "next /+=");
        Assert.Equal(expires, response.ExpiresAt);
        Assert.Equal(next.SessionToken, response.SessionToken);
        Assert.Equal("invoice", response.Suggestions[0].Term);
        Assert.Equal("term /+=", response.Suggestions[0].TermToken);
        Assert.Equal(3, response.Suggestions[0].DocumentCount);
        Assert.Throws<ArgumentNullException>(() => new SuggestTermsRequest("invo", 10, null!));
        Assert.True(response.HasMore);
        Assert.Equal("next /+=", response.NextCursor);
    }

    [Fact]
    public void Viewer_IsUnrestrictedOrOnePositiveUserWithBoundedPositiveGroups()
    {
        Assert.Null(SearchViewer.Unrestricted.UserId);
        Assert.Empty(SearchViewer.Unrestricted.GroupIds);
        var groups = new long[] { 7, long.MaxValue };
        var viewer = new SearchViewer(long.MaxValue, groups);
        groups[0] = -1;
        Assert.Equal(long.MaxValue, viewer.UserId);
        Assert.Equal(new long[] { 7, long.MaxValue }, viewer.GroupIds);
        Assert.Empty(new SearchViewer(1, []).GroupIds);
        var many = Enumerable.Range(1, 1001).Select(id => (long)id).ToArray();
        Assert.Equal(1000, new SearchViewer(1, many[..1000]).GroupIds.Count);
        Assert.Throws<ArgumentException>(() => new SearchViewer(1, many));
        Assert.Throws<ArgumentOutOfRangeException>(() => new SearchViewer(0, []));
        Assert.Throws<ArgumentException>(() => new SearchViewer(1, [0]));
        Assert.Throws<ArgumentNullException>(() => new SearchViewer(1, null!));
    }

    [Fact]
    public void Support_RequiresTokensAndRetainsCandidateIdsAndPagination()
    {
        var request = new SuggestionSupportRequest("session", "term", 50, "cursor");
        Assert.Equal("session", request.SessionToken);
        Assert.Equal("term", request.TermToken);
        Assert.Equal("cursor", request.Cursor);
        Assert.Null(new SuggestionSupportRequest("s", "t", 1).Cursor);
        Assert.Throws<ArgumentNullException>(() => new SuggestionSupportRequest(null!, "t", 1));
        Assert.Throws<ArgumentNullException>(() => new SuggestionSupportRequest("s", null!, 1));
        Assert.Throws<ArgumentException>(() => new SuggestionSupportRequest("", "t", 1));
        Assert.Throws<ArgumentException>(() => new SuggestionSupportRequest("s", "", 1));
        Assert.Throws<ArgumentException>(() => new SuggestionSupportRequest("s", "t", 1, ""));
        Assert.Throws<ArgumentException>(() => new SuggestionSupportRequest("s", new string('t', 4097), 1));
        var response = new SuggestionSupportResponse([long.MaxValue, 42], false, null);
        Assert.Equal(new long[] { long.MaxValue, 42 }, response.RootDocumentIds);
        Assert.False(response.HasMore);
        Assert.Null(response.NextCursor);
    }

    [Theory]
    [InlineData(CandidateCountRelation.Exact)]
    [InlineData(CandidateCountRelation.AtLeast)]
    public void Candidates_PreserveServiceOrderAbsoluteRanksOptionalScoresAndCounts(CandidateCountRelation relation)
    {
        var response = new SearchCandidatesResponse(
            [new(long.MaxValue, 1001), new(42, 1002, 2.4)], true, "opaque /+=", new(long.MaxValue, relation));
        Assert.Equal(new long[] { long.MaxValue, 42 }, response.Hits.Select(hit => hit.RootDocumentId));
        Assert.Equal(new long[] { 1001, 1002 }, response.Hits.Select(hit => hit.CandidateRank));
        Assert.Null(response.Hits[0].Score);
        Assert.Equal(2.4, response.Hits[1].Score);
        Assert.True(response.HasMore);
        Assert.Equal("opaque /+=", response.NextCursor);
        Assert.Equal(long.MaxValue, response.CandidateCount!.Value);
        Assert.Equal(relation, response.CandidateCount.Relation);
        var empty = new SearchCandidatesResponse([], false, null);
        Assert.Empty(empty.Hits);
        Assert.Null(empty.CandidateCount);
        Assert.Null(empty.NextCursor);
        Assert.NotEqual(empty, empty with { CandidateCount = new(0, CandidateCountRelation.Exact) });
    }

    [Fact]
    public void Highlights_RequireDistinctPositiveIdsAndSnapshotInput()
    {
        long[] ids = [long.MaxValue, 42];
        var request = new GetHighlightsRequest(SearchMode.Text, "invoice", ids);
        ids[0] = 0;
        Assert.Equal(long.MaxValue, request.RootDocumentIds[0]);
        Assert.Throws<ArgumentNullException>(() => new GetHighlightsRequest(SearchMode.Text, null!, [42]));
        Assert.Throws<ArgumentNullException>(() => new GetHighlightsRequest(SearchMode.Text, "", null!));
        Assert.Throws<ArgumentException>(() => new GetHighlightsRequest(SearchMode.Text, "", []));
        Assert.Throws<ArgumentException>(() => new GetHighlightsRequest(SearchMode.Text, "", [0]));
        Assert.Throws<ArgumentException>(() => new GetHighlightsRequest(SearchMode.Text, "", [42, 42]));
        Assert.Throws<ArgumentException>(() => new GetHighlightsRequest(SearchMode.Text, "", Enumerable.Range(1, 101).Select(x => (long)x).ToArray()));
        Assert.Equal(100, new GetHighlightsRequest(SearchMode.Text, "", Enumerable.Range(1, 100).Select(x => (long)x).ToArray()).RootDocumentIds.Count);
        var response = new GetHighlightsResponse([new(long.MaxValue, new("", "<em>invoice</em>")), new(42, new())]);
        Assert.Equal(long.MaxValue, response.Hits[0].RootDocumentId);
        Assert.Equal("", response.Hits[0].Highlights.Content);
        Assert.Equal("<em>invoice</em>", response.Hits[0].Highlights.Notes);
        Assert.Null(response.Hits[1].Highlights.Content);
        Assert.Null(response.Hits[1].Highlights.Notes);
    }

    [Fact]
    public void UnknownModesAndSortValues_AreRejected()
    {
        Assert.Throws<ArgumentOutOfRangeException>(() => new SearchCandidatesRequest((SearchMode)99, 1, ""));
        Assert.Throws<ArgumentOutOfRangeException>(() => new GetHighlightsRequest((SearchMode)99, "", [42]));
        Assert.Throws<ArgumentOutOfRangeException>(() => new SearchSort((SearchSortField)99, SearchSortDirection.Asc));
        Assert.Throws<ArgumentOutOfRangeException>(() => new SearchSort(SearchSortField.Relevance, (SearchSortDirection)99));
        foreach (var field in Enum.GetValues<SearchSortField>())
        foreach (var direction in Enum.GetValues<SearchSortDirection>())
            Assert.Equal(field, new SearchSort(field, direction).Field);
    }
}
