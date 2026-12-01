using Microsoft.Extensions.Logging;

namespace PaperlessAcl.Tests;

/// <summary>One captured log line with its structured state and the scopes active when it was written.</summary>
internal sealed record LogEntry(string Category, LogLevel Level, string Text, Exception? Exception,
	IReadOnlyDictionary<string, object?> State, IReadOnlyList<IReadOnlyDictionary<string, object?>> Scopes)
{
  /// <summary>The single CorrelationId scope value, or null when the line has none.</summary>
  public string? CorrelationId => Scopes.SingleOrDefault(scope => scope.ContainsKey("CorrelationId"))?["CorrelationId"] as string;

  public bool IsRequestSummary => Category.EndsWith("RequestSummaryMiddleware", StringComparison.Ordinal);
}

/// <summary>Logger provider that records every line together with its scopes, as the JSON console formatter sees them.</summary>
internal sealed class CaptureLogs : ILoggerProvider, ISupportExternalScope
{
  private readonly List<LogEntry> _entries = [];
  private IExternalScopeProvider _scopes = new LoggerExternalScopeProvider();

  /// <summary>Everything the ACL itself logged; framework categories run outside the request scope.</summary>
  public LogEntry[] Application()
  {
	lock (_entries) return _entries.Where(entry => !entry.Category.StartsWith("Microsoft", StringComparison.Ordinal)).ToArray();
  }

  /// <summary>Waits until a captured application line matches, so assertions never race the server's last write.</summary>
  public async Task<LogEntry> WaitFor(Func<LogEntry, bool> match)
  {
	for (var attempt = 0; attempt < 250; attempt++)
	{
	  if (Application().FirstOrDefault(match) is { } found) return found;
	  await Task.Delay(20);
	}
	throw new TimeoutException("Expected log line was not written.");
  }

  public ILogger CreateLogger(string categoryName) => new CategoryLogger(this, categoryName);

  public void SetScopeProvider(IExternalScopeProvider scopeProvider) => _scopes = scopeProvider;

  public void Dispose() { }

  private void Add(string category, LogLevel level, string text, Exception? exception, object? state)
  {
	var scopes = new List<IReadOnlyDictionary<string, object?>>();
	_scopes.ForEachScope((scope, list) =>
	{
	  if (scope is IEnumerable<KeyValuePair<string, object>> pairs)
		list.Add(pairs.ToDictionary(pair => pair.Key, pair => (object?)pair.Value));
	}, scopes);
	var values = state is IEnumerable<KeyValuePair<string, object?>> fields
		? fields.ToDictionary(pair => pair.Key, pair => pair.Value) : new Dictionary<string, object?>();
	lock (_entries) _entries.Add(new LogEntry(category, level, text, exception, values, scopes));
  }

  private sealed class CategoryLogger(CaptureLogs owner, string category) : ILogger
  {
	public IDisposable? BeginScope<TState>(TState state) where TState : notnull => owner._scopes.Push(state);

	public bool IsEnabled(LogLevel logLevel) => true;

	public void Log<TState>(LogLevel logLevel, EventId eventId, TState state, Exception? exception,
		Func<TState, Exception?, string> formatter) => owner.Add(category, logLevel, formatter(state, exception), exception, state);
  }
}
