namespace PaperlessAcl.Contracts;

/// <summary>
/// The one correlation abstraction: header name, log scope key and the parsing rules every ACL entry point
/// shares. Each helper keeps the acceptance rule of the endpoint that uses it, so consumer contracts are unchanged.
/// </summary>
public static class CorrelationHeader
{
  /// <summary>Request and response header carrying the end-to-end correlation id.</summary>
  public const string Name = "X-Correlation-Id";

  /// <summary>Key of the logging scope (and of the per-request item) holding the correlation id.</summary>
  public const string ScopeKey = "CorrelationId";

  /// <summary>Longest caller-supplied id that is accepted into logs.</summary>
  public const int MaxLogSafeLength = 64;

  /// <summary>
  /// Id for logs and responses: the single supplied value when it is log-safe (strict UUIDs are canonicalized),
  /// otherwise a new GUID. Missing, repeated, unsafe and oversized values are never trusted.
  /// </summary>
  public static string Resolve(IReadOnlyList<string?> values)
  {
	if (values.Count == 1 && values[0] is { } value)
	{
	  if (Guid.TryParseExact(value, "D", out var uuid)) return uuid.ToString("D");
	  if (IsLogSafe(value)) return value;
	}
	return Guid.NewGuid().ToString("D");
  }

  /// <summary>True for 1..<see cref="MaxLogSafeLength"/> ASCII letters, digits, '-', '_', '.' and ':'.</summary>
  public static bool IsLogSafe(string? value) =>
	  value is { Length: > 0 and <= MaxLogSafeLength } &&
	  value.All(c => char.IsAsciiLetterOrDigit(c) || c is '-' or '_' or '.' or ':');

  /// <summary>Search contract rule: exactly one value, a UUID in the canonical 8-4-4-4-12 form.</summary>
  public static bool TryGetUuid(IReadOnlyList<string?> values, out Guid id)
  {
	id = Guid.Empty;
	return values.Count == 1 && Guid.TryParseExact(values[0], "D", out id);
  }

  /// <summary>Configuration-proxy rule: exactly one value that parses as a GUID in any standard form.</summary>
  public static bool TryGetGuid(IReadOnlyList<string?> values, out Guid id)
  {
	id = Guid.Empty;
	return values.Count == 1 && Guid.TryParse(values[0], out id);
  }

  /// <summary>OCR rule: exactly one value, identical to the identity committed in the request body.</summary>
  public static bool Matches(IReadOnlyList<string?> values, string? expected) =>
	  values.Count == 1 && expected is not null && string.Equals(values[0], expected, StringComparison.Ordinal);
}
