using System.Text.Json;
using PaperlessAcl.Abstractions;
using PaperlessAcl.Ocr.Infrastructure;
using PaperlessAcl.Ocr.Models.Contract;

namespace PaperlessAcl.EchoWorker;

/// <summary>
/// TEMPORARY TEST HARNESS. Not the OCR microservice: consumes
/// DocumentReceived, writes a minimal PDF to the Claim Check, and publishes
/// OcrCompleted with fixed text. Removed when the real service arrives.
/// </summary>
public sealed class EchoWorkerService : BackgroundService
{
    private static readonly byte[] MinimalPdfBytes =
        """
        %PDF-1.4
        1 0 obj<</Type/Catalog/Pages 2 0 R>>endobj
        2 0 obj<</Type/Pages/Kids[3 0 R]/Count 1>>endobj
        3 0 obj<</Type/Page/Parent 2 0 R/MediaBox[0 0 612 792]>>endobj
        trailer<</Root 1 0 R>>
        """u8.ToArray();

    private static readonly JsonSerializerOptions WriteJson = new()
    {
        PropertyNamingPolicy = JsonNamingPolicy.CamelCase,
    };

    private static readonly JsonSerializerOptions ReadJson = new()
    {
        PropertyNameCaseInsensitive = true,
    };

    private readonly StackExchange.Redis.IDatabase _db;
    private readonly IClaimCheckStore _claimCheck;
    private readonly ILogger<EchoWorkerService> _logger;
    private readonly int _delayMs;

    public EchoWorkerService(
        StackExchange.Redis.IConnectionMultiplexer connection,
        IClaimCheckStore claimCheck,
        ILogger<EchoWorkerService> logger,
        int delayMs = 0)
    {
        ArgumentNullException.ThrowIfNull(connection);
        _db = connection.GetDatabase();
        _claimCheck = claimCheck ?? throw new ArgumentNullException(nameof(claimCheck));
        _logger = logger ?? throw new ArgumentNullException(nameof(logger));
        _delayMs = delayMs;
    }

    protected override async Task ExecuteAsync(CancellationToken stoppingToken)
    {
        _logger.LogWarning("EchoWorker started: TEST HARNESS, not the OCR microservice.");
        var tail = await _db.StreamRangeAsync(
            OcrStreams.DocumentReceived, "-", "+", count: 1,
            messageOrder: StackExchange.Redis.Order.Descending);
        var position = tail.Length == 0 ? "0-0" : tail[0].Id.ToString();

        while (!stoppingToken.IsCancellationRequested)
        {
            var entries = await _db.StreamReadAsync(OcrStreams.DocumentReceived, position, count: 10);
            foreach (var entry in entries)
            {
                position = entry.Id.ToString();
                await HandleAsync((string?)entry["envelope"], stoppingToken);
            }

            await Task.Delay(TimeSpan.FromMilliseconds(200), stoppingToken);
        }
    }

    private async Task HandleAsync(string? raw, CancellationToken ct)
    {
        if (string.IsNullOrWhiteSpace(raw))
        {
            return;
        }

        EventEnvelope<DocumentReceivedPayload>? request;
        try
        {
            request = JsonSerializer.Deserialize<EventEnvelope<DocumentReceivedPayload>>(raw, ReadJson);
        }
        catch (JsonException)
        {
            request = null;
        }

        if (request is null)
        {
            await _db.StreamAddAsync(
                OcrStreams.DeadLetter,
                new[] { new StackExchange.Redis.NameValueEntry("raw", raw) });
            return;
        }

        if (_delayMs > 0)
        {
            await Task.Delay(_delayMs, ct);
        }

        string? archiveKey = null;
        if (request.Payload.Options.ProduceArchive)
        {
            archiveKey = $"jobs/{request.JobId}/output/archive.pdf";
            using var pdf = new MemoryStream(MinimalPdfBytes, writable: false);
            await _claimCheck.PutAsync(archiveKey, pdf, "application/pdf", ct);
        }

        var completion = new EventEnvelope<OcrCompletedPayload>(
            EventId: Guid.NewGuid(),
            EventType: "ocr.completed",
            SchemaVersion: "1.0",
            JobId: request.JobId,
            CorrelationId: request.CorrelationId,
            Traceparent: request.Traceparent,
            OccurredAt: DateTimeOffset.UtcNow,
            Payload: new OcrCompletedPayload(
                Outcome: OcrOutcomes.Success,
                ExtractedText: "echo worker test text",
                ArchiveObjectKey: archiveKey,
                ArchiveChecksum: archiveKey is null ? null : "echo-checksum",
                PageCount: 1,
                ProcessingDurationSeconds: _delayMs / 1000.0,
                EngineUsed: "echo-worker"));

        await _db.StreamAddAsync(
            OcrStreams.Completed,
            "envelope",
            JsonSerializer.Serialize(completion, WriteJson),
            maxLength: 10000,
            useApproximateMaxLength: true);

        _logger.LogInformation("Job {JobId} completed.", request.JobId);
    }
}
