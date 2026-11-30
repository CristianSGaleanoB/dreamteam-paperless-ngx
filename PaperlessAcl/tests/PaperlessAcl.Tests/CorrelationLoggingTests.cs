using System.Diagnostics;
using System.Text.Json;
using Microsoft.AspNetCore.Builder;
using Microsoft.AspNetCore.Hosting;
using Microsoft.AspNetCore.Http;
using Microsoft.Extensions.DependencyInjection;
using Microsoft.Extensions.Logging;
using PaperlessAcl.Service;

namespace PaperlessAcl.Tests;

/// <summary>Cross-service tracing: every ACL log line of a request carries the caller's correlation id.</summary>
public sealed class CorrelationLoggingTests
{
  private const string Header = "X-Correlation-Id";
  private const string Template = "HTTP {Method} {Route} responded {StatusCode} in {DurationMs} ms";

  [Fact]
  public async Task Supplied_correlation_id_is_echoed_and_scopes_every_log_line_of_the_request()
  {
	await using var host = await TestHost.Start();

	using var response = await host.Get("/probe", ["abc-123"]);

	Assert.Equal("abc-123", Assert.Single(response.Headers.GetValues(Header)));
	var entries = host.Logs.Application();
	Assert.Contains(entries, entry => entry.Category == "Probe");
	Assert.Contains(entries, entry => entry.IsRequestSummary);
	Assert.All(entries, entry => Assert.Equal("abc-123", entry.CorrelationId));
  }

  [Fact]
  public async Task Missing_correlation_id_is_generated_echoed_and_scoped()
  {
	await using var host = await TestHost.Start();

	using var response = await host.Get("/probe", []);

	var echoed = Assert.Single(response.Headers.GetValues(Header));
	Assert.True(Guid.TryParseExact(echoed, "D", out _), $"Generated id is not a GUID: {echoed}");
	var entries = host.Logs.Application();
	Assert.NotEmpty(entries);
	Assert.All(entries, entry => Assert.Equal(echoed, entry.CorrelationId));
  }

  [Fact]
  public async Task Uppercase_uuid_is_canonicalized_so_header_and_scope_agree_with_response_bodies()
  {
	await using var host = await TestHost.Start();
	const string upper = "16C915C4-FC7A-41CF-95DD-5C8768765510";

	using var response = await host.Get("/probe", [upper]);

	Assert.Equal(upper.ToLowerInvariant(), Assert.Single(response.Headers.GetValues(Header)));
	var entries = host.Logs.Application();
	Assert.NotEmpty(entries);
	Assert.All(entries, entry => Assert.Equal(upper.ToLowerInvariant(), entry.CorrelationId));
  }

  [Theory]
  [InlineData("bad value\"{x}<script>")]
  [InlineData("0123456789012345678901234567890123456789012345678901234567890123456789")]
  public async Task Unsafe_or_oversized_correlation_id_is_replaced_and_never_logged_verbatim(string unsafeValue)
  {
	await using var host = await TestHost.Start();

	using var response = await host.Get("/probe", [unsafeValue]);

	var echoed = Assert.Single(response.Headers.GetValues(Header));
	Assert.NotEqual(unsafeValue, echoed);
	Assert.True(Guid.TryParseExact(echoed, "D", out _), $"Replacement is not a GUID: {echoed}");
	var entries = host.Logs.Application();
	Assert.NotEmpty(entries);
	Assert.All(entries, entry => Assert.Equal(echoed, entry.CorrelationId));
	Assert.DoesNotContain(entries, entry => entry.Text.Contains(unsafeValue, StringComparison.Ordinal));
  }

  [Fact]
  public async Task Repeated_correlation_headers_are_replaced_by_one_generated_id()
  {
	await using var host = await TestHost.Start();

	using var response = await host.Get("/probe", ["first-1", "second-2"]);

	var echoed = Assert.Single(response.Headers.GetValues(Header));
	Assert.True(Guid.TryParseExact(echoed, "D", out _), $"Replacement is not a GUID: {echoed}");
	var entries = host.Logs.Application();
	Assert.NotEmpty(entries);
	Assert.All(entries, entry => Assert.Equal(echoed, entry.CorrelationId));
  }

  [Fact]
  public async Task Handlers_read_the_request_correlation_id_from_the_http_context()
  {
	await using var host = await TestHost.Start();

	using var response = await host.Get("/id", ["abc-123"]);

	Assert.Equal("abc-123", await response.Content.ReadAsStringAsync());
  }

