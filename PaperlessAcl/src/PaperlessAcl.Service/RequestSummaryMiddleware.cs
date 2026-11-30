using System.Diagnostics;

namespace PaperlessAcl.Service;

/// <summary>One payload-free line per request: method, route pattern, status and duration only.</summary>
internal sealed class RequestSummaryMiddleware(RequestDelegate next, ILogger<RequestSummaryMiddleware> logger)
{
  internal const string Unmatched = "(unmatched)";
  internal const int ClientClosedRequest = 499;
  private const string HealthPrefix = "/health";

  public async Task InvokeAsync(HttpContext context)
  {
	var started = Stopwatch.GetTimestamp();
	var status = StatusCodes.Status500InternalServerError;
	try
	{
	  await next(context);
	  status = context.Response.StatusCode;
	}
	catch (Exception error) when (IsClientAbort(context, error))
	{
	  status = ClientClosedRequest;
	  throw;
	}
	finally
	{
	  logger.Log(LevelOf(context, status), "HTTP {Method} {Route} responded {StatusCode} in {DurationMs} ms",
		  context.Request.Method, Route(context), status, (long)Stopwatch.GetElapsedTime(started).TotalMilliseconds);
	}
  }

  /// <summary>The matched route pattern, or the constant <see cref="Unmatched"/>; a request path is never logged.</summary>
  internal static string Route(HttpContext context) =>
	  (context.GetEndpoint() as RouteEndpoint)?.RoutePattern.RawText ?? Unmatched;

  internal static bool IsClientAbort(HttpContext context, Exception error) =>
	  error is OperationCanceledException && context.RequestAborted.IsCancellationRequested;

  private static LogLevel LevelOf(HttpContext context, int status) =>
	  status == ClientClosedRequest ? LogLevel.Warning
	  : context.Request.Path.StartsWithSegments(HealthPrefix) ? LogLevel.Debug
	  : LogLevel.Information;
}
