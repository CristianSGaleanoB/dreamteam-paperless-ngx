namespace PaperlessAcl.Search;

/// <summary>Per-call transport budget, including response-body transfer.</summary>
public sealed record SearchHttpOptions
{
    public TimeSpan RequestTimeout { get; }
    public int MaxResponseBytes { get; }

    public SearchHttpOptions(TimeSpan? requestTimeout = null, int maxResponseBytes = 4 * 1024 * 1024)
    {
        var timeout = requestTimeout ?? TimeSpan.FromSeconds(30);
        if (timeout < TimeSpan.FromMilliseconds(1) || timeout > TimeSpan.FromMinutes(5))
            throw new ArgumentOutOfRangeException(nameof(requestTimeout));
        if (maxResponseBytes is < 1 or > 64 * 1024 * 1024)
            throw new ArgumentOutOfRangeException(nameof(maxResponseBytes));
        RequestTimeout = timeout;
        MaxResponseBytes = maxResponseBytes;
    }
}
