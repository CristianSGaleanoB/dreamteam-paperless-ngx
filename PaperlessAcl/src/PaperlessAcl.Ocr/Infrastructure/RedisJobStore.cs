using PaperlessAcl.Abstractions;
using StackExchange.Redis;

namespace PaperlessAcl.Ocr.Infrastructure;

/// <summary>
/// Options for the JobStore on Valkey/Redis.
/// </summary>
public sealed class RedisOptions
{
    /// <summary>Historical job-store/transport connection settings; never expose private values.</summary>
    public string ConnectionString { get; set; } = "localhost:6379";
}

/// <summary>Retained v1 job-ID status store backed by expiring Valkey/Redis hashes.</summary>
/// <remarks>This historical store is not the active PostgreSQL service job store or Django receipt authority. Registration and subsequent field/expiry writes are separate broker operations; the supplied CancellationToken is not forwarded to those Redis calls.</remarks>
public sealed class RedisJobStore : IJobStore
{
    /// <summary>Seven-day retention refreshed by historical status updates.</summary>
    private static readonly TimeSpan Retention = TimeSpan.FromDays(7);

    /// <summary>Historical broker database used for job-ID hash records.</summary>
    private readonly IDatabase _db;

    /// <summary>Requires a configured historical broker multiplexer.</summary>
    /// <param name="connection">Existing shared broker connection whose lifetime remains with its owner.</param>
    public RedisJobStore(IConnectionMultiplexer connection)
    {
        ArgumentNullException.ThrowIfNull(connection);
        _db = connection.GetDatabase();
    }

    /// <summary>Builds the historical ACL job hash key.</summary>
    /// <param name="jobId">Historical ACL job identity; distinct from active request/generation identity.</param>
    /// <returns>The historical job hash key.</returns>
    private static string Key(Guid jobId) => $"acl:job:{jobId}";

    /// <summary>Creates historical job registration using createdAt as the first-writer marker, then writes status fields and retention.</summary>
    /// <param name="jobId">Historical ACL job identity; distinct from active request/generation identity.</param>
    /// <param name="correlationId">Correlation identity propagated with the job.</param>
    /// <param name="ct">Cooperative cancellation for this operation and its delegated I/O.</param>
    /// <returns>A task yielding true only when this call creates the historical job registration marker.</returns>
    public async Task<bool> TryRegisterJobAsync(Guid jobId, Guid correlationId, CancellationToken ct = default)
    {
        var key = Key(jobId);
        var created = await _db.HashSetAsync(
            key, "createdAt", DateTimeOffset.UtcNow.ToUnixTimeSeconds(), When.NotExists);
        if (!created)
        {
            return false;
        }

        await _db.HashSetAsync(key, new HashEntry[]
        {
            new("correlationId", correlationId.ToString()),
            new("status", (int)JobStatus.Pending),
            new("attempts", 1),
        });
        await _db.KeyExpireAsync(key, Retention);
        return true;
    }

    /// <summary>Reads and maps the retained historical job hash.</summary>
    /// <param name="jobId">Historical ACL job identity; distinct from active request/generation identity.</param>
    /// <param name="ct">Cooperative cancellation for this operation and its delegated I/O.</param>
    /// <returns>A task yielding the historical job-ID status record, or null when absent.</returns>
    public async Task<JobRecord?> GetJobAsync(Guid jobId, CancellationToken ct = default)
    {
        var entries = await _db.HashGetAllAsync(Key(jobId));
        if (entries.Length == 0)
        {
            return null;
        }

        var fields = entries.ToDictionary(e => (string)e.Name!, e => (string?)e.Value);
        return new JobRecord(
            JobId: jobId,
            CorrelationId: Guid.Parse(fields["correlationId"]!),
            Status: (JobStatus)int.Parse(fields.GetValueOrDefault("status") ?? "0"),
            CreatedAt: DateTimeOffset.FromUnixTimeSeconds(long.Parse(fields["createdAt"]!)),
            CompletedAt: fields.TryGetValue("completedAt", out var done) && done is not null
                ? DateTimeOffset.FromUnixTimeSeconds(long.Parse(done))
                : null,
            ErrorReason: fields.GetValueOrDefault("errorReason"),
            ProcessAttempts: int.Parse(fields.GetValueOrDefault("attempts") ?? "1"));
    }

    /// <summary>Updates historical status, increments attempts and refreshes retention through separate broker calls.</summary>
    /// <param name="jobId">Historical ACL job identity; distinct from active request/generation identity.</param>
    /// <param name="status">Historical ACL processing status to retain.</param>
    /// <param name="errorReason">Optional historical diagnostic detail.</param>
    /// <param name="ct">Cooperative cancellation for this operation and its delegated I/O.</param>
    public async Task UpdateJobStatusAsync(Guid jobId, JobStatus status, string? errorReason = null, CancellationToken ct = default)
    {
        var key = Key(jobId);
        var entries = new List<HashEntry>
        {
            new("status", (int)status),
        };
        if (status is JobStatus.Completed or JobStatus.Failed or JobStatus.TimedOut)
        {
            entries.Add(new HashEntry("completedAt", DateTimeOffset.UtcNow.ToUnixTimeSeconds()));
        }
        if (errorReason is not null)
        {
            entries.Add(new HashEntry("errorReason", errorReason));
        }

        await _db.HashSetAsync(key, entries.ToArray());
        await _db.HashIncrementAsync(key, "attempts");
        await _db.KeyExpireAsync(key, Retention);
    }

    /// <summary>Checks whether historical hash status is completed, failed or timed out.</summary>
    /// <param name="jobId">Historical ACL job identity; distinct from active request/generation identity.</param>
    /// <param name="ct">Cooperative cancellation for this operation and its delegated I/O.</param>
    /// <returns>A task yielding true when historical status is completed, failed or timed out.</returns>
    public async Task<bool> IsJobAlreadyProcessedAsync(Guid jobId, CancellationToken ct = default)
    {
        var status = await _db.HashGetAsync(Key(jobId), "status");
        if (!status.HasValue)
        {
            return false;
        }

        return (JobStatus)(int)status is JobStatus.Completed or JobStatus.Failed or JobStatus.TimedOut;
    }
}
