using PaperlessAcl.Abstractions;

namespace PaperlessAcl.Ocr.Infrastructure;

/// <summary>
/// Observable status of a job. Read-only, never carries the text.
/// </summary>
/// <param name="JobId">Historical ACL job identity.</param>
/// <param name="Status">Historical local ACL job status returned by the diagnostic client.</param>
/// <param name="Detail">Historical status diagnostic detail without recognized text.</param>
public sealed record OcrJobStatus(Guid JobId, JobStatus Status, string? Detail = null);

/// <summary>
/// Historical job-ID status lookup. The current implementation reads the local job store;
/// this interface does not validate a JWT or retrieve processing results.
/// </summary>
public interface IOcrStatusClient
{
    /// <summary>Reads historical ACL job status; authentication is a hosting concern, not enforced by this interface.</summary>
    /// <param name="jobId">Historical ACL job identity; distinct from active request/generation identity.</param>
    /// <param name="ct">Cooperative cancellation for this operation and its delegated I/O.</param>
    /// <returns>A task yielding historical ACL status without recognized text, or null for an unknown job.</returns>
    Task<OcrJobStatus?> GetJobStatusAsync(Guid jobId, CancellationToken ct = default);
}

/// <summary>
/// Status read from the local JobStore. Minimal projection until the transport ADR.
/// </summary>
public sealed class JobStoreOcrStatusClient : IOcrStatusClient
{
    /// <summary>Historical ACL status store; no service REST result lookup occurs.</summary>
    private readonly IJobStore _jobStore;

    /// <summary>Requires the historical local job-status boundary.</summary>
    /// <param name="jobStore">Historical job-ID status/idempotency boundary.</param>
    public JobStoreOcrStatusClient(IJobStore jobStore)
    {
        _jobStore = jobStore ?? throw new ArgumentNullException(nameof(jobStore));
    }

    /// <summary>Projects historical job state and detail without returning OCR text.</summary>
    /// <param name="jobId">Historical ACL job identity; distinct from active request/generation identity.</param>
    /// <param name="ct">Cooperative cancellation for this operation and its delegated I/O.</param>
    /// <returns>A task yielding historical ACL status without recognized text, or null for an unknown job.</returns>
    public async Task<OcrJobStatus?> GetJobStatusAsync(Guid jobId, CancellationToken ct = default)
    {
        var record = await _jobStore.GetJobAsync(jobId, ct);
        return record is null ? null : new OcrJobStatus(record.JobId, record.Status, record.ErrorReason);
    }
}
