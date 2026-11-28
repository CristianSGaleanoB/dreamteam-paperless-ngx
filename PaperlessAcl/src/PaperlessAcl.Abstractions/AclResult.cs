namespace PaperlessAcl.Abstractions;

/// <summary>
/// Typed result the ACL returns to the Django worker.
/// It is a result shape, not an exception-sanitization boundary; historical callers
/// can still propagate exceptions or supply diagnostic messages.
/// </summary>
/// <typeparam name="T">Type of the historical adapter success value.</typeparam>
public sealed record AclResult<T>
{
    /// <summary>Whether the historical adapter produced a successful legacy-shaped value.</summary>
    public bool IsSuccess { get; init; }
    /// <summary>Legacy-shaped result present on success.</summary>
    public T? Value { get; init; }
    /// <summary>Failure code returned by the historical adapter.</summary>
    public string? ErrorCode { get; init; }
    /// <summary>Historical adapter diagnostic text; callers must not assume provider exceptions are sanitized.</summary>
    public string? ErrorMessage { get; init; }
    /// <summary>Retry recommendation returned by the historical adapter.</summary>
    public bool IsRetryable { get; init; }
    /// <summary>Number of historical adapter attempts reported with this result.</summary>
    public int Attempts { get; init; }

    /// <summary>
    /// Job this result belongs to. Empty when there is no associated job.
    /// </summary>
    public Guid JobId { get; init; }

    /// <summary>Creates a successful historical adapter result.</summary>
    /// <param name="value">Historical adapter success value returned to the caller.</param>
    /// <param name="attempts">Historical attempt count or bounded publisher attempts.</param>
    /// <returns>A historical adapter success or failure record carrying the supplied value or diagnostic.</returns>
    public static AclResult<T> Success(T value, int attempts = 1) =>
        new() { IsSuccess = true, Value = value, Attempts = attempts };

    /// <summary>Creates a failed historical adapter result with retry and attempt information.</summary>
    /// <param name="errorCode">Historical adapter failure code.</param>
    /// <param name="errorMessage">Historical diagnostic message returned by the adapter.</param>
    /// <param name="isRetryable">Whether the historical failure recommends retry.</param>
    /// <param name="attempts">Historical attempt count or bounded publisher attempts.</param>
    /// <returns>A historical adapter success or failure record carrying the supplied value or diagnostic.</returns>
    public static AclResult<T> Failure(
        string errorCode,
        string errorMessage,
        bool isRetryable = false,
        int attempts = 1) =>
        new()
        {
            IsSuccess = false,
            ErrorCode = errorCode,
            ErrorMessage = errorMessage,
            IsRetryable = isRetryable,
            Attempts = attempts,
        };
}
