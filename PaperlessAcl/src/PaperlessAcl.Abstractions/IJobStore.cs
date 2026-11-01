namespace PaperlessAcl.Abstractions;

/// <summary>
/// Status and idempotency port per job. The key is the jobId.
/// </summary>
public interface IJobStore
{
    Task<bool> TryRegisterJobAsync(Guid jobId, Guid correlationId, CancellationToken ct = default);

    Task<JobRecord?> GetJobAsync(Guid jobId, CancellationToken ct = default);

    Task UpdateJobStatusAsync(Guid jobId, JobStatus status, string? errorReason = null, CancellationToken ct = default);

    Task<bool> IsJobAlreadyProcessedAsync(Guid jobId, CancellationToken ct = default);
}
