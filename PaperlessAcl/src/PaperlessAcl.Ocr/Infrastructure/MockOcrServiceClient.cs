using PaperlessAcl.Abstractions;
using PaperlessAcl.Ocr.Interfaces;
using PaperlessAcl.Ocr.Models.Contract;

namespace PaperlessAcl.Ocr.Infrastructure;

/// <summary>
/// Configurable behavior of the OCR microservice mock.
/// </summary>
public sealed record MockOcrBehavior(
    TimeSpan Latency = default,
    string Outcome = OcrOutcomes.Success,
    string ExtractedText = "mock extracted text",
    int PageCount = 1,
    Exception? Throw = null,
    bool Retryable = false,
    string? FailureReason = null);

/// <summary>
/// Mock of the OCR microservice for development and tests. Replaced
/// by the broker client once the transport ADR lands.
/// </summary>
public sealed class MockOcrServiceClient : IOcrServiceClient
{
    private static readonly byte[] MinimalPdfBytes =
        """
        %PDF-1.4
        1 0 obj<</Type/Catalog/Pages 2 0 R>>endobj
        2 0 obj<</Type/Pages/Kids[3 0 R]/Count 1>>endobj
        3 0 obj<</Type/Page/Parent 2 0 R/MediaBox[0 0 612 792]>>endobj
        trailer<</Root 1 0 R>>
        """u8.ToArray();

    private readonly IClaimCheckStore? _claimCheck;
    private readonly MockOcrBehavior _behavior;

    public MockOcrServiceClient(IClaimCheckStore? claimCheck = null, MockOcrBehavior? behavior = null)
    {
        _claimCheck = claimCheck;
        _behavior = behavior ?? new MockOcrBehavior();
    }

    public async Task<EventEnvelope<OcrCompletedPayload>> ProcessOcrJobAsync(
        EventEnvelope<DocumentReceivedPayload> requestEvent,
        CancellationToken ct = default)
    {
        if (_behavior.Latency > TimeSpan.Zero)
        {
            await Task.Delay(_behavior.Latency, ct);
        }

        if (_behavior.Throw is not null)
        {
            throw _behavior.Throw;
        }

        var produceArchive = _behavior.Outcome == OcrOutcomes.Success
            && requestEvent.Payload.Options.ProduceArchive;
        string? archiveObjectKey = null;
        if (produceArchive)
        {
            archiveObjectKey = $"jobs/{requestEvent.JobId}/output/archive.pdf";
            if (_claimCheck is not null)
            {
                using var pdf = new MemoryStream(MinimalPdfBytes, writable: false);
                await _claimCheck.PutAsync(archiveObjectKey, pdf, "application/pdf", ct);
            }
        }

        var payload = new OcrCompletedPayload(
            Outcome: _behavior.Outcome,
            ExtractedText: _behavior.Outcome == OcrOutcomes.Success ? _behavior.ExtractedText : null,
            ArchiveObjectKey: archiveObjectKey,
            ArchiveChecksum: _behavior.Outcome == OcrOutcomes.Success ? "mock-checksum" : null,
            PageCount: _behavior.PageCount,
            ProcessingDurationSeconds: _behavior.Latency.TotalSeconds,
            EngineUsed: "mock",
            FailureReason: _behavior.FailureReason,
            Retryable: _behavior.Retryable);

        return new EventEnvelope<OcrCompletedPayload>(
            EventId: Guid.NewGuid(),
            EventType: "ocr.completed",
            SchemaVersion: "1.0",
            JobId: requestEvent.JobId,
            CorrelationId: requestEvent.CorrelationId,
            Traceparent: requestEvent.Traceparent,
            OccurredAt: DateTimeOffset.UtcNow,
            Payload: payload);
    }
}
