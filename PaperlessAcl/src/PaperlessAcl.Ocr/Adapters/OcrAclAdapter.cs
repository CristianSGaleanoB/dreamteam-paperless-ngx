using Microsoft.Extensions.Logging;
using Microsoft.Extensions.Logging.Abstractions;
using PaperlessAcl.Abstractions;
using PaperlessAcl.Ocr.Infrastructure;
using PaperlessAcl.Ocr.Interfaces;
using PaperlessAcl.Ocr.Mapping;
using PaperlessAcl.Ocr.Models.Contract;
using PaperlessAcl.Ocr.Models.Legacy;

namespace PaperlessAcl.Ocr.Adapters;

/// <summary>Retained v1 adapter translating legacy models through the historical request/wait transport.</summary>
/// <remarks>This retained path is composed only by HistoricalOcrHosting when enabled. It uses v1 job-ID envelopes, separate retries and optional S3 claim checks. The active G5 connector instead preserves Django-owned intent and receipt identity. Returning a LegacyDocumentResult does not write a Django document.</remarks>
public sealed class OcrAclAdapter : IOcrAclAdapter
{
    /// <summary>Historical transport or mock used to publish and wait for a v1 completion.</summary>
    private readonly IOcrServiceClient _ocrServiceClient;
    /// <summary>Historical job-ID status/idempotency store; not canonical document authority.</summary>
    private readonly IJobStore _jobStore;
    /// <summary>Optional historical object-key file exchange.</summary>
    private readonly IClaimCheckStore? _claimCheck;
    /// <summary>Historical adapter logger used for cleanup failures.</summary>
    private readonly ILogger<OcrAclAdapter> _logger;
    /// <summary>Configured retries after the initial historical request attempt.</summary>
    private readonly int _maxRetries;
    /// <summary>Per-attempt timeout for the historical transport/wait operation.</summary>
    private readonly TimeSpan _timeout;

    /// <summary>Binds the retained v1 transport, job store and optional claim-check exchange.</summary>
    /// <param name="ocrServiceClient">Historical v1 request/wait transport or mock.</param>
    /// <param name="jobStore">Historical job-ID status/idempotency boundary.</param>
    /// <param name="claimCheck">Optional historical object-key artifact exchange.</param>
    /// <param name="maxRetries">Historical retries after the initial request attempt.</param>
    /// <param name="timeout">Optional historical per-attempt timeout.</param>
    /// <param name="logger">Structured logger used for payload-free processing and failure observations.</param>
    public OcrAclAdapter(
        IOcrServiceClient ocrServiceClient,
        IJobStore jobStore,
        IClaimCheckStore? claimCheck = null,
        int maxRetries = 2,
        TimeSpan? timeout = null,
        ILogger<OcrAclAdapter>? logger = null)
    {
        _ocrServiceClient = ocrServiceClient ?? throw new ArgumentNullException(nameof(ocrServiceClient));
        _jobStore = jobStore ?? throw new ArgumentNullException(nameof(jobStore));
        _claimCheck = claimCheck;
        _maxRetries = maxRetries;
        _timeout = timeout ?? TimeSpan.FromSeconds(5);
        _logger = logger ?? NullLogger<OcrAclAdapter>.Instance;
    }

    /// <summary>Registers new historical job/correlation identities, maps legacy input and runs the configured bounded request/wait attempts.</summary>
    /// <param name="legacyDoc">Legacy document input projected into the historical v1 contract.</param>
    /// <param name="config">Resolved legacy OCR configuration for historical translation.</param>
    /// <param name="inputContent">Optional original bytes staged through the historical claim check.</param>
    /// <param name="ct">Cooperative cancellation for this operation and its delegated I/O.</param>
    /// <returns>A task yielding historical adapter handling result with legacy-shaped output or failure information.</returns>
    public async Task<AclResult<LegacyDocumentResult>> ProcessDocumentAsync(
        LegacyConsumableDocument legacyDoc,
        LegacyOcrConfig config,
        Stream? inputContent = null,
        CancellationToken ct = default)
    {
        ArgumentNullException.ThrowIfNull(legacyDoc);
        ArgumentNullException.ThrowIfNull(config);

        var jobId = Guid.NewGuid();
        var correlationId = Guid.NewGuid();

        await _jobStore.TryRegisterJobAsync(jobId, correlationId, ct);

        var payload = OcrContractMapper.ToDocumentReceived(
            legacyDoc, config, jobId, (int)_timeout.TotalSeconds);

        if (inputContent is not null)
        {
            if (_claimCheck is null)
            {
                throw new InvalidOperationException(
                    "Input content was provided but no Claim Check is configured.");
            }

            await _claimCheck.PutAsync(payload.ObjectKey, inputContent, legacyDoc.MimeType, ct);
        }

        var requestEvent = new EventEnvelope<DocumentReceivedPayload>(
            EventId: Guid.NewGuid(),
            EventType: "ocr.document-received",
            SchemaVersion: OcrContractMapper.SchemaVersion,
            JobId: jobId,
            CorrelationId: correlationId,
            Traceparent: $"00-{correlationId:N}-0000000000000001-01",
            OccurredAt: DateTimeOffset.UtcNow,
            Payload: payload);

        var attempt = 0;
        while (true)
        {
            ct.ThrowIfCancellationRequested();
            attempt++;

            try
            {
                using var cts = CancellationTokenSource.CreateLinkedTokenSource(ct);
                cts.CancelAfter(_timeout);

                await _jobStore.UpdateJobStatusAsync(jobId, JobStatus.Running, ct: ct);
                var completedEvent = await _ocrServiceClient.ProcessOcrJobAsync(requestEvent, cts.Token);

                var handled = await HandleOcrCompletedEventAsync(completedEvent, legacyDoc.DocumentId, ct);
                if (handled.IsSuccess)
                {
                    await TryCleanupAsync(
                        payload.ObjectKey, completedEvent.Payload.ArchiveObjectKey, jobId, ct);
                }

                return handled with { Attempts = attempt, JobId = jobId };
            }
            catch (OperationCanceledException) when (!ct.IsCancellationRequested)
            {
                if (attempt > _maxRetries)
                {
                    await _jobStore.UpdateJobStatusAsync(jobId, JobStatus.TimedOut, OcrErrorCodes.Timeout, ct);
                    return AclResult<LegacyDocumentResult>.Failure(
                        OcrErrorCodes.Timeout,
                        $"The OCR microservice did not respond within {_timeout.TotalSeconds}s after {attempt} attempts.",
                        isRetryable: true,
                        attempts: attempt)
                        with
                    { JobId = jobId };
                }
            }
            catch (Exception ex)
            {
                if (attempt > _maxRetries)
                {
                    await _jobStore.UpdateJobStatusAsync(jobId, JobStatus.Failed, ex.Message, ct);
                    return AclResult<LegacyDocumentResult>.Failure(
                        OcrErrorCodes.ServiceUnavailable,
                        $"OCR microservice communication failed: {ex.Message}",
                        isRetryable: true,
                        attempts: attempt)
                        with
                    { JobId = jobId };
                }
            }

            await Task.Delay(TimeSpan.FromMilliseconds(50 * attempt), ct);
        }
    }

