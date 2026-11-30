using System.Diagnostics;
using System.Net;
using System.Net.Http.Headers;
using System.Security.Claims;
using System.Security.Cryptography;
using System.Text;
using System.Text.Json;
using System.Text.Json.Nodes;
using System.Text.RegularExpressions;
using Microsoft.AspNetCore.Authentication.JwtBearer;
using Microsoft.AspNetCore.Authorization;
using Microsoft.AspNetCore.Builder;
using Microsoft.AspNetCore.Hosting;
using Microsoft.AspNetCore.Routing;
using Microsoft.Extensions.Configuration;
using Microsoft.Extensions.DependencyInjection;
using Microsoft.Extensions.Logging;
using Microsoft.IdentityModel.JsonWebTokens;
using Microsoft.IdentityModel.Protocols;
using Microsoft.IdentityModel.Protocols.OpenIdConnect;
using Microsoft.IdentityModel.Tokens;
using PaperlessAcl.Search;
using PaperlessAcl.Service;
using PaperlessAcl.Service.Endpoints;

namespace PaperlessAcl.Tests;

public sealed partial class SearchGatewayTests
{
  private const string Path = "/api/v1/search/candidates";
  private const string Authority = "https://keycloak.invalid/realms/ocr-svc6";
  private const string Correlation = "16c915c4-fc7a-41cf-95dd-5c8768765510";
  private const string TextRequest = """{"mode":"TEXT","queryText":"invoice","limit":2}""";
  private const string EmptyPage = """{"hits":[],"hasMore":false,"nextCursor":null}""";

  /// <summary>The address in the plain or JSON console line; stops at whitespace or a closing JSON quote.</summary>
  [GeneratedRegex(@"Now listening on: ([^\s""]+)")]
  private static partial Regex ListeningAddress();

  /// <summary>The error body, the response header and the logs must name one and the same correlation UUID.</summary>
  private static void AssertHeaderMatchesBody(HttpResponseMessage response, JsonElement body)
  {
	var id = body.GetProperty("correlationId").GetGuid();
	Assert.NotEqual(Guid.Empty, id);
	Assert.Equal(id.ToString("D"), Assert.Single(response.Headers.GetValues("X-Correlation-Id")));
  }

  private static Dictionary<string, string?> Settings() => new()
  {
	["Acl:SearchInbound:Enabled"] = "true",
	["Acl:SearchInbound:Authority"] = Authority,
	["Acl:SearchInbound:Audience"] = "paperless-search-acl",
	["Acl:SearchInbound:ClientId"] = "paperless-django-search",
	["Acl:SearchInbound:DispatchScope"] = "search.request",
	["Acl:SearchInbound:ClockSkewSeconds"] = "0",
	["Acl:SearchInbound:MetadataTimeoutSeconds"] = "2",
	["Acl:SearchInbound:RefreshIntervalSeconds"] = "1",
	["Acl:SearchInbound:AutomaticRefreshIntervalSeconds"] = "3600",
	["Acl:Search:Enabled"] = "true",
	["Acl:Search:BaseUrl"] = "https://search.invalid/",
	["Acl:Search:Authentication:Enabled"] = "true",
	["Acl:Search:Authentication:TokenEndpoint"] = "https://issuer.invalid/token",
	["Acl:Search:Authentication:ClientId"] = "paperless-acl-search",
	["Acl:Search:Authentication:ClientSecret"] = "private-test-secret",
	["Acl:Search:Authentication:Scope"] = "search.query"
  };

  private static IConfiguration Config(Dictionary<string, string?> settings) =>
	  new ConfigurationBuilder().AddInMemoryCollection(settings).Build();

  [Fact]
  public async Task Authentication_failure_carries_the_correlation_id_in_header_body_scope_and_summary()
  {
	var logs = new CaptureLogs();
	await using var gateway = await Gateway.Start(_ => Json(HttpStatusCode.OK, EmptyPage), logs: logs);

	using var anonymous = await gateway.Post(TextRequest, bearer: null);

	Assert.Equal(HttpStatusCode.Unauthorized, anonymous.StatusCode);
	using var body = JsonDocument.Parse(await anonymous.Content.ReadAsStringAsync());
	Assert.Equal(Correlation, body.RootElement.GetProperty("correlationId").GetString());
	Assert.Equal(Correlation, Assert.Single(anonymous.Headers.GetValues("X-Correlation-Id")));
	var summary = await logs.WaitFor(entry => entry.IsRequestSummary);
	Assert.Equal(401, summary.State["StatusCode"]);
	Assert.Equal(Correlation, summary.CorrelationId);
  }

