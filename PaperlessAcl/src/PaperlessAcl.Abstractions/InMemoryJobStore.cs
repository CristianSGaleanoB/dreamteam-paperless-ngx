using System.Collections.Concurrent;

namespace PaperlessAcl.Abstractions;

/// <summary>
/// In-memory implementation. For tests and local development only.
/// Replaced by a shared durable store in deployment.
/// </summary>
public sealed class InMemoryJobStore : IJobStore
{
    private readonly ConcurrentDictionary<Guid, JobRecord> _jobs = new();

    public Task<bool> TryRegisterJobAsync(Guid jobId, Guid correlationId, CancellationToken ct = default)
    {
        var record = new JobRecord(jobId, correlationId, JobStatus.Pending, DateTimeOffset.UtcNow);
        return Task.FromResult(_jobs.TryAdd(jobId, record));
    }

    public Task<JobRecord?> GetJobAsync(Guid jobId, CancellationToken ct = default)
    {
        _jobs.TryGetValue(jobId, out var record);
        return Task.FromResult(record);
    }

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

    public Task<bool> IsJobAlreadyProcessedAsync(Guid jobId, CancellationToken ct = default)
    {
        if (_jobs.TryGetValue(jobId, out var existing))
        {
            return Task.FromResult(existing.Status is JobStatus.Completed or JobStatus.Failed or JobStatus.TimedOut);
        }

        return Task.FromResult(false);
    }
}
