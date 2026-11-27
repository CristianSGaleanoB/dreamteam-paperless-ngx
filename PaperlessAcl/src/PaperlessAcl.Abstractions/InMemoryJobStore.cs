using System.Collections.Concurrent;

namespace PaperlessAcl.Abstractions;

/// <summary>
/// In-memory implementation. For tests and local development only.
/// Replaced by a shared durable store in deployment.
/// </summary>
public sealed class InMemoryJobStore : IJobStore
{
    /// <summary>Process-local concurrent historical job records; restart loses this state.</summary>
    private readonly ConcurrentDictionary<Guid, JobRecord> _jobs = new();

    /// <summary>Adds a historical Pending record only when the job ID is absent.</summary>
    /// <param name="jobId">Historical ACL job identity; distinct from active request/generation identity.</param>
    /// <param name="correlationId">Correlation identity propagated with the job.</param>
    /// <param name="ct">Cooperative cancellation for this operation and its delegated I/O.</param>
    /// <returns>A task yielding true only when this call creates the historical job registration marker.</returns>
    public Task<bool> TryRegisterJobAsync(Guid jobId, Guid correlationId, CancellationToken ct = default)
    {
        var record = new JobRecord(jobId, correlationId, JobStatus.Pending, DateTimeOffset.UtcNow);
        return Task.FromResult(_jobs.TryAdd(jobId, record));
    }

    /// <summary>Returns the current process-local historical job record, if present.</summary>
    /// <param name="jobId">Historical ACL job identity; distinct from active request/generation identity.</param>
    /// <param name="ct">Cooperative cancellation for this operation and its delegated I/O.</param>
    /// <returns>A task yielding the historical job-ID status record, or null when absent.</returns>
    public Task<JobRecord?> GetJobAsync(Guid jobId, CancellationToken ct = default)
    {
        _jobs.TryGetValue(jobId, out var record);
        return Task.FromResult(record);
    }

    /// <summary>Updates or inserts historical status and increments attempts on an existing record.</summary>
    /// <param name="jobId">Historical ACL job identity; distinct from active request/generation identity.</param>
    /// <param name="status">Historical ACL processing status to retain.</param>
    /// <param name="errorReason">Optional historical diagnostic detail.</param>
    /// <param name="ct">Cooperative cancellation for this operation and its delegated I/O.</param>
    public Task UpdateJobStatusAsync(Guid jobId, JobStatus status, string? errorReason = null, CancellationToken ct = default)
    {
        _jobs.AddOrUpdate(
            jobId,
            id => new JobRecord(id, Guid.Empty, status, DateTimeOffset.UtcNow, DateTimeOffset.UtcNow, errorReason),
            (id, existing) => existing with
            {
                Status = status,
                CompletedAt = status is JobStatus.Completed or JobStatus.Failed or JobStatus.TimedOut
                    ? DateTimeOffset.UtcNow
                    : existing.CompletedAt,
                ErrorReason = errorReason ?? existing.ErrorReason,
                ProcessAttempts = existing.ProcessAttempts + 1,
            });

        return Task.CompletedTask;
    }

    /// <summary>Tests the historical terminal-state set without claiming canonical document application.</summary>
    /// <param name="jobId">Historical ACL job identity; distinct from active request/generation identity.</param>
    /// <param name="ct">Cooperative cancellation for this operation and its delegated I/O.</param>
    /// <returns>A task yielding true when historical status is completed, failed or timed out.</returns>
    public Task<bool> IsJobAlreadyProcessedAsync(Guid jobId, CancellationToken ct = default)
    {
        if (_jobs.TryGetValue(jobId, out var existing))
        {
            return Task.FromResult(existing.Status is JobStatus.Completed or JobStatus.Failed or JobStatus.TimedOut);
        }

        return Task.FromResult(false);
    }
}