  [Theory]
  [InlineData(null)]
  [InlineData("false")]
  public void Switch_off_registers_no_search_client(string? value)
  {
	var settings = Settings();
	settings["Acl:Search:Enabled"] = value;
	var services = new ServiceCollection();
	Assert.False(services.AddSearchGateway(Config(settings), inboundEnabled: true));
	Assert.Empty(services);
  }

  [Fact]
  public void Switch_on_without_inbound_authentication_stops_startup()
  {
	var error = Assert.Throws<InvalidOperationException>(
		() => new ServiceCollection().AddSearchGateway(Config(Settings()), inboundEnabled: false));
	Assert.Contains("Acl:SearchInbound:Enabled", error.Message);
  }

  [Theory]
  [InlineData("Authentication:Enabled", "false")]
  [InlineData("Authentication:ClientSecret", "")]
  [InlineData("Authentication:ClientId", null)]
  [InlineData("Authentication:Scope", null)]
  [InlineData("Authentication:TokenEndpoint", "http://issuer.invalid/token")]
  [InlineData("BaseUrl", null)]
  [InlineData("BaseUrl", "http://search.invalid/")]
  [InlineData("RequestTimeout", "never")]
  public void Switch_on_with_invalid_outbound_configuration_stops_startup(string field, string? value)
  {
	var settings = Settings();
	settings["Acl:Search:" + field] = value;
	var error = Record.Exception(() => new ServiceCollection().AddSearchGateway(Config(settings), inboundEnabled: true));
	Assert.True(error is ArgumentException or InvalidOperationException, $"Unexpected: {error}");
	Assert.DoesNotContain("private-test-secret", error!.Message);
  }

  [Theory]
  [InlineData(false)]
  [InlineData(true)]
  public async Task Route_is_default_off_and_always_carries_the_inbound_policy(bool enabled)
  {
	await using var app = WebApplication.CreateBuilder().Build();
	app.MapSearchGateway(enabled);
	var routes = ((IEndpointRouteBuilder)app).DataSources.SelectMany(source => source.Endpoints).ToArray();
	if (!enabled) { Assert.Empty(routes); return; }
	var mapped = routes.Cast<RouteEndpoint>().ToArray();
	Assert.Equal(new[] { Path, HighlightsPath, SuggestionsPath, SupportPath }.Order(),
		mapped.Select(route => route.RoutePattern.RawText).Order());
	Assert.All(mapped, route =>
	{
	  Assert.Equal(["POST"], route.Metadata.GetMetadata<HttpMethodMetadata>()!.HttpMethods);
	  Assert.Equal(SearchConnectorAuthentication.Policy, Assert.Single(route.Metadata.GetOrderedMetadata<IAuthorizeData>()).Policy);
	  Assert.Null(route.Metadata.GetMetadata<IAllowAnonymous>());
	});
  }

  [Fact]
  public async Task Candidates_are_returned_in_the_contract_shape_with_correlation_and_service_identity()
  {
	const string request = """{"mode":"ADVANCED","queryText":"tag:finance","limit":2,"cursor":"c1","sort":{"field":"ARCHIVE_SERIAL_NUMBER","direction":"DESC"}}""";
	const string response = """{"hits":[{"rootDocumentId":9223372036854775807,"candidateRank":3,"score":2.5},{"rootDocumentId":73,"candidateRank":4}],"hasMore":true,"nextCursor":"c2","candidateCount":{"value":9,"relation":"AT_LEAST"}}""";
	await using var gateway = await Gateway.Start(_ => Json(HttpStatusCode.OK, response));

	using var result = await gateway.Post(request);

	Assert.Equal(HttpStatusCode.OK, result.StatusCode);
	Assert.Equal("application/json", result.Content.Headers.ContentType!.MediaType);
	AssertJson(response, await result.Content.ReadAsStringAsync());
	Assert.Equal(Correlation, Assert.Single(result.Headers.GetValues("X-Correlation-Id")));
	var sent = Assert.Single(gateway.Search.Requests);
	Assert.Equal("https://search.invalid/api/v1/search/candidates", sent.Uri);
	Assert.Equal(Correlation, sent.Correlation);
	Assert.Equal("Bearer outbound-token", sent.Authorization);
	AssertJson(request, sent.Body);
  }

