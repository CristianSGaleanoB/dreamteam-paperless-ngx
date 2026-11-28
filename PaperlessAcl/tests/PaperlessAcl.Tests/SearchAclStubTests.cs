using PaperlessAcl.Search;

namespace PaperlessAcl.Tests;

public sealed class SearchAclStubTests
{
    [Fact]
    public async Task EveryQuery_ReturnsExplicitNonRetryableFailure()
    {
        ISearchAclAdapter adapter = new SearchAclAdapterStub();
        var correlationId = Guid.NewGuid();
        AssertNotImplemented(await adapter.SearchCandidatesAsync(new(SearchMode.Text, 25, "invoice"), correlationId));
        AssertNotImplemented(await adapter.SuggestTermsAsync(new("invo", 10, SearchViewer.Unrestricted), correlationId));
        AssertNotImplemented(await adapter.GetSuggestionSupportAsync(new("session", "term", 10), correlationId));
        AssertNotImplemented(await adapter.GetHighlightsAsync(new(SearchMode.Text, "invoice", [42]), correlationId));
    }

    [Fact]
    public async Task EveryQuery_HonorsCancellation()
    {
        ISearchAclAdapter adapter = new SearchAclAdapterStub();
        using var source = new CancellationTokenSource();
        source.Cancel();
        var token = source.Token;
        var correlationId = Guid.NewGuid();
        await Assert.ThrowsAnyAsync<OperationCanceledException>(() => adapter.SearchCandidatesAsync(new(SearchMode.Text, 25, ""), correlationId, token));
        await Assert.ThrowsAnyAsync<OperationCanceledException>(() => adapter.SuggestTermsAsync(new("", 10, SearchViewer.Unrestricted), correlationId, token));
        await Assert.ThrowsAnyAsync<OperationCanceledException>(() => adapter.GetSuggestionSupportAsync(new("s", "t", 10), correlationId, token));
        await Assert.ThrowsAnyAsync<OperationCanceledException>(() => adapter.GetHighlightsAsync(new(SearchMode.Text, "", [42]), correlationId, token));
    }

    private static void AssertNotImplemented<T>(SearchResult<T> result)
    {
        Assert.False(result.IsSuccess);
        Assert.Null(result.Value);
        Assert.Equal("SEARCH_NOT_IMPLEMENTED", result.ErrorCode);
        Assert.False(result.IsRetryable);
        Assert.Equal(0, result.Attempts);
    }
}
