namespace PaperlessAcl.Service;

/// <summary>Logs an unhandled exception inside the correlation scope, then rethrows so the host still answers 500.</summary>
internal sealed class UnhandledExceptionLoggingMiddleware(RequestDelegate next, ILogger<UnhandledExceptionLoggingMiddleware> logger)
{
  public async Task InvokeAsync(HttpContext context)
  {
	try
	{
	  await next(context);
	}
	catch (Exception error) when (!RequestSummaryMiddleware.IsClientAbort(context, error))
	{
	  logger.LogError(error, "Unhandled exception processing {Method} {Route}",
		  context.Request.Method, RequestSummaryMiddleware.Route(context));
	  throw;
	}
  }
}
