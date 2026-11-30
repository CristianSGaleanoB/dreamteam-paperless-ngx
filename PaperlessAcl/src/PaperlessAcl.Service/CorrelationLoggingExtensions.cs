namespace PaperlessAcl.Service;

/// <summary>Registers the request-observability pipeline in the order that keeps every line inside the correlation scope.</summary>
public static class CorrelationLoggingExtensions
{
  /// <summary>Correlation scope, then exception logging, then the request summary; place it before authentication.</summary>
  public static IApplicationBuilder UseCorrelationLogging(this IApplicationBuilder app) => app
	  .UseMiddleware<CorrelationMiddleware>()
	  .UseMiddleware<UnhandledExceptionLoggingMiddleware>()
	  .UseMiddleware<RequestSummaryMiddleware>();
}