  [Fact]
  public async Task One_summary_line_reports_method_route_status_and_duration_without_the_query()
  {
	await using var host = await TestHost.Start();

	using var response = await host.Get("/probe?q=secret-term", ["abc-123"]);

	var summary = Assert.Single(host.Logs.Application(), entry => entry.IsRequestSummary);
	Assert.Equal(LogLevel.Information, summary.Level);
	Assert.Equal(Template, summary.State["{OriginalFormat}"]);
	Assert.Equal("GET", summary.State["Method"]);
	Assert.Equal("/probe", summary.State["Route"]);
	Assert.Equal(200, summary.State["StatusCode"]);
	Assert.IsType<long>(summary.State["DurationMs"]);
	Assert.DoesNotContain("secret-term", summary.Text);
	Assert.Equal("abc-123", summary.CorrelationId);
  }

  [Fact]
  public async Task Summary_uses_the_route_pattern_so_path_values_do_not_reach_the_log()
  {
	await using var host = await TestHost.Start();

	using var response = await host.Get("/items/private-document-7", []);

	var summary = Assert.Single(host.Logs.Application(), entry => entry.IsRequestSummary);
	Assert.Equal("/items/{id}", summary.State["Route"]);
	Assert.DoesNotContain("private-document-7", summary.Text);
  }

  [Fact]
  public async Task Unmatched_path_is_logged_as_a_constant_and_never_as_the_decoded_path()
  {
	await using var host = await TestHost.Start();

	using var response = await host.Get("/injected-marker%0D%0Aforged%20line?q=secret-term", ["abc-123"]);

	Assert.Equal(System.Net.HttpStatusCode.NotFound, response.StatusCode);
	var entries = host.Logs.Application();
	var summary = Assert.Single(entries, entry => entry.IsRequestSummary);
	Assert.Equal("(unmatched)", summary.State["Route"]);
	Assert.NotEmpty(entries);
	Assert.All(entries, entry =>
	{
	  Assert.DoesNotContain('\r', entry.Text);
	  Assert.DoesNotContain('\n', entry.Text);
	  Assert.DoesNotContain("injected-marker", entry.Text);
	  Assert.DoesNotContain(entry.State.Values, value => value?.ToString()?.Contains("injected-marker") == true);
	});
  }

  [Fact]
  public async Task Unhandled_exception_is_logged_with_the_id_inside_the_scope_and_summarized_as_500()
  {
	await using var host = await TestHost.Start();

	using var response = await host.Get("/boom", ["abc-123"]);

	Assert.Equal(System.Net.HttpStatusCode.InternalServerError, response.StatusCode);
	var failure = Assert.Single(host.Logs.Application(), entry => entry.Level == LogLevel.Error);
	Assert.IsType<InvalidOperationException>(failure.Exception);
	Assert.Equal("abc-123", failure.CorrelationId);
	var summary = Assert.Single(host.Logs.Application(), entry => entry.IsRequestSummary);
	Assert.Equal(500, summary.State["StatusCode"]);
	Assert.Equal("abc-123", summary.CorrelationId);
  }

  [Fact]
  public async Task Client_abort_is_summarized_as_499_warning_and_is_not_an_error()
  {
	await using var host = await TestHost.Start();
	using var abort = new CancellationTokenSource();

	var pending = host.Send("/hang", ["abc-123"], abort.Token);
	await host.HangStarted.Task.WaitAsync(TimeSpan.FromSeconds(10));
	await abort.CancelAsync();
	await Assert.ThrowsAnyAsync<OperationCanceledException>(() => pending);

	var summary = await host.Logs.WaitFor(entry => entry.IsRequestSummary);
	Assert.Equal(LogLevel.Warning, summary.Level);
	Assert.Equal(499, summary.State["StatusCode"]);
	Assert.Equal("abc-123", summary.CorrelationId);
	Assert.DoesNotContain(host.Logs.Application(), entry => entry.Level == LogLevel.Error);
  }

  [Fact]
  public async Task Health_requests_are_summarized_at_debug()
  {
	await using var host = await TestHost.Start();

	using var health = await host.Get("/health/live", []);

	var summary = Assert.Single(host.Logs.Application(), entry => entry.IsRequestSummary);
	Assert.Equal(LogLevel.Debug, summary.Level);
	Assert.Equal("/health/live", summary.State["Route"]);
  }

