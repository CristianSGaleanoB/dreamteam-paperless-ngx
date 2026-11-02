using Microsoft.Extensions.Logging;
using Microsoft.Extensions.Logging.Abstractions;
using PaperlessAcl.Abstractions;
using PaperlessAcl.Ocr.Infrastructure;
using PaperlessAcl.Ocr.Interfaces;
using PaperlessAcl.Ocr.Mapping;
using PaperlessAcl.Ocr.Models.Contract;
using PaperlessAcl.Ocr.Models.Legacy;

namespace PaperlessAcl.Ocr.Adapters;

public sealed class OcrAclAdapter : IOcrAclAdapter
{
    private readonly IOcrServiceClient _ocrServiceClient;
    private readonly IJobStore _jobStore;
    private readonly IClaimCheckStore? _claimCheck;
    private readonly ILogger<OcrAclAdapter> _logger;
    private readonly int _maxRetries;
    private readonly TimeSpan _timeout;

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
