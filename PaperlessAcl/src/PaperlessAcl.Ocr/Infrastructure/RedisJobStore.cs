using PaperlessAcl.Abstractions;
using StackExchange.Redis;

namespace PaperlessAcl.Ocr.Infrastructure;

/// <summary>
/// Options for the JobStore on Valkey/Redis.
/// </summary>
public sealed class RedisOptions
{
    public string ConnectionString { get; set; } = "localhost:6379";
}

public sealed class RedisJobStore : IJobStore
{
    private static readonly TimeSpan Retention = TimeSpan.FromDays(7);

    private readonly IDatabase _db;

    public RedisJobStore(IConnectionMultiplexer connection)
    {
        ArgumentNullException.ThrowIfNull(connection);
        _db = connection.GetDatabase();
    }

    private static string Key(Guid jobId) => $"acl:job:{jobId}";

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
