using PaperlessAcl.Abstractions;
using PaperlessAcl.Ocr.Infrastructure;
using PaperlessAcl.Ocr.Interfaces;
using PaperlessAcl.Ocr.Models.Contract;

namespace PaperlessAcl.Tests;

internal sealed class RecordingClaimCheckStore : IClaimCheckStore
{
    private readonly InMemoryClaimCheckStore _inner = new();

    public List<string> Puts { get; } = [];
    public List<string> Deletes { get; } = [];

    public async Task PutAsync(string objectKey, Stream content, string? contentType = null, CancellationToken ct = default)
    {
        Puts.Add(objectKey);
        await _inner.PutAsync(objectKey, content, contentType, ct);
    }

    public Task<Stream?> GetAsync(string objectKey, CancellationToken ct = default) =>
        _inner.GetAsync(objectKey, ct);

    public async Task DeleteAsync(string objectKey, CancellationToken ct = default)
    {
        Deletes.Add(objectKey);
        await _inner.DeleteAsync(objectKey, ct);
    }
}

internal sealed class RecordingOcrServiceClient : IOcrServiceClient
{
    private readonly Func<EventEnvelope<DocumentReceivedPayload>, CancellationToken, Task<EventEnvelope<OcrCompletedPayload>>> _handler;

    public List<EventEnvelope<DocumentReceivedPayload>> Requests { get; } = [];

    public RecordingOcrServiceClient(
        Func<EventEnvelope<DocumentReceivedPayload>, CancellationToken, Task<EventEnvelope<OcrCompletedPayload>>> handler)
    {
        _handler = handler;
    }

    public async Task<EventEnvelope<OcrCompletedPayload>> ProcessOcrJobAsync(
        EventEnvelope<DocumentReceivedPayload> requestEvent,
        CancellationToken ct = default)
    {
        Requests.Add(requestEvent);
        return await _handler(requestEvent, ct);
    }
}

internal static class TestEvents
{
    public static EventEnvelope<OcrCompletedPayload> Completed(
        EventEnvelope<DocumentReceivedPayload> request,
        string outcome = OcrOutcomes.Success,
        string? archiveObjectKey = "jobs/test/output/archive.pdf") =>
        new(
            EventId: Guid.NewGuid(),
            EventType: "ocr.completed",
            SchemaVersion: "1.0",
            JobId: request.JobId,
            CorrelationId: request.CorrelationId,
            Traceparent: request.Traceparent,
            OccurredAt: DateTimeOffset.UtcNow,
            Payload: new OcrCompletedPayload(
                Outcome: outcome,
                ExtractedText: outcome == OcrOutcomes.Success ? "hello world" : null,
                ArchiveObjectKey: outcome == OcrOutcomes.Success ? archiveObjectKey : null,
                ArchiveChecksum: outcome == OcrOutcomes.Success ? "abc123" : null,
                PageCount: 2,
                ProcessingDurationSeconds: 0.5,
                EngineUsed: "test"));
}