  [Theory]
  [InlineData("""{"mode":"TEXT","queryText":"","limit":1}""")]
  [InlineData("""{"mode":"TITLE","queryText":"bank statement","limit":1000}""")]
  [InlineData("""{"mode":"MORE_LIKE","seedRootDocumentId":42,"limit":25,"cursor":"c"}""")]
  public async Task Every_contract_request_variant_is_forwarded_unchanged(string request)
  {
	await using var gateway = await Gateway.Start(_ => Json(HttpStatusCode.OK, EmptyPage));
	using var result = await gateway.Post(request);
	Assert.Equal(HttpStatusCode.OK, result.StatusCode);
	AssertJson(EmptyPage, await result.Content.ReadAsStringAsync());
	AssertJson(request, Assert.Single(gateway.Search.Requests).Body);
  }

  [Theory]
  [InlineData("missing", HttpStatusCode.Unauthorized, "UNAUTHENTICATED_SERVICE")]
  [InlineData("malformed", HttpStatusCode.Unauthorized, "UNAUTHENTICATED_SERVICE")]
  [InlineData("scope", HttpStatusCode.Forbidden, "FORBIDDEN_SERVICE")]
  [InlineData("client", HttpStatusCode.Forbidden, "FORBIDDEN_SERVICE")]
  public async Task Untrusted_callers_get_a_canonical_error_and_never_reach_search(
	  string variant, HttpStatusCode status, string code)
  {
	await using var gateway = await Gateway.Start(_ => Json(HttpStatusCode.OK, EmptyPage));
	var bearer = variant switch
	{
	  "missing" => null,
	  "malformed" => "malformed",
	  "scope" => gateway.Token(scope: "ocr.dispatch"),
	  _ => gateway.Token(client: "paperless-django-ocr")
	};
	using var result = await gateway.Post(TextRequest, bearer: bearer);
	await AssertError(result, status, code, retryable: false);
	if (status == HttpStatusCode.Unauthorized) Assert.Equal("Bearer", Assert.Single(result.Headers.WwwAuthenticate).ToString());
	Assert.Empty(gateway.Search.Requests);
  }

  [Theory]
  [InlineData]
  [InlineData("not-a-uuid")]
  [InlineData("16c915c4fc7a41cf95dd5c8768765510")]
  [InlineData(Correlation, Correlation)]
  public async Task Exactly_one_correlation_uuid_is_required(params string[] values)
  {
	await using var gateway = await Gateway.Start(_ => Json(HttpStatusCode.OK, EmptyPage));
	using var result = await gateway.Post(TextRequest, correlation: values);
	Assert.Equal(HttpStatusCode.BadRequest, result.StatusCode);
	using var body = JsonDocument.Parse(await result.Content.ReadAsStringAsync());
	Assert.Equal("INVALID_QUERY", body.RootElement.GetProperty("code").GetString());
	AssertHeaderMatchesBody(result, body.RootElement);
	Assert.Empty(gateway.Search.Requests);
  }

  [Theory]
  [InlineData("not-json", "INVALID_QUERY")]
  [InlineData("[]", "INVALID_QUERY")]
  [InlineData("", "INVALID_QUERY")]
  [InlineData("""{"queryText":"a","limit":1}""", "INVALID_MODE")]
  [InlineData("""{"mode":"text","queryText":"a","limit":1}""", "INVALID_MODE")]
  [InlineData("""{"mode":7,"queryText":"a","limit":1}""", "INVALID_MODE")]
  [InlineData("""{"mode":"TEXT","limit":1}""", "INVALID_QUERY")]
  [InlineData("""{"mode":"TEXT","queryText":"a"}""", "INVALID_QUERY")]
  [InlineData("""{"mode":"TEXT","queryText":"a","limit":0}""", "INVALID_QUERY")]
  [InlineData("""{"mode":"TEXT","queryText":"a","limit":4294967297}""", "INVALID_QUERY")]
  [InlineData("""{"mode":"TEXT","queryText":"a","limit":1,"cursor":null}""", "INVALID_QUERY")]
  [InlineData("""{"mode":"TEXT","queryText":"a","limit":1,"sort":null}""", "INVALID_QUERY")]
  [InlineData("""{"mode":"TEXT","queryText":"a","limit":1,"sort":{"field":"TITLE","direction":"ASC"}}""", "INVALID_QUERY")]
  [InlineData("""{"mode":"TEXT","queryText":"a","limit":1,"ownerId":1}""", "INVALID_QUERY")]
  [InlineData("""{"mode":"TEXT","queryText":"a","queryText":"b","limit":1}""", "INVALID_QUERY")]
  [InlineData("""{"mode":"TEXT","queryText":"a","limit":1,"seedRootDocumentId":4}""", "INVALID_QUERY")]
  [InlineData("""{"mode":"MORE_LIKE","seedRootDocumentId":4,"queryText":"a","limit":1}""", "INVALID_QUERY")]
  [InlineData("""{"mode":"TEXT","queryText":"\ud800","limit":1}""", "INVALID_QUERY")]
  public async Task Requests_outside_the_contract_are_rejected_before_search(string request, string code)
  {
	await using var gateway = await Gateway.Start(_ => Json(HttpStatusCode.OK, EmptyPage));
	using var result = await gateway.Post(request);
	await AssertError(result, HttpStatusCode.BadRequest, code, retryable: false);
	Assert.Empty(gateway.Search.Requests);
  }

