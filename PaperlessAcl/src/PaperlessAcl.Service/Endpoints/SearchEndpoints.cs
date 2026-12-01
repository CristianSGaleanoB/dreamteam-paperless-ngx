using System.Text;
using Microsoft.AspNetCore.Http.Features;
using PaperlessAcl.Contracts;
using PaperlessAcl.Search;
using PaperlessAcl.Search.Transport;

namespace PaperlessAcl.Service.Endpoints;

/// <summary>Search queries for Paperless. Results are candidates; Paperless authorizes documents.</summary>
public static class SearchEndpoints
{
  // Fits two 4096 code point strings even when every character is JSON-escaped, and the three of a
  // suggestion request with its largest viewer unless all of them are escaped supplementary characters.
  private const int MaxRequestBytes = 128 * 1024;
  private const string QueryTooLong = "QUERY_TOO_LONG";
  // The suggestion operations declare no QUERY_TOO_LONG code.
  private const string InvalidQuery = "INVALID_QUERY";

  public static void MapSearchGateway(this WebApplication app, bool enabled)
  {
	if (!enabled) return;
	var routes = app.MapGroup("/api/v1/search").RequireAuthorization(SearchConnectorAuthentication.Policy);
	MapQuery(routes, "/candidates", QueryTooLong, SearchJson.ReadCandidatesRequest,
		(adapter, request, id, ct) => adapter.SearchCandidatesAsync(request, id, ct), SearchJson.Serialize);
	MapQuery(routes, "/highlights", QueryTooLong, SearchJson.ReadHighlightsRequest,
		(adapter, request, id, ct) => adapter.GetHighlightsAsync(request, id, ct), SearchJson.Serialize);
	MapQuery(routes, "/suggestions", InvalidQuery, SearchJson.ReadSuggestTermsRequest,
		(adapter, request, id, ct) => adapter.SuggestTermsAsync(request, id, ct), SearchJson.Serialize);
	MapQuery(routes, "/suggestions/supporting-documents", InvalidQuery, SearchJson.ReadSupportRequest,
		(adapter, request, id, ct) => adapter.GetSuggestionSupportAsync(request, id, ct), SearchJson.Serialize);
  }

  internal static Task WriteAuthenticationError(HttpContext context, int status, string code) =>
	  Error(status, code, retryable: false, ResponseCorrelation(context)).ExecuteAsync(context);

  /// <summary>The one pipeline behind every query route: correlation, body bound, validation, call and errors.</summary>
  private static void MapQuery<TRequest, TResponse>(
	  IEndpointRouteBuilder routes, string path, string oversizedCode, Func<string, TRequest> read,
	  Func<ISearchAclAdapter, TRequest, Guid, CancellationToken, Task<SearchResult<TResponse>>> send,
	  Func<TResponse, string> write) =>
	  routes.MapPost(path, async (HttpContext context, ISearchAclAdapter adapter, ILoggerFactory loggers, CancellationToken ct) =>
	  {
		var logger = loggers.CreateLogger(typeof(SearchEndpoints));
		if (Correlate(context) is not { } correlationId)
		{
		  var replacement = ResponseCorrelation(context);
		  logger.LogWarning("Search request rejected: correlation header is not exactly one UUID. ResponseCorrelationId={ResponseCorrelationId}",
			  replacement);
		  return Error(StatusCodes.Status400BadRequest, InvalidQuery, false, replacement);
		}
		try
		{
		  if (await ReadBodyAsync(context, ct) is not { } body)
			return Error(StatusCodes.Status400BadRequest, oversizedCode, false, correlationId);
		  var result = await send(adapter, read(body), correlationId, ct);
		  if (result.Error is not { } failure)
			return Results.Text(write(result.Value!), "application/json");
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
		  return Error(StatusCodes.Status400BadRequest, InvalidQuery, false, correlationId);
		}
		catch (Exception error) when (!ct.IsCancellationRequested)
		{
		  logger.LogError("Search failed unexpectedly: {Type} CorrelationId={CorrelationId}",
			  error.GetType().Name, correlationId);
		  return Error(StatusCodes.Status500InternalServerError, "INTERNAL_ERROR", false, correlationId);
		}
	  });

  /// <summary>The single request correlation UUID (already echoed by the correlation middleware), or null.</summary>
  private static Guid? Correlate(HttpContext context) =>
	  CorrelationHeader.TryGetUuid(context.Request.Headers[CorrelationHeader.Name], out var correlationId) ? correlationId : null;

  /// <summary>
  /// The UUID for an error body: the request's id when it is one (the middleware generates UUIDs), else a new one
  /// that the response header then carries too, so body and header always agree.
  /// </summary>
  private static Guid ResponseCorrelation(HttpContext context)
  {
	if (Guid.TryParseExact(context.GetCorrelationId(), "D", out var correlationId)) return correlationId;
	correlationId = Guid.NewGuid();
	context.Response.Headers[CorrelationHeader.Name] = correlationId.ToString("D");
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
