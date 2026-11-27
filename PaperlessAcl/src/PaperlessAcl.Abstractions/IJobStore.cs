namespace PaperlessAcl.Abstractions;

/// <summary>
/// Status and idempotency port per job. The key is the jobId.
/// </summary>
public interface IJobStore
{
    /// <summary>Attempts to register a historical ACL job using its job ID as the idempotency key.</summary>
    /// <param name="jobId">Historical ACL job identity; distinct from active request/generation identity.</param>
    /// <param name="correlationId">Correlation identity propagated with the job.</param>
    /// <param name="ct">Cooperative cancellation for this operation and its delegated I/O.</param>
    /// <returns>A task yielding true only when this call creates the historical job registration marker.</returns>
    Task<bool> TryRegisterJobAsync(Guid jobId, Guid correlationId, CancellationToken ct = default);

    /// <summary>Reads historical ACL coordination state without returning document text.</summary>
    /// <param name="jobId">Historical ACL job identity; distinct from active request/generation identity.</param>
    /// <param name="ct">Cooperative cancellation for this operation and its delegated I/O.</param>
    /// <returns>A task yielding the historical job-ID status record, or null when absent.</returns>
    Task<JobRecord?> GetJobAsync(Guid jobId, CancellationToken ct = default);

    /// <summary>Records historical adapter status, completion time and attempt information.</summary>
    /// <param name="jobId">Historical ACL job identity; distinct from active request/generation identity.</param>
    /// <param name="status">Historical ACL processing status to retain.</param>
    /// <param name="errorReason">Optional historical diagnostic detail.</param>
    /// <param name="ct">Cooperative cancellation for this operation and its delegated I/O.</param>
    Task UpdateJobStatusAsync(Guid jobId, JobStatus status, string? errorReason = null, CancellationToken ct = default);

    /// <summary>Reports whether the historical ACL job is already completed, failed or timed out.</summary>
    /// <param name="jobId">Historical ACL job identity; distinct from active request/generation identity.</param>
    /// <param name="ct">Cooperative cancellation for this operation and its delegated I/O.</param>
    /// <returns>A task yielding true when historical status is completed, failed or timed out.</returns>
    Task<bool> IsJobAlreadyProcessedAsync(Guid jobId, CancellationToken ct = default);
}
