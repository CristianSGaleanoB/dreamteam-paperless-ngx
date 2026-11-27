using System.Net;
using System.Text;
using Microsoft.Extensions.Configuration;
using Microsoft.Extensions.DependencyInjection;
using PaperlessAcl.Search;

namespace PaperlessAcl.Tests;

public sealed class SearchConfigurationTests
{
    private static IConfiguration Config(string? url = "https://search.invalid/base/", string? timeout = null, string? bytes = null) =>
        new ConfigurationBuilder().AddInMemoryCollection(new Dictionary<string, string?>
        {
            ["Acl:Search:BaseUrl"] = url, ["Acl:Search:RequestTimeout"] = timeout,
            ["Acl:Search:MaxResponseBytes"] = bytes
        }).Build();

    [Theory]
    [InlineData(null)] [InlineData("")] [InlineData("relative/path")] [InlineData("ftp://example.com")]
    [InlineData("https://user:secret@example.com/")] [InlineData("https://example.com/?token=secret")]
    [InlineData("https://example.com/#fragment")]
    public void InvalidUrl_FailsAtRegistrationWithoutExposingValues(string? url)
    {
        var ex = Assert.Throws<ArgumentException>(() => new ServiceCollection().AddSearchAcl(Config(url)));
        Assert.DoesNotContain("secret", ex.Message);
    }

    [Theory]
    [InlineData("00:00:00.001", "1")]
    [InlineData("00:05:00", "67108864")]
    [InlineData(null, null)]
    public void ValidBoundaries_AreAccepted(string? timeout, string? bytes) =>
        new ServiceCollection().AddSearchAcl(Config(timeout: timeout, bytes: bytes));

    [Theory]
    [InlineData("00:00:00", "1")] [InlineData("00:05:00.001", "1")]
    [InlineData("not-a-time", "1")] [InlineData("00:00:01", "0")]
    [InlineData("00:00:01", "67108865")] [InlineData("00:00:01", "invalid")]
    public void InvalidBudgets_FailAtRegistration(string timeout, string bytes) =>
        Assert.Throws<ArgumentException>(() => new ServiceCollection().AddSearchAcl(Config(timeout: timeout, bytes: bytes)));

    [Fact]
    public async Task ExplicitRegistration_ResolvesTypedClientAndHonorsOptions()
    {
        var services = new ServiceCollection();
        services.AddLogging();
        var handler = new Handler();
        services.AddSearchAcl(Config(timeout: "00:00:03", bytes: "64"))
            .ConfigurePrimaryHttpMessageHandler(() => handler);
        using var provider = services.BuildServiceProvider(new ServiceProviderOptions { ValidateOnBuild = true, ValidateScopes = true });
        var factory = provider.GetRequiredService<IHttpClientFactory>();
        using var client = factory.CreateClient("PaperlessAcl.Search");
        Assert.Equal(new Uri("https://search.invalid/base/"), client.BaseAddress);
        Assert.Equal(Timeout.InfiniteTimeSpan, client.Timeout);
        var adapter = Assert.IsType<SearchHttpAdapter>(provider.GetRequiredService<ISearchAclAdapter>());
        var result = await adapter.SearchCandidatesAsync(new(SearchMode.Text, 1, ""), Guid.NewGuid());
        Assert.False(result.IsSuccess);
        Assert.Equal(SearchErrorKind.ResponseTooLarge, result.Error!.Kind);
        Assert.Equal(1, handler.Calls);
        Assert.Equal("https://search.invalid/api/v1/search/candidates", handler.Uri!.AbsoluteUri);
        Assert.Null(handler.Authorization);
        handler.ReturnValid = true;
        var success = await adapter.SearchCandidatesAsync(new(SearchMode.Text, 1, ""), Guid.NewGuid());
        Assert.True(success.IsSuccess);
        Assert.Empty(success.Value!.Hits);
    }

    private sealed class Handler : HttpMessageHandler
    {
        public bool ReturnValid { get; set; }
        public int Calls { get; private set; }
        public Uri? Uri { get; private set; }
        public string? Authorization { get; private set; }
        protected override Task<HttpResponseMessage> SendAsync(HttpRequestMessage request, CancellationToken cancellationToken)
        {
            Calls++;
            Uri = request.RequestUri;
            Authorization = request.Headers.Authorization?.ToString();
            return Task.FromResult(new HttpResponseMessage(HttpStatusCode.OK)
            { Content = new StringContent(ReturnValid ? "{\"hits\":[],\"hasMore\":false,\"nextCursor\":null}" : new string('x', 65), Encoding.UTF8, "application/json") });
        }
    }
}
