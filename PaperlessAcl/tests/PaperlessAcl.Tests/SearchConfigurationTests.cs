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
		["Acl:Search:BaseUrl"] = url,
		["Acl:Search:RequestTimeout"] = timeout,
		["Acl:Search:MaxResponseBytes"] = bytes
	  }).Build();

  [Theory]
  [InlineData(null)]
  [InlineData("")]
  [InlineData("relative/path")]
  [InlineData("ftp://example.com")]
  [InlineData("https://user:secret@example.com/")]
  [InlineData("https://example.com/?token=secret")]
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
  [InlineData("00:00:00", "1")]
  [InlineData("00:05:00.001", "1")]
  [InlineData("not-a-time", "1")]
  [InlineData("00:00:01", "0")]
  [InlineData("00:00:01", "67108865")]
  [InlineData("00:00:01", "invalid")]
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

  [Fact]
  public async Task Configured_service_identity_adds_a_bearer_token_to_search_requests()
  {
	var config = new ConfigurationBuilder().AddInMemoryCollection(new Dictionary<string, string?>
	{
	  ["Acl:Search:BaseUrl"] = "https://search.invalid/",
	  ["Acl:Search:Authentication:Enabled"] = "true",
	  ["Acl:Search:Authentication:TokenEndpoint"] = "https://issuer.invalid/token",
	  ["Acl:Search:Authentication:ClientId"] = "paperless-acl-search",
	  ["Acl:Search:Authentication:ClientSecret"] = "test-secret",
	  ["Acl:Search:Authentication:Scope"] = "search.query",
	}).Build();
	var services = new ServiceCollection();
	services.AddLogging();
	var search = new Handler { ReturnValid = true };
	services.AddSearchAcl(config).ConfigurePrimaryHttpMessageHandler(() => search);
	services.AddHttpClient("PaperlessAcl.Search.Token").ConfigurePrimaryHttpMessageHandler(() => new TokenHandler());
	using var provider = services.BuildServiceProvider();
	var adapter = provider.GetRequiredService<ISearchAclAdapter>();
	var result = await adapter.SearchCandidatesAsync(new(SearchMode.Text, 1, ""), Guid.NewGuid());
	Assert.True(result.IsSuccess);
	Assert.Equal("Bearer test-token", search.Authorization);
  }

  [Theory]
  [InlineData("[]")]
  [InlineData("null")]
  [InlineData("not-json")]
  [InlineData("{\"access_token\":\"test-token\",\"token_type\":\"Basic\"}")]
  [InlineData("{\"access_token\":\"bad\\r\\ntoken\",\"token_type\":\"Bearer\"}")]
  public async Task Malformed_identity_response_fails_without_calling_search(string body)
  {
	var config = new ConfigurationBuilder().AddInMemoryCollection(new Dictionary<string, string?>
	{
	  ["Acl:Search:BaseUrl"] = "https://search.invalid/",
	  ["Acl:Search:Authentication:Enabled"] = "true",
	  ["Acl:Search:Authentication:TokenEndpoint"] = "https://issuer.invalid/token",
	  ["Acl:Search:Authentication:ClientId"] = "paperless-acl-search",
	  ["Acl:Search:Authentication:ClientSecret"] = "test-secret",
	  ["Acl:Search:Authentication:Scope"] = "search.query",
	}).Build();
	var services = new ServiceCollection();
	services.AddLogging();
	var search = new Handler { ReturnValid = true };
	services.AddSearchAcl(config).ConfigurePrimaryHttpMessageHandler(() => search);
	services.AddHttpClient("PaperlessAcl.Search.Token").ConfigurePrimaryHttpMessageHandler(() => new TokenHandler(body));
	using var provider = services.BuildServiceProvider();
	var result = await provider.GetRequiredService<ISearchAclAdapter>().SearchCandidatesAsync(new(SearchMode.Text, 1, ""), Guid.NewGuid());
	Assert.False(result.IsSuccess);
	Assert.Equal(SearchErrorKind.TransportFailure, result.Error!.Kind);
	Assert.Equal(0, search.Calls);
  }

  [Fact]
  public async Task Identity_provider_failure_does_not_send_search_request_or_leak_secrets()
  {
	var config = new ConfigurationBuilder().AddInMemoryCollection(new Dictionary<string, string?>
	{
	  ["Acl:Search:BaseUrl"] = "https://search.invalid/",
	  ["Acl:Search:Authentication:Enabled"] = "true",
	  ["Acl:Search:Authentication:TokenEndpoint"] = "https://issuer.invalid/token",
	  ["Acl:Search:Authentication:ClientId"] = "paperless-acl-search",
	  ["Acl:Search:Authentication:ClientSecret"] = "private-test-secret",
	  ["Acl:Search:Authentication:Scope"] = "search.query",
	}).Build();
	var services = new ServiceCollection();
	services.AddLogging();
	var search = new Handler { ReturnValid = true };
	services.AddSearchAcl(config).ConfigurePrimaryHttpMessageHandler(() => search);
	services.AddHttpClient("PaperlessAcl.Search.Token")
		.ConfigurePrimaryHttpMessageHandler(() => new TokenHandler("private-test-secret", HttpStatusCode.ServiceUnavailable));
	using var provider = services.BuildServiceProvider();
	var result = await provider.GetRequiredService<ISearchAclAdapter>().SearchCandidatesAsync(new(SearchMode.Text, 1, ""), Guid.NewGuid());
	Assert.False(result.IsSuccess);
	Assert.Equal(SearchErrorKind.TransportFailure, result.Error!.Kind);
	Assert.DoesNotContain("private-test-secret", result.Error.ToString());
	Assert.Equal(0, search.Calls);
  }

  private sealed class TokenHandler(string? body = null, HttpStatusCode status = HttpStatusCode.OK) : HttpMessageHandler
  {
	protected override Task<HttpResponseMessage> SendAsync(HttpRequestMessage request, CancellationToken cancellationToken) =>
		Task.FromResult(new HttpResponseMessage(status)
		{ Content = new StringContent(body ?? "{\"access_token\":\"test-token\",\"token_type\":\"Bearer\",\"expires_in\":60}", Encoding.UTF8, "application/json") });
  }
}
