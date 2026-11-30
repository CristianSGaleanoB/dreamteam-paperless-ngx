using PaperlessAcl.Contracts;

namespace PaperlessAcl.Service;

/// <summary>Resolves one validated id per request, echoes it, and scopes the rest of the pipeline with it.</summary>
internal sealed class CorrelationMiddleware(RequestDelegate next, ILogger<CorrelationMiddleware> logger)
{
  public async Task InvokeAsync(HttpContext context)
  {
	var id = CorrelationHeader.Resolve(context.Request.Headers[CorrelationHeader.Name]);
	context.Items[CorrelationHeader.ScopeKey] = id;
	context.Response.Headers[CorrelationHeader.Name] = id;
	using (logger.BeginScope(new KeyValuePair<string, object>[] { new(CorrelationHeader.ScopeKey, id) }))
	  await next(context);
  }
}
