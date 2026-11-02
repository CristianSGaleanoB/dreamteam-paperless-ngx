using PaperlessAcl.Abstractions;

namespace PaperlessAcl.Ocr.Infrastructure;

/// <summary>
/// Observable status of a job. Read-only, never carries the text.
/// </summary>
public sealed record OcrJobStatus(Guid JobId, JobStatus Status, string? Detail = null);

/// <summary>
/// Status lookup by jobId. In production it validates a service JWT.
/// </summary>
public interface IOcrStatusClient
{
    Task<OcrJobStatus?> GetJobStatusAsync(Guid jobId, CancellationToken ct = default);
}

/// <summary>
/// Status read from the local JobStore. Minimal projection until the transport ADR.
/// </summary>
public sealed class JobStoreOcrStatusClient : IOcrStatusClient
{
    private readonly IJobStore _jobStore;

    public JobStoreOcrStatusClient(IJobStore jobStore)
    {
        _jobStore = jobStore ?? throw new ArgumentNullException(nameof(jobStore));
    }

    public async Task<OcrJobStatus?> GetJobStatusAsync(Guid jobId, CancellationToken ct = default)
    {
        var record = await _jobStore.GetJobAsync(jobId, ct);
        return record is null ? null : new OcrJobStatus(record.JobId, record.Status, record.ErrorReason);
    }
}
