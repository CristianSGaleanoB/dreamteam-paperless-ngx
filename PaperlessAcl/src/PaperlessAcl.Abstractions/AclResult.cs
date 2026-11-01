namespace PaperlessAcl.Abstractions;

/// <summary>
/// Typed result the ACL returns to the Django worker.
/// Infrastructure exceptions never escape through it.
/// </summary>
public sealed record AclResult<T>
{
    public bool IsSuccess { get; init; }
    public T? Value { get; init; }
    public string? ErrorCode { get; init; }
    public string? ErrorMessage { get; init; }
    public bool IsRetryable { get; init; }
    public int Attempts { get; init; }

    /// <summary>
    /// Job this result belongs to. Empty when there is no associated job.
    /// </summary>
    public Guid JobId { get; init; }

    public static AclResult<T> Success(T value, int attempts = 1) =>
        new() { IsSuccess = true, Value = value, Attempts = attempts };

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
