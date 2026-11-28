using Microsoft.AspNetCore.Builder;
using Microsoft.AspNetCore.Routing;
using Microsoft.Extensions.DependencyInjection;
using PaperlessAcl.Service;
using PaperlessAcl.Service.Endpoints;
using System.Net;
using System.Text;
using System.Text.Json.Nodes;
using PaperlessAcl.Search;

namespace PaperlessAcl.Tests;

public sealed class SearchHttpAdapterTests
{
    private static readonly Guid Correlation = Guid.Parse("16c915c4-fc7a-41cf-95dd-5c8768765510");
    private const string Empty = """{"hits":[],"hasMore":false,"nextCursor":null,"candidateCount":{"value":0,"relation":"EXACT"}}""";
    private const string Page = """{"hits":[{"rootDocumentId":9223372036854775807,"candidateRank":51,"score":2.4},{"rootDocumentId":42,"candidateRank":52}],"hasMore":true,"nextCursor":"opaque /+=","candidateCount":{"value":100,"relation":"AT_LEAST"}}""";

    [Theory]
    [InlineData(SearchMode.Text, "TEXT")]
    [InlineData(SearchMode.Title, "TITLE")]
    [InlineData(SearchMode.Advanced, "ADVANCED")]
    [InlineData(SearchMode.MoreLike, "MORE_LIKE")]
    public async Task Candidates_SendCanonicalRequestAndPreserveResponse(SearchMode mode, string wire)
    {
        using var handler = new Handler(async (request, ct) =>
        {
            Assert.Equal(HttpMethod.Post, request.Method);
            Assert.Equal("https://search.invalid/api/v1/search/candidates", request.RequestUri!.AbsoluteUri);
            Assert.Equal("application/json", request.Content!.Headers.ContentType!.MediaType);
            Assert.Equal(Correlation.ToString("D"), Assert.Single(request.Headers.GetValues("X-Correlation-Id")));
            Assert.True(ct.CanBeCanceled);
            var body = JsonNode.Parse(await request.Content.ReadAsStringAsync(ct))!.AsObject();
            Assert.Equal(wire, body["mode"]!.GetValue<string>());
            Assert.Equal(25, body["limit"]!.GetValue<int>());
            Assert.Equal("cursor /+=", body["cursor"]!.GetValue<string>());
            if (mode == SearchMode.MoreLike)
            {
                Assert.Equal(4, body.Count);
                Assert.Equal(long.MaxValue, body["seedRootDocumentId"]!.GetValue<long>());
                Assert.False(body.ContainsKey("queryText"));
                Assert.False(body.ContainsKey("sort"));
            }
            else
            {
                Assert.Equal(5, body.Count);
                Assert.Equal("invoice", body["queryText"]!.GetValue<string>());
                Assert.Equal("CREATED", body["sort"]!["field"]!.GetValue<string>());
                Assert.Equal("DESC", body["sort"]!["direction"]!.GetValue<string>());
                Assert.False(body.ContainsKey("seedRootDocumentId"));
            }
            return Response(Page);
        });
        using var client = Client(handler);
        var query = mode == SearchMode.MoreLike
            ? new SearchCandidatesRequest(mode, 25, seedRootDocumentId: long.MaxValue, cursor: "cursor /+=")
            : new SearchCandidatesRequest(mode, 25, "invoice", cursor: "cursor /+=", sort: new(SearchSortField.Created, SearchSortDirection.Desc));
        var result = await new SearchHttpAdapter(client).SearchCandidatesAsync(query, Correlation);
        Assert.True(result.IsSuccess);
        Assert.Equal(1, result.Attempts);
        var value = Assert.IsType<SearchCandidatesResponse>(result.Value);
        Assert.Equal(new long[] { long.MaxValue, 42 }, value.Hits.Select(hit => hit.RootDocumentId));
        Assert.Equal(new long[] { 51, 52 }, value.Hits.Select(hit => hit.CandidateRank));
        Assert.Equal(2.4, value.Hits[0].Score);
        Assert.Null(value.Hits[1].Score);
        Assert.Equal(new CandidateCount(100, CandidateCountRelation.AtLeast), value.CandidateCount);
        Assert.True(value.HasMore);
        Assert.Equal("opaque /+=", value.NextCursor);
        Assert.Equal(1, handler.Calls);
    }

    [Theory]
    [InlineData(null)]
    [InlineData("16c915c4-fc7a-41cf-95dd-5c8768765510")]
    [InlineData("aaaaaaaa-aaaa-aaaa-aaaa-aaaaaaaaaaaa")]
    public async Task EmptyResponse_DoesNotRequireMatchingCorrelationEcho(string? echo)
    {
        using var handler = new Handler((request, _) =>
        {
            Assert.Equal(Correlation.ToString("D"), Assert.Single(request.Headers.GetValues("X-Correlation-Id")));
            var response = Response(Empty);
            if (echo is not null) response.Headers.Add("X-Correlation-Id", echo);
            return Task.FromResult(response);
        });
        using var client = Client(handler);
        var result = await new SearchHttpAdapter(client).SearchCandidatesAsync(new(SearchMode.Text, 1, ""), Correlation);
        Assert.True(result.IsSuccess);
        Assert.Empty(result.Value!.Hits);
        Assert.False(result.Value.HasMore);
        Assert.Null(result.Value.NextCursor);
        Assert.Equal(new CandidateCount(0, CandidateCountRelation.Exact), result.Value.CandidateCount);
    }

