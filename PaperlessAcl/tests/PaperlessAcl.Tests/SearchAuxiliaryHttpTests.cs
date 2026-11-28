using System.Net;
using System.Text;
using System.Text.Json.Nodes;
using PaperlessAcl.Search;

namespace PaperlessAcl.Tests;

public sealed class SearchAuxiliaryHttpTests
{
    private static readonly Guid Correlation = Guid.Parse("16c915c4-fc7a-41cf-95dd-5c8768765510");
    private const string Suggestions = """{"sessionToken":" session /+= ","expiresAt":"2030-01-01T12:05:00Z","suggestions":[{"term":"invoice","termToken":" token /+= ","documentCount":2},{"term":"invoices","termToken":"second","documentCount":1}],"hasMore":true,"nextCursor":" next /+= "}""";
    private const string Support = """{"rootDocumentIds":[42,9223372036854775807],"hasMore":true,"nextCursor":" next /+= "}""";
    private const string Highlights = """{"hits":[{"rootDocumentId":9223372036854775807,"highlights":{"content":"","notes":"<em>invoice</em>"}},{"rootDocumentId":42,"highlights":{}}]}""";

    [Fact]
    public async Task LargeSessionTokenSurvivesHttpAdapterAndBothFollowUpOperations()
    {
        var token = new string('s', 32768);
        var response = JsonNode.Parse(Suggestions)!;
        response["sessionToken"] = token;
        using var firstHandler = ValidHandler("/api/v1/search/suggestions",
            """{"prefix":"invo","limit":10,"viewer":{"userId":3,"groupIds":[7]}}""", response.ToJsonString());
        using var firstClient = Client(firstHandler);
        var first = await new SearchHttpAdapter(firstClient).SuggestTermsAsync(new("invo", 10, new(3, [7])), Correlation);
        Assert.True(first.IsSuccess);
        var page = Assert.IsType<SuggestTermsResponse>(first.Value);
        Assert.Equal(token, page.SessionToken);
        Assert.Equal(2, page.Suggestions[0].DocumentCount);
        Assert.True(page.HasMore);
        Assert.Equal(" next /+= ", page.NextCursor);

        var expected = JsonNode.Parse("""{"prefix":"invo","limit":10,"viewer":{"userId":3,"groupIds":[7]},"sessionToken":"","cursor":" next /+= "}""")!;
        expected["sessionToken"] = page.SessionToken;
        using var nextHandler = ValidHandler("/api/v1/search/suggestions", expected.ToJsonString(), response.ToJsonString());
        using var nextClient = Client(nextHandler);
        var next = await new SearchHttpAdapter(nextClient).SuggestTermsAsync(
            new("invo", 10, new(3, [7]), page.SessionToken, page.NextCursor), Correlation);
        Assert.True(next.IsSuccess);
        Assert.Equal(token, Assert.IsType<SuggestTermsResponse>(next.Value).SessionToken);

        expected = JsonNode.Parse("""{"sessionToken":"","termToken":" token /+= ","limit":10,"cursor":" next /+= "}""")!;
        expected["sessionToken"] = page.SessionToken;
        using var supportHandler = ValidHandler("/api/v1/search/suggestions/supporting-documents", expected.ToJsonString(), Support);
        using var supportClient = Client(supportHandler);
        var support = await new SearchHttpAdapter(supportClient).GetSuggestionSupportAsync(
            new(page.SessionToken, page.Suggestions[0].TermToken, 10, page.NextCursor), Correlation);
        Assert.True(support.IsSuccess);
        Assert.Equal(" next /+= ", Assert.IsType<SuggestionSupportResponse>(support.Value).NextCursor);
        Assert.Equal(1, firstHandler.Calls);
        Assert.Equal(1, nextHandler.Calls);
        Assert.Equal(1, supportHandler.Calls);
    }

