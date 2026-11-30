using PaperlessAcl.Contracts;

namespace PaperlessAcl.Service;

/// <summary>Read access to the correlation id the correlation middleware attached to the current request.</summary>
public static class RequestCorrelation
{
  /// <summary>The request's log-safe correlation id, or null when the correlation middleware did not run.</summary>
  public static string? GetCorrelationId(this HttpContext context) => context.Items[CorrelationHeader.ScopeKey] as string;
}