    [Theory]
    [InlineData("{")]
    [InlineData("{}")]
    [InlineData("null")]
    [InlineData("{\"hits\":[],\"hasMore\":true,\"nextCursor\":null}")]
    public async Task InvalidSuccess_ReturnsDistinctFailure(string json)
    {
        using var handler = new Handler((_, _) => Task.FromResult(Response(json)));
        using var client = Client(handler);
        var result = await new SearchHttpAdapter(client).SearchCandidatesAsync(new(SearchMode.Text, 1, ""), Correlation);
        AssertFailure(result, "SEARCH_INVALID_RESPONSE");
    }

    [Theory]
    [InlineData(400)]
    [InlineData(401)]
    [InlineData(403)]
    [InlineData(410)]
    [InlineData(429)]
    [InlineData(500)]
    [InlineData(503)]
    [InlineData(504)]
    [InlineData(204)]
    public async Task UnexpectedStatus_IsNeverSuccessfulAndDoesNotExposeBody(int status)
    {
        using var handler = new Handler((_, _) => Task.FromResult(Response("private server details", (HttpStatusCode)status)));
        using var client = Client(handler);
        var result = await new SearchHttpAdapter(client).SearchCandidatesAsync(new(SearchMode.Text, 1, ""), Correlation);
        AssertFailure(result, status == 204 ? "SEARCH_HTTP_ERROR" : "SEARCH_INVALID_ERROR_RESPONSE");
        Assert.Contains(status.ToString(), result.ErrorMessage);
        Assert.DoesNotContain("private", result.ErrorMessage);
        Assert.Equal(1, handler.Calls);
    }

    [Theory]
    [InlineData(false)]
    [InlineData(true)]
    public async Task TransportAndNonCallerCancellation_AreSafeFailures(bool interrupted)
    {
        using var handler = new Handler((_, _) => throw (interrupted
            ? new OperationCanceledException("private timeout detail")
            : new HttpRequestException("private transport detail")));
        using var client = Client(handler);
        var result = await new SearchHttpAdapter(client).SearchCandidatesAsync(new(SearchMode.Text, 1, ""), Correlation);
        AssertFailure(result, interrupted ? "SEARCH_REQUEST_INTERRUPTED" : "SEARCH_TRANSPORT_ERROR");
        Assert.DoesNotContain("private", result.ErrorMessage);
    }

    [Fact]
    public async Task CallerCancellation_ReachesHandlerAndPropagates()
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
        var exception = await Assert.ThrowsAnyAsync<OperationCanceledException>(() =>
            new SearchHttpAdapter(client).SearchCandidatesAsync(new(SearchMode.Text, 1, ""), Correlation, source.Token));
        Assert.Equal(source.Token, exception.CancellationToken);
        Assert.Equal(1, handler.Calls);
    }

    [Fact]
    public async Task PreCanceledCall_DoesNotSend()
    {
        using var handler = new Handler((_, _) => throw new InvalidOperationException("Must not send."));
        using var client = Client(handler);
        using var source = new CancellationTokenSource();
        source.Cancel();
        await Assert.ThrowsAnyAsync<OperationCanceledException>(() =>
            new SearchHttpAdapter(client).SearchCandidatesAsync(new(SearchMode.Text, 1, ""), Correlation, source.Token));
        Assert.Equal(0, handler.Calls);
    }

    [Fact]
    public async Task ExistingDevelopmentComposition_HasNoSearchRegistrationOrRoute()
    {
        var builder = WebApplication.CreateBuilder(new WebApplicationOptions { EnvironmentName = "Development" });
        var options = builder.Services.AddHistoricalOcr(builder.Configuration, builder.Environment);
        var g5 = builder.Services.AddOcrConnectorAuthentication(builder.Configuration);
        if (g5) builder.Services.AddOcrConnector(builder.Configuration);
        var comparison = builder.Services.AddOcrComparison(builder.Configuration, g5);
        var reprocess = builder.Services.AddOcrReprocessing(builder.Configuration, g5);
        var intake = builder.Services.AddG4Intake(builder.Configuration, g5);
        await using var app = builder.Build();
        Assert.Null(app.Services.GetService<ISearchAclAdapter>());
        Assert.Null(app.Services.GetService<SearchHttpAdapter>());
        app.MapOcrConnector(g5);
        app.MapOcrComparison(comparison);
        app.MapOcrReprocessing(reprocess);
        app.MapG4Intake(intake);
        app.MapOcrEndpoints(options is not null);
        var routes = ((IEndpointRouteBuilder)app).DataSources.SelectMany(source => source.Endpoints)
            .OfType<RouteEndpoint>().Select(endpoint => endpoint.RoutePattern.RawText ?? "");
        Assert.DoesNotContain(routes, route => route.Contains("search", StringComparison.OrdinalIgnoreCase));
    }

    private static void AssertFailure(SearchResult<SearchCandidatesResponse> result, string code)
    {
        Assert.False(result.IsSuccess);
        Assert.Null(result.Value);
        Assert.Equal(code, result.ErrorCode);
        Assert.False(result.IsRetryable);
        Assert.Equal(1, result.Attempts);
        Assert.Contains(Correlation.ToString("D"), result.ErrorMessage);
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