    [Theory]
    [InlineData(false)]
    [InlineData(true)]
    public async Task Suggestions_PreserveRequestAndResponse(bool continuation)
    {
        var expected = continuation
            ? """{"prefix":"invo","limit":10,"viewer":{"userId":3,"groupIds":[7]},"sessionToken":" session /+= ","cursor":" cursor /+= "}"""
            : """{"prefix":"invo","limit":10,"viewer":{"userId":3,"groupIds":[7]}}""";
        using var handler = ValidHandler("/api/v1/search/suggestions", expected, Suggestions);
        using var client = Client(handler);
        var request = new SuggestTermsRequest("invo", 10, new(3, [7]), continuation ? " session /+= " : null, continuation ? " cursor /+= " : null);
        var result = await new SearchHttpAdapter(client).SuggestTermsAsync(request, Correlation);
        Assert.True(result.IsSuccess);
        var value = Assert.IsType<SuggestTermsResponse>(result.Value);
        Assert.Equal(" session /+= ", value.SessionToken);
        Assert.Equal(new DateTimeOffset(2030, 1, 1, 12, 5, 0, TimeSpan.Zero), value.ExpiresAt);
        Assert.Equal(new[] { new TermSuggestion("invoice", " token /+= ", 2), new TermSuggestion("invoices", "second", 1) }, value.Suggestions);
        Assert.True(value.HasMore);
        Assert.Equal(" next /+= ", value.NextCursor);
        Assert.Equal(1, handler.Calls);
    }

    [Theory]
    [InlineData(false)]
    [InlineData(true)]
    public async Task SupportingDocuments_PreserveCandidateIdsAndPagination(bool continuation)
    {
        var expected = continuation
            ? """{"sessionToken":" session /+= ","termToken":" token /+= ","limit":10,"cursor":" cursor /+= "}"""
            : """{"sessionToken":" session /+= ","termToken":" token /+= ","limit":10}""";
        using var handler = ValidHandler("/api/v1/search/suggestions/supporting-documents", expected, Support);
        using var client = Client(handler);
        var result = await new SearchHttpAdapter(client).GetSuggestionSupportAsync(
            new(" session /+= ", " token /+= ", 10, continuation ? " cursor /+= " : null), Correlation);
        Assert.True(result.IsSuccess);
        var value = Assert.IsType<SuggestionSupportResponse>(result.Value);
        Assert.Equal(new long[] { 42, long.MaxValue }, value.RootDocumentIds);
        Assert.True(value.HasMore);
        Assert.Equal(" next /+= ", value.NextCursor);
        Assert.Equal(1, handler.Calls);
    }

    [Theory]
    [InlineData(SearchMode.Text, "TEXT")]
    [InlineData(SearchMode.Title, "TITLE")]
    [InlineData(SearchMode.Advanced, "ADVANCED")]
    public async Task Highlights_PreserveIdsAndPresentEmptyOrAbsentFields(SearchMode mode, string wire)
    {
        var expected = """{"mode":"TEXT","queryText":"invoice","rootDocumentIds":[9223372036854775807,42]}""";
        var node = JsonNode.Parse(expected)!;
        node["mode"] = wire;
        using var handler = ValidHandler("/api/v1/search/highlights", node.ToJsonString(), Highlights);
        using var client = Client(handler);
        var result = await new SearchHttpAdapter(client).GetHighlightsAsync(new(mode, "invoice", [long.MaxValue, 42]), Correlation);
        Assert.True(result.IsSuccess);
        var value = Assert.IsType<GetHighlightsResponse>(result.Value);
        Assert.Equal(new long[] { long.MaxValue, 42 }, value.Hits.Select(hit => hit.RootDocumentId));
        Assert.Equal("", value.Hits[0].Highlights.Content);
        Assert.Equal("<em>invoice</em>", value.Hits[0].Highlights.Notes);
        Assert.Null(value.Hits[1].Highlights.Content);
        Assert.Null(value.Hits[1].Highlights.Notes);
        Assert.Throws<ArgumentOutOfRangeException>(() => new GetHighlightsRequest(SearchMode.MoreLike, "invoice", [42]));
        Assert.Equal(1, handler.Calls);
    }

