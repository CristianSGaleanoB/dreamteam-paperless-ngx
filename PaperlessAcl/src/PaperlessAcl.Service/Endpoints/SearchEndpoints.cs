using System.Text;
using Microsoft.AspNetCore.Http.Features;
using PaperlessAcl.Search;
using PaperlessAcl.Search.Transport;

namespace PaperlessAcl.Service.Endpoints;

/// <summary>Candidate search for Paperless. Results are candidates; Paperless authorizes documents.</summary>
public static class SearchEndpoints
{
  // Fits a 4096 code point query and cursor even when every character is JSON-escaped.
  private const int MaxRequestBytes = 128 * 1024;
  private const string CorrelationHeader = "X-Correlation-Id";

  public static void MapSearchGateway(this WebApplication app, bool enabled)
  {
	if (enabled)
	  app.MapPost("/api/v1/search/candidates", SearchCandidatesAsync)
		  .RequireAuthorization(SearchConnectorAuthentication.Policy);
  }

  internal static Task WriteAuthenticationError(HttpContext context, int status, string code) =>
	  Error(status, code, retryable: false, Correlate(context) ?? Guid.NewGuid()).ExecuteAsync(context);

  private static async Task<IResult> SearchCandidatesAsync(
	  HttpContext context, ISearchAclAdapter adapter, ILoggerFactory loggers, CancellationToken ct)
  {
	var logger = loggers.CreateLogger(typeof(SearchEndpoints));
	if (Correlate(context) is not { } correlationId)
	  return Error(StatusCodes.Status400BadRequest, "INVALID_QUERY", false, Guid.NewGuid());
	try
	{
	  if (await ReadBodyAsync(context, ct) is not { } body)
		return Error(StatusCodes.Status400BadRequest, "QUERY_TOO_LONG", false, correlationId);
	  var result = await adapter.SearchCandidatesAsync(SearchJson.ReadCandidatesRequest(body), correlationId, ct);
	  if (result.Error is not { } failure)
		return Results.Text(SearchJson.Serialize(result.Value!), "application/json");
	  logger.LogWarning("Search failed: {Kind} Status={Status} CorrelationId={CorrelationId}",
		  failure.Kind, (int?)failure.StatusCode, correlationId);
	  var (status, code) = Describe(failure);
	  return Error(status, code, failure.IsRetryable, correlationId);
	}
	catch (SearchRequestRejectedException rejected)
	{
	  return Error(StatusCodes.Status400BadRequest, rejected.Code, false, correlationId);
	}
	catch (Exception error) when (error is DecoderFallbackException or BadHttpRequestException)
	{
	  return Error(StatusCodes.Status400BadRequest, "INVALID_QUERY", false, correlationId);
	}
	catch (Exception error) when (!ct.IsCancellationRequested)
	{
	  logger.LogError("Search failed unexpectedly: {Type} CorrelationId={CorrelationId}",
		  error.GetType().Name, correlationId);
	  return Error(StatusCodes.Status500InternalServerError, "INTERNAL_ERROR", false, correlationId);
	}
  }

  /// <summary>Echoes the single request correlation UUID, or returns null when there is none.</summary>
  private static Guid? Correlate(HttpContext context)
  {
	var values = context.Request.Headers[CorrelationHeader];
	if (values.Count != 1 || !Guid.TryParseExact(values[0], "D", out var correlationId)) return null;
	context.Response.Headers[CorrelationHeader] = values[0];
	return correlationId;
  }

  /// <summary>Strict UTF-8 body, or null when it exceeds the bound.</summary>
  private static async Task<string?> ReadBodyAsync(HttpContext context, CancellationToken ct)
  {
	// The server enforces the bound while reading, with or without a declared length.
	if (context.Features.Get<IHttpMaxRequestBodySizeFeature>() is { IsReadOnly: false } limit)
	  limit.MaxRequestBodySize = MaxRequestBytes;
	using var body = new MemoryStream();
	try
	{
	  await context.Request.Body.CopyToAsync(body, ct);
	}
	catch (BadHttpRequestException error) when (error.StatusCode == StatusCodes.Status413PayloadTooLarge)
	{
	  return null;
	}
	return new UTF8Encoding(false, true).GetString(body.GetBuffer(), 0, (int)body.Length);
  }

  // Search rejecting the ACL's own identity is a dependency failure, never the caller's 401/403.
  private static (int Status, string Code) Describe(SearchError error) => error.Kind switch
  {
	SearchErrorKind.InvalidRequest => (StatusCodes.Status400BadRequest, error.RemoteCode!),
	SearchErrorKind.CursorExpired => (StatusCodes.Status410Gone, "CURSOR_EXPIRED"),
	SearchErrorKind.Overloaded => (StatusCodes.Status429TooManyRequests, "OVERLOADED"),
	SearchErrorKind.ServiceUnauthenticated or SearchErrorKind.ServiceForbidden or SearchErrorKind.Unavailable
		or SearchErrorKind.TransportFailure or SearchErrorKind.RequestInterrupted
		=> (StatusCodes.Status503ServiceUnavailable, "SERVICE_UNAVAILABLE"),
	SearchErrorKind.RemoteTimeout or SearchErrorKind.LocalTimeout => (StatusCodes.Status504GatewayTimeout, "TIMEOUT"),
	_ => (StatusCodes.Status500InternalServerError, "INTERNAL_ERROR")
  };

  private static IResult Error(int status, string code, bool retryable, Guid correlationId) => Results.Json(
	  new
	  {
		code,
		message = status switch
		{
		  StatusCodes.Status400BadRequest => "The search request was rejected.",
		  StatusCodes.Status401Unauthorized => "Service authentication failed.",
		  StatusCodes.Status403Forbidden => "The service caller is not allowed.",
		  StatusCodes.Status410Gone => "The search cursor has expired.",
		  StatusCodes.Status429TooManyRequests => "Search is overloaded.",
		  StatusCodes.Status503ServiceUnavailable => "Search is unavailable.",
		  StatusCodes.Status504GatewayTimeout => "Search timed out.",
		  _ => "Search failed."
		},
		retryable,
		correlationId
	  },
	  statusCode: status);
}