  [Fact]
  public async Task Real_service_emits_json_lines_with_scopes_and_the_request_correlation()
  {
	var start = new ProcessStartInfo(Environment.GetEnvironmentVariable("DOTNET_HOST_PATH") ?? "dotnet")
	{
	  WorkingDirectory = AppContext.BaseDirectory,
	  RedirectStandardOutput = true,
	  RedirectStandardError = true,
	  UseShellExecute = false,
	};
	start.ArgumentList.Add(typeof(AclOptions).Assembly.Location);
	foreach (var key in start.Environment.Keys.Where(key => key.StartsWith("Acl__", StringComparison.OrdinalIgnoreCase)
		|| key.StartsWith("Logging__", StringComparison.OrdinalIgnoreCase)).ToArray())
	  start.Environment.Remove(key);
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
	  while (address is null)
	  {
		using var line = Parse(await process.StandardOutput.ReadLineAsync(deadline.Token));
		Assert.True(line.RootElement.TryGetProperty("Scopes", out _), "IncludeScopes must be on for every line.");
		if (line.RootElement.GetProperty("Message").GetString()!.StartsWith("Now listening on:", StringComparison.Ordinal))
		  address = line.RootElement.GetProperty("State").GetProperty("address").GetString();
	  }

	  using var client = new HttpClient { BaseAddress = new Uri(address), Timeout = TimeSpan.FromSeconds(10) };
	  using var request = new HttpRequestMessage(HttpMethod.Get, "/no-such-route");
	  request.Headers.Add(Header, "abc-123");
	  using var response = await client.SendAsync(request, deadline.Token);
	  Assert.Equal("abc-123", Assert.Single(response.Headers.GetValues(Header)));

	  JsonDocument summary;
	  do summary = Parse(await process.StandardOutput.ReadLineAsync(deadline.Token));
	  while (!summary.RootElement.GetProperty("Message").GetString()!.StartsWith("HTTP GET", StringComparison.Ordinal));
	  using (summary)
	  {
		var state = summary.RootElement.GetProperty("State");
		Assert.Equal("(unmatched)", state.GetProperty("Route").GetString());
		Assert.Equal(404, state.GetProperty("StatusCode").GetInt32());
		var scopes = summary.RootElement.GetProperty("Scopes").EnumerateArray().ToArray();
		Assert.Contains(scopes, scope => scope.TryGetProperty("CorrelationId", out var id) && id.GetString() == "abc-123");
	  }
	}
	finally
	{
	  if (!process.HasExited) process.Kill(entireProcessTree: true);
	  await process.WaitForExitAsync();
	  await stderr;
	}
  }

  private static JsonDocument Parse(string? line) =>
	  JsonDocument.Parse(line ?? throw new InvalidOperationException("The service closed stdout before the expected line."));

  private sealed class TestHost : IAsyncDisposable
  {
	private WebApplication _app = null!;
	private HttpClient _client = null!;
	public CaptureLogs Logs { get; } = new();
	public TaskCompletionSource HangStarted { get; } = new(TaskCreationOptions.RunContinuationsAsynchronously);

	public static async Task<TestHost> Start()
	{
	  var host = new TestHost();
	  var builder = WebApplication.CreateBuilder();
	  builder.Logging.ClearProviders();
	  // Configured levels would otherwise drop the Debug-level health summaries before they reach the provider.
	  builder.Configuration["Logging:LogLevel:Default"] = "Debug";
	  builder.Logging.AddProvider(host.Logs);
	  builder.WebHost.UseUrls("http://127.0.0.1:0");
	  host._app = builder.Build();
	  host._app.UseCorrelationLogging();
	  host._app.MapGet("/probe", (ILoggerFactory loggers) =>
	  {
		loggers.CreateLogger("Probe").LogInformation("inside request");
		return Results.Ok();
	  });
	  host._app.MapGet("/id", (HttpContext context) => context.GetCorrelationId());
	  host._app.MapGet("/items/{id}", (string id) => Results.Ok());
	  host._app.MapGet("/health/live", () => Results.Ok());
	  host._app.MapGet("/boom", (Func<IResult>)(() => throw new InvalidOperationException("boom")));
	  host._app.MapGet("/hang", async (HttpContext context) =>
	  {
		host.HangStarted.TrySetResult();
		await Task.Delay(Timeout.Infinite, context.RequestAborted);
	  });
	  await host._app.StartAsync();
	  host._client = new HttpClient { BaseAddress = new Uri(host._app.Urls.Single()), Timeout = TimeSpan.FromSeconds(10) };
	  return host;
	}

	public Task<HttpResponseMessage> Send(string path, string[] correlation, CancellationToken ct)
	{
	  var request = new HttpRequestMessage(HttpMethod.Get, path);
	  foreach (var value in correlation) request.Headers.TryAddWithoutValidation(Header, value);
	  return _client.SendAsync(request, ct);
	}

	/// <summary>Sends one request and returns once the server has also written the request summary.</summary>
	public async Task<HttpResponseMessage> Get(string path, string[] correlation)
	{
	  var response = await Send(path, correlation, CancellationToken.None);
	  await Logs.WaitFor(entry => entry.IsRequestSummary);
	  return response;
	}

	public async ValueTask DisposeAsync()
	{
	  _client.Dispose();
	  await _app.DisposeAsync();
	}
  }
}