    [Theory]
    [InlineData(0)]
    [InlineData(1)]
    [InlineData(2)]
    public async Task EmptyResults_AcceptAbsentAndMismatchedCorrelationEcho(int operation)
    {
        var json = operation switch
        {
            0 => """{"sessionToken":"s","expiresAt":"2030-01-01T12:05:00Z","suggestions":[],"hasMore":false,"nextCursor":null}""",
            1 => """{"rootDocumentIds":[],"hasMore":false,"nextCursor":null}""",
            _ => """{"hits":[]}"""
        };
        foreach (var echo in new[] { null, "aaaaaaaa-aaaa-aaaa-aaaa-aaaaaaaaaaaa" })
        {
            using var handler = new Handler((_, _) =>
            {
                var response = Response(json);
                if (echo is not null) response.Headers.Add("X-Correlation-Id", echo);
                return Task.FromResult(response);
            });
            using var client = Client(handler);
            var result = await Invoke(new(client), operation);
            Assert.True(result.Success);
            switch (result.Value)
            {
                case SuggestTermsResponse suggestions:
                    Assert.Empty(suggestions.Suggestions);
                    Assert.False(suggestions.HasMore);
                    Assert.Null(suggestions.NextCursor);
                    break;
                case SuggestionSupportResponse support:
                    Assert.Empty(support.RootDocumentIds);
                    Assert.False(support.HasMore);
                    Assert.Null(support.NextCursor);
                    break;
                case GetHighlightsResponse highlights:
                    Assert.Empty(highlights.Hits);
                    break;
                default: Assert.Fail("Expected a query response."); break;
            }
        }
    }

    [Theory]
    [InlineData(0)]
    [InlineData(1)]
    [InlineData(2)]
    public async Task MalformedOrIncompatibleSuccess_IsExplicitFailure(int operation)
    {
        var incompatible = operation switch
        {
            0 => Suggestions.Replace("\"termToken\":\"second\"", "\"termToken\":null"),
            1 => Support.Replace("9223372036854775807", "42"),
            _ => Highlights.Replace("\"content\":\"\"", "\"content\":null")
        };
        foreach (var json in new[] { "{", "{}", "null", incompatible })
        {
            using var handler = new Handler((_, _) => Task.FromResult(Response(json)));
            using var client = Client(handler);
            AssertFailure(await Invoke(new(client), operation), "SEARCH_INVALID_RESPONSE");
        }
    }

    [Theory]
    [InlineData(0)]
    [InlineData(1)]
    [InlineData(2)]
    public async Task Non200Statuses_AreFailuresWithoutRetriesOrBodyDisclosure(int operation)
    {
        foreach (var status in new[] { 204, 400, 401, 403, 410, 429, 500, 503, 504 })
        {
            using var handler = new Handler((_, _) => Task.FromResult(Response("private body", (HttpStatusCode)status)));
            using var client = Client(handler);
            var result = await Invoke(new(client), operation);
            AssertFailure(result, status == 204 ? "SEARCH_HTTP_ERROR" : "SEARCH_INVALID_ERROR_RESPONSE");
            Assert.Contains(status.ToString(), result.Message);
            Assert.Equal(1, handler.Calls);
        }
    }

    [Theory]
    [InlineData(0)]
    [InlineData(1)]
    [InlineData(2)]
    public async Task TransportErrorsAndNonCallerInterruption_AreSafeFailures(int operation)
    {
        foreach (var exception in new Exception[] { new HttpRequestException("private transport"), new IOException("private I/O"), new OperationCanceledException("private interruption") })
        {
            using var handler = new Handler((_, _) => throw exception);
            using var client = Client(handler);
            AssertFailure(await Invoke(new(client), operation), exception is OperationCanceledException ? "SEARCH_REQUEST_INTERRUPTED" : "SEARCH_TRANSPORT_ERROR");
            Assert.Equal(1, handler.Calls);
        }
    }

