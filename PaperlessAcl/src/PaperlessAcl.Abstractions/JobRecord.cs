namespace PaperlessAcl.Abstractions;

public enum JobStatus
{
    Pending,
    Running,
    Completed,
    Failed,
    TimedOut,
}

public sealed record JobRecord(
    Guid JobId,
    Guid CorrelationId,
    JobStatus Status,
    DateTimeOffset CreatedAt,
    DateTimeOffset? CompletedAt = null,
    string? ErrorReason = null,
    int ProcessAttempts = 1);