  [Theory]
  [InlineData(4097, false)]
  [InlineData(200_000, false)]
  [InlineData(200_000, true)]
  public async Task Oversized_input_is_rejected_before_search(int length, bool chunked)
  {
	await using var gateway = await Gateway.Start(_ => Json(HttpStatusCode.OK, EmptyPage));
	using var result = await gateway.Post(
		$$"""{"mode":"TEXT","queryText":"{{new string('a', length)}}","limit":1}""", chunked: chunked);
	await AssertError(result, HttpStatusCode.BadRequest, "QUERY_TOO_LONG", retryable: false);
	Assert.Empty(gateway.Search.Requests);
  }

  [Fact]
  public async Task Padding_cannot_push_the_body_past_the_bound()
  {
	await using var gateway = await Gateway.Start(_ => Json(HttpStatusCode.OK, EmptyPage));
	using var result = await gateway.Post(TextRequest + new string(' ', 200_000), chunked: true);
	await AssertError(result, HttpStatusCode.BadRequest, "QUERY_TOO_LONG", retryable: false);
	Assert.Empty(gateway.Search.Requests);
  }

  [Theory]
  [InlineData(400, "INVALID_DATE", 400, "INVALID_DATE", false)]
  [InlineData(400, "INVALID_CURSOR", 400, "INVALID_CURSOR", false)]
  [InlineData(410, "CURSOR_EXPIRED", 410, "CURSOR_EXPIRED", false)]
  [InlineData(401, "UNAUTHENTICATED_SERVICE", 503, "SERVICE_UNAVAILABLE", false)]
  [InlineData(403, "FORBIDDEN_SERVICE", 503, "SERVICE_UNAVAILABLE", false)]
  [InlineData(429, "OVERLOADED", 429, "OVERLOADED", true)]
  [InlineData(500, "INTERNAL_ERROR", 500, "INTERNAL_ERROR", false)]
  [InlineData(503, "SERVICE_UNAVAILABLE", 503, "SERVICE_UNAVAILABLE", true)]
  [InlineData(504, "TIMEOUT", 504, "TIMEOUT", true)]
  [InlineData(502, "SERVICE_UNAVAILABLE", 500, "INTERNAL_ERROR", false)]
  [InlineData(400, "SOMETHING_ELSE", 500, "INTERNAL_ERROR", false)]
  [InlineData(204, "INTERNAL_ERROR", 500, "INTERNAL_ERROR", false)]
  public async Task Search_errors_become_canonical_errors_without_remote_text(
	  int remoteStatus, string remoteCode, int status, string code, bool retryable)
  {
	await using var gateway = await Gateway.Start(_ => Json((HttpStatusCode)remoteStatus,
		$$"""{"code":"{{remoteCode}}","message":"remote private text","retryable":true,"correlationId":"{{Correlation}}"}"""));
	using var result = await gateway.Post(TextRequest);
	await AssertError(result, (HttpStatusCode)status, code, retryable);
  }

