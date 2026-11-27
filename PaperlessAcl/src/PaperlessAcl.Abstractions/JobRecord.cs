namespace PaperlessAcl.Abstractions;

/// <summary>Historical ACL adapter job status; separate from OCR Service durable processing and Django application state.</summary>
public enum JobStatus
{
    /// <summary>The historical ACL registered the job.</summary>
    Pending,
    /// <summary>The historical adapter is attempting transport processing.</summary>
    Running,
    /// <summary>The historical adapter handled a successful completion.</summary>
    Completed,
    /// <summary>The historical adapter recorded failure.</summary>
    Failed,
    /// <summary>The historical adapter exhausted its timeout attempts.</summary>
    TimedOut,
}

/// <summary>Historical ACL job coordination record keyed by job ID, not the active request/generation protocol.</summary>
/// <param name="JobId">Historical ACL job identity.</param>
/// <param name="CorrelationId">Correlation identity propagated across component boundaries.</param>
/// <param name="Status">Historical ACL job status; it does not describe canonical Django document application.</param>
/// <param name="CreatedAt">Original durable creation timestamp.</param>
/// <param name="CompletedAt">Historical terminal status timestamp, if recorded.</param>
/// <param name="ErrorReason">Historical status detail.</param>
/// <param name="ProcessAttempts">Historical adapter status/attempt counter.</param>
public sealed record JobRecord(
    Guid JobId,
    Guid CorrelationId,
    JobStatus Status,
    DateTimeOffset CreatedAt,
    DateTimeOffset? CompletedAt = null,
    string? ErrorReason = null,
    int ProcessAttempts = 1);