    /// <summary>Validates historical completion shape, checks job terminal status and returns a legacy-shaped result with optional archive bytes.</summary>
    /// <param name="completedEvent">Historical v1 completion envelope correlated by job ID.</param>
    /// <param name="documentId">Existing legacy document identity, when available.</param>
    /// <param name="ct">Cooperative cancellation for this operation and its delegated I/O.</param>
    /// <returns>A task yielding historical adapter handling result with legacy-shaped output or failure information.</returns>
    public async Task<AclResult<LegacyDocumentResult>> HandleOcrCompletedEventAsync(
        EventEnvelope<OcrCompletedPayload> completedEvent,
        int? documentId = null,
        CancellationToken ct = default)
    {
        ArgumentNullException.ThrowIfNull(completedEvent);

        if (string.IsNullOrWhiteSpace(completedEvent.Payload.Outcome))
        {
            return AclResult<LegacyDocumentResult>.Failure(
                OcrErrorCodes.InvalidEvent,
                "The OcrCompleted event carries no outcome.",
                isRetryable: false);
        }

        if (await _jobStore.IsJobAlreadyProcessedAsync(completedEvent.JobId, ct))
        {
            return AclResult<LegacyDocumentResult>.Failure(
                OcrErrorCodes.DuplicateEvent,
                $"The event for job {completedEvent.JobId} was already applied. Duplicate discarded.",
                isRetryable: false)
                with
            { JobId = completedEvent.JobId };
        }

        var payload = completedEvent.Payload;
        if (payload.Outcome != OcrOutcomes.Success)
        {
            await _jobStore.UpdateJobStatusAsync(completedEvent.JobId, JobStatus.Failed, payload.FailureReason, ct);
            return AclResult<LegacyDocumentResult>.Failure(
                payload.Outcome,
                payload.FailureReason ?? "Error while the microservice processed the OCR.",
                payload.Retryable)
                with
            { JobId = completedEvent.JobId };
        }

        string? archiveContent = null;
        if (!string.IsNullOrWhiteSpace(payload.ArchiveObjectKey) && _claimCheck is not null)
        {
            await using var archiveStream = await _claimCheck.GetAsync(payload.ArchiveObjectKey, ct);
            if (archiveStream is null)
            {
                await _jobStore.UpdateJobStatusAsync(
                    completedEvent.JobId, JobStatus.Failed, OcrErrorCodes.ArchiveMissing, ct);
                return AclResult<LegacyDocumentResult>.Failure(
                    OcrErrorCodes.ArchiveMissing,
                    $"The microservice announced {payload.ArchiveObjectKey} but the file is not in the Claim Check.",
                    isRetryable: false)
                    with
                { JobId = completedEvent.JobId };
            }

            using var buffer = new MemoryStream();
            await archiveStream.CopyToAsync(buffer, ct);
            archiveContent = Convert.ToBase64String(buffer.ToArray());
        }

        var legacyResult = OcrContractMapper.ToLegacyResult(
            payload, completedEvent.JobId, documentId, archiveContent);

        await _jobStore.UpdateJobStatusAsync(completedEvent.JobId, JobStatus.Completed, ct: ct);
        return AclResult<LegacyDocumentResult>.Success(legacyResult) with { JobId = completedEvent.JobId };
    }

    /// <summary>Best-effort deletion of historical claim-check objects after successful handling; cleanup failure is logged.</summary>
    /// <param name="inputKey">Historical claim-check input object key.</param>
    /// <param name="outputKey">Optional historical result object key.</param>
    /// <param name="jobId">Historical ACL job identity; distinct from active request/generation identity.</param>
    /// <param name="ct">Cooperative cancellation for this operation and its delegated I/O.</param>
    private async Task TryCleanupAsync(
        string inputKey, string? outputKey, Guid jobId, CancellationToken ct)
    {
        if (_claimCheck is null)
        {
            return;
        }

        try
        {
            await _claimCheck.DeleteAsync(inputKey, ct);
            if (!string.IsNullOrWhiteSpace(outputKey))
            {
                await _claimCheck.DeleteAsync(outputKey, ct);
            }
        }
        catch (Exception ex)
        {
            _logger.LogWarning(ex, "Incomplete cleanup for job {JobId}.", jobId);
        }
    }
}