    [Theory]
    [InlineData(0)]
    [InlineData(1)]
    [InlineData(2)]
    public async Task CallerCancellation_PropagatesAndPreCanceledCallsDoNotSend(int operation)
    {
        using var source = new CancellationTokenSource();
        using var handler = new Handler((_, ct) =>
        {
            source.Cancel();
            Assert.True(ct.IsCancellationRequested);
            ct.ThrowIfCancellationRequested();
            throw new InvalidOperationException("Expected cancellation.");
        });
        using var client = Client(handler);
        var adapter = new SearchHttpAdapter(client);
        var exception = await Assert.ThrowsAnyAsync<OperationCanceledException>(() => Invoke(adapter, operation, source.Token));
        Assert.Equal(source.Token, exception.CancellationToken);
        await Assert.ThrowsAnyAsync<OperationCanceledException>(() => Invoke(adapter, operation, source.Token));
        Assert.Equal(1, handler.Calls);
    }

    private static Handler ValidHandler(string path, string expected, string response) => new(async (request, ct) =>
    {
        Assert.Equal(HttpMethod.Post, request.Method);
        Assert.Equal("https://search.invalid" + path, request.RequestUri!.AbsoluteUri);
        Assert.Equal("application/json", request.Content!.Headers.ContentType!.MediaType);
        Assert.Equal("utf-8", request.Content.Headers.ContentType.CharSet);
        Assert.Equal(Correlation.ToString("D"), Assert.Single(request.Headers.GetValues("X-Correlation-Id")));
        Assert.True(ct.CanBeCanceled);
        Assert.True(JsonNode.DeepEquals(JsonNode.Parse(expected), JsonNode.Parse(await request.Content.ReadAsStringAsync(ct))));
        return Response(response);
    });

    private sealed record Observation(bool Success, object? Value, string? Code, string? Message, bool Retryable, int Attempts);
    private static Observation Observe<T>(SearchResult<T> result) => new(result.IsSuccess, result.Value, result.ErrorCode, result.ErrorMessage, result.IsRetryable, result.Attempts);
    private static async Task<Observation> Invoke(SearchHttpAdapter adapter, int operation, CancellationToken ct = default) => operation switch
    {
        0 => Observe(await adapter.SuggestTermsAsync(new("invo", 10, SearchViewer.Unrestricted), Correlation, ct)),
        1 => Observe(await adapter.GetSuggestionSupportAsync(new("s", "t", 10), Correlation, ct)),
        2 => Observe(await adapter.GetHighlightsAsync(new(SearchMode.Text, "invoice", [42]), Correlation, ct)),
        _ => throw new ArgumentOutOfRangeException(nameof(operation))
    };

    private static void AssertFailure(Observation result, string code)
    {
        Assert.False(result.Success);
        Assert.Null(result.Value);
        Assert.Equal(code, result.Code);
        Assert.Contains(Correlation.ToString("D"), result.Message);
        Assert.DoesNotContain("private", result.Message);
        Assert.False(result.Retryable);
        Assert.Equal(1, result.Attempts);
    }

    private static HttpClient Client(Handler handler) => new(handler) { BaseAddress = new("https://search.invalid/ignored/base/"), Timeout = Timeout.InfiniteTimeSpan };
    private static HttpResponseMessage Response(string json, HttpStatusCode status = HttpStatusCode.OK) =>
        new(status) { Content = new StringContent(json, Encoding.UTF8, "application/json") };
    private sealed class Handler(Func<HttpRequestMessage, CancellationToken, Task<HttpResponseMessage>> send) : HttpMessageHandler
    {
        public int Calls { get; private set; }
        protected override Task<HttpResponseMessage> SendAsync(HttpRequestMessage request, CancellationToken ct)
        {
            Calls++;
            return send(request, ct);
        }
    }
}