  [Theory]
  [InlineData("invalid-body", 500, "INTERNAL_ERROR")]
  [InlineData("too-large", 500, "INTERNAL_ERROR")]
  [InlineData("transport", 503, "SERVICE_UNAVAILABLE")]
  [InlineData("interrupted", 503, "SERVICE_UNAVAILABLE")]
  [InlineData("identity", 503, "SERVICE_UNAVAILABLE")]
  [InlineData("timeout", 504, "TIMEOUT")]
  [InlineData("unexpected", 500, "INTERNAL_ERROR")]
  public async Task Local_failures_are_never_an_empty_success_and_expose_nothing(string failure, int status, string code)
  {
	var settings = Settings();
	if (failure == "timeout") settings["Acl:Search:RequestTimeout"] = "00:00:00.200";
	if (failure == "too-large") settings["Acl:Search:MaxResponseBytes"] = "8";
	await using var gateway = await Gateway.Start(async token =>
	{
	  switch (failure)
	  {
		case "transport": throw new HttpRequestException("private transport detail");
		case "interrupted": throw new OperationCanceledException("private detail");
		case "unexpected": throw new InvalidOperationException("private unexpected detail");
		case "timeout": await Task.Delay(Timeout.Infinite, token); break;
	  }
	  return (await Json(HttpStatusCode.OK, failure == "too-large" ? EmptyPage : "{}"));
	}, settings, identityStatus: failure == "identity" ? HttpStatusCode.Unauthorized : HttpStatusCode.OK);
	using var result = await gateway.Post(TextRequest);
	await AssertError(result, (HttpStatusCode)status, code, retryable: false);
  }

  [Theory]
  [InlineData(false)]
  [InlineData(true)]
  public async Task Service_process_enforces_the_switch_and_the_policy(bool inboundEnabled)
  {
	var start = new ProcessStartInfo(Environment.GetEnvironmentVariable("DOTNET_HOST_PATH") ?? "dotnet")
	{
	  WorkingDirectory = AppContext.BaseDirectory,
	  RedirectStandardOutput = true,
	  RedirectStandardError = true,
	  UseShellExecute = false,
	};
	start.ArgumentList.Add(typeof(AclOptions).Assembly.Location);
	foreach (var key in start.Environment.Keys.Where(key => key.StartsWith("Acl__", StringComparison.OrdinalIgnoreCase)).ToArray())
	  start.Environment.Remove(key);
	foreach (var (key, value) in Settings()) start.Environment[key.Replace(":", "__")] = value;
	start.Environment["Acl__SearchInbound__Enabled"] = inboundEnabled ? "true" : "false";
	start.Environment["Acl__Historical__Enabled"] = "false";
	start.Environment["DOTNET_ENVIRONMENT"] = "Testing";
	start.Environment["ASPNETCORE_ENVIRONMENT"] = "Testing";
	start.Environment["ASPNETCORE_URLS"] = "http://127.0.0.1:0";

	using var process = Process.Start(start)!;
	var stderr = process.StandardError.ReadToEndAsync();
	using var deadline = new CancellationTokenSource(TimeSpan.FromSeconds(30));
	try
	{
	  string? address = null;
	  string? line;
	  while (address is null && (line = await process.StandardOutput.ReadLineAsync(deadline.Token)) is not null)
		address = ListeningAddress().Match(line) is { Success: true } match ? match.Groups[1].Value : null;
	  if (!inboundEnabled)
	  {
		Assert.Null(address);
		await process.WaitForExitAsync(deadline.Token);
		Assert.NotEqual(0, process.ExitCode);
		Assert.Contains("Acl:SearchInbound:Enabled", await stderr);
		return;
	  }
	  Assert.NotNull(address);
	  using var client = new HttpClient { BaseAddress = new Uri(address) };
	  using var response = await client.PostAsync(Path, new StringContent(TextRequest, Encoding.UTF8, "application/json"));
	  await AssertErrorShape(response, HttpStatusCode.Unauthorized, "UNAUTHENTICATED_SERVICE", retryable: false);
	}
	finally
	{
	  if (!process.HasExited) process.Kill(entireProcessTree: true);
	  await process.WaitForExitAsync();
	  await stderr;
	}
  }

  [Fact]
  public async Task Service_process_starts_with_both_connectors_disabled()
  {
	var start = new ProcessStartInfo(
	  Environment.GetEnvironmentVariable("DOTNET_HOST_PATH") ?? "dotnet")
	{
	  WorkingDirectory = AppContext.BaseDirectory,
	  RedirectStandardOutput = true,
	  RedirectStandardError = true,
	  UseShellExecute = false,
	};

	start.ArgumentList.Add(typeof(AclOptions).Assembly.Location);

	foreach (var key in start.Environment.Keys
	  .Where(key => key.StartsWith("Acl__", StringComparison.OrdinalIgnoreCase))
	  .ToArray())
	{
	  start.Environment.Remove(key);
	}

	start.Environment["Acl__Historical__Enabled"] = "false";
	start.Environment["DOTNET_ENVIRONMENT"] = "Testing";
	start.Environment["ASPNETCORE_ENVIRONMENT"] = "Testing";
	start.Environment["ASPNETCORE_URLS"] = "http://127.0.0.1:0";

	using var process = Process.Start(start)!;
	var stderr = process.StandardError.ReadToEndAsync();

	using var deadline = new CancellationTokenSource(
	  TimeSpan.FromSeconds(30));

	try
	{
	  string? address = null;
	  string? line;

	  while (address is null &&
		(line = await process.StandardOutput.ReadLineAsync(
		  deadline.Token)) is not null)
	  {
		var match = ListeningAddress().Match(line);

		if (match.Success)
		  address = match.Groups[1].Value;
	  }

	  Assert.NotNull(address);

	  using var client = new HttpClient
	  {
		BaseAddress = new Uri(address),
		Timeout = TimeSpan.FromSeconds(10),
	  };

	  using var health = await client.GetAsync(
		"/health/live", deadline.Token);

	  Assert.Equal(HttpStatusCode.OK, health.StatusCode);

	  foreach (var route in new[]
	  {
		"/api/v1/search/candidates",
		"/api/v1/search/suggestions",
		"/api/v1/search/suggestions/supporting-documents",
		"/api/v1/search/highlights",
		"/api/ocr/g5",
	  })
	  {
		using var response = await client.PostAsync(
		  route,
		  new StringContent(
			"{}", Encoding.UTF8, "application/json"),
		  deadline.Token);

		Assert.Equal(
		  HttpStatusCode.NotFound,
		  response.StatusCode);
	  }
	}
	finally
	{
	  if (!process.HasExited)
		process.Kill(entireProcessTree: true);

	  await process.WaitForExitAsync();
	  await stderr;
	}
  }

  private static Task<HttpResponseMessage> Json(HttpStatusCode status, string body) => Task.FromResult(
	  new HttpResponseMessage(status) { Content = new StringContent(body, Encoding.UTF8, "application/json") });

  private static void AssertJson(string expected, string actual) =>
	  Assert.True(JsonNode.DeepEquals(JsonNode.Parse(expected), JsonNode.Parse(actual)), actual);

  private static async Task AssertError(HttpResponseMessage response, HttpStatusCode status, string code, bool retryable)
  {
	await AssertErrorShape(response, status, code, retryable);
	using var body = JsonDocument.Parse(await response.Content.ReadAsStringAsync());
	Assert.Equal(Correlation, body.RootElement.GetProperty("correlationId").GetString());
	Assert.Equal(Correlation, Assert.Single(response.Headers.GetValues("X-Correlation-Id")));
  }

  private static async Task AssertErrorShape(HttpResponseMessage response, HttpStatusCode status, string code, bool retryable)
  {
	var text = await response.Content.ReadAsStringAsync();
	Assert.Equal(status, response.StatusCode);
	using var body = JsonDocument.Parse(text);
	Assert.Equal(["code", "correlationId", "message", "retryable"],
		body.RootElement.EnumerateObject().Select(property => property.Name).Order());
	Assert.Equal(code, body.RootElement.GetProperty("code").GetString());
	Assert.Equal(retryable, body.RootElement.GetProperty("retryable").GetBoolean());
	Assert.NotEqual(Guid.Empty, body.RootElement.GetProperty("correlationId").GetGuid());
	Assert.DoesNotContain("private", text, StringComparison.OrdinalIgnoreCase);
	Assert.DoesNotContain("Exception", text, StringComparison.Ordinal);
  }

  private sealed record Sent(string Uri, string? Authorization, string Correlation, string Body);

  private sealed class SearchStub(Func<CancellationToken, Task<HttpResponseMessage>> respond) : HttpMessageHandler
  {
	public List<Sent> Requests { get; } = [];

	protected override async Task<HttpResponseMessage> SendAsync(HttpRequestMessage request, CancellationToken cancellationToken)
	{
	  Requests.Add(new(request.RequestUri!.AbsoluteUri, request.Headers.Authorization?.ToString(),
		  Assert.Single(request.Headers.GetValues("X-Correlation-Id")),
		  await request.Content!.ReadAsStringAsync(cancellationToken)));
	  return await respond(cancellationToken);
	}
  }

  private sealed class IdentityStub(HttpStatusCode status) : HttpMessageHandler
  {
	protected override Task<HttpResponseMessage> SendAsync(HttpRequestMessage request, CancellationToken cancellationToken) =>
		Json(status, """{"access_token":"outbound-token","token_type":"Bearer"}""");
  }

  private sealed class Gateway : IAsyncDisposable
  {
	private readonly RSA _rsa = RSA.Create(2048);
	private WebApplication _app = null!;
	private HttpClient _client = null!;
	public SearchStub Search { get; private set; } = null!;

	public static async Task<Gateway> Start(Func<CancellationToken, Task<HttpResponseMessage>> respond,
		Dictionary<string, string?>? settings = null, HttpStatusCode identityStatus = HttpStatusCode.OK,
		CaptureLogs? logs = null)
	{
	  var gateway = new Gateway { Search = new SearchStub(respond) };
	  var key = new RsaSecurityKey(gateway._rsa) { KeyId = "synthetic-test-key" };
	  var builder = WebApplication.CreateBuilder();
	  builder.Logging.ClearProviders();
	  if (logs is not null) builder.Logging.AddProvider(logs);
	  builder.WebHost.UseUrls("http://127.0.0.1:0");
	  builder.Configuration.AddInMemoryCollection(settings ?? Settings());
	  var inbound = builder.Services.AddSearchConnectorAuthentication(builder.Configuration);
	  var enabled = builder.Services.AddSearchGateway(builder.Configuration, inbound);
	  builder.Services.Configure<JwtBearerOptions>(SearchConnectorAuthentication.Scheme, jwt =>
	  {
		var metadata = new OpenIdConnectConfiguration { Issuer = Authority };
		metadata.SigningKeys.Add(key);
		jwt.ConfigurationManager = new StaticConfigurationManager<OpenIdConnectConfiguration>(metadata);
	  });
	  builder.Services.AddHttpClient("PaperlessAcl.Search").ConfigurePrimaryHttpMessageHandler(() => gateway.Search);
	  builder.Services.AddHttpClient("PaperlessAcl.Search.Token")
		  .ConfigurePrimaryHttpMessageHandler(() => new IdentityStub(identityStatus));
	  gateway._app = builder.Build();
	  // The same order as Program.cs: correlation first, so authentication failures carry the id too.
	  gateway._app.UseCorrelationLogging();
	  gateway._app.UseAuthentication();
	  gateway._app.UseAuthorization();
	  gateway._app.MapSearchGateway(enabled);
	  await gateway._app.StartAsync();
	  gateway._client = new HttpClient
	  {
		BaseAddress = new Uri(gateway._app.Urls.Single()),
		Timeout = TimeSpan.FromSeconds(10)
	  };
	  return gateway;
	}

	public string Token(string client = "paperless-django-search", string scope = "search.request") =>
		new JsonWebTokenHandler().CreateToken(new SecurityTokenDescriptor
		{
		  Issuer = Authority,
		  Audience = "paperless-search-acl",
		  Expires = DateTime.UtcNow.AddMinutes(1),
		  Subject = new ClaimsIdentity([new Claim("azp", client), new Claim("scope", scope)]),
		  SigningCredentials = new SigningCredentials(
				new RsaSecurityKey(_rsa) { KeyId = "synthetic-test-key" }, SecurityAlgorithms.RsaSha256)
		});

	public async Task<HttpResponseMessage> Post(string body, string? bearer = "valid",
		string[]? correlation = null, bool chunked = false, string path = Path)
	{
	  using var request = new HttpRequestMessage(HttpMethod.Post, path)
	  {
		Content = new StringContent(body, Encoding.UTF8, "application/json")
	  };
	  request.Headers.TransferEncodingChunked = chunked;
	  if (bearer is not null)
		request.Headers.Authorization = new AuthenticationHeaderValue("Bearer", bearer == "valid" ? Token() : bearer);
	  foreach (var value in correlation ?? [Correlation])
		request.Headers.TryAddWithoutValidation("X-Correlation-Id", value);
	  return await _client.SendAsync(request);
	}

	public async ValueTask DisposeAsync()
	{
	  _client.Dispose();
	  await _app.DisposeAsync();
	  _rsa.Dispose();
	}
  }
}
