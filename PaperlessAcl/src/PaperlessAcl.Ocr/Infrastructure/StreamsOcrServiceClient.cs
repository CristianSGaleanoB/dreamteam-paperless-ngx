using System.Text.Json;
using PaperlessAcl.Abstractions;
using PaperlessAcl.Ocr.Interfaces;
using PaperlessAcl.Ocr.Models.Contract;
using StackExchange.Redis;

namespace PaperlessAcl.Ocr.Infrastructure;

/// <summary>
/// Stream names. Versioned like the contract channels.
/// </summary>
public static class OcrStreams
{
    public const string DocumentReceived = "ocr.document-received.v1";
    public const string Completed = "ocr.completed.v1";
    public const string DeadLetter = "ocr.dead-letter.v1";
}

/// <summary>
/// Transport over Valkey Streams. Publishes the job and waits for the
/// completion correlated by jobId. No consumer groups on purpose: each
/// waiter filters only its own job and competes with nobody yet.
/// </summary>
public sealed class StreamsOcrServiceClient : IOcrServiceClient
{
    private static readonly JsonSerializerOptions WriteJson = new()
    {
        PropertyNamingPolicy = JsonNamingPolicy.CamelCase,
    };

    private static readonly JsonSerializerOptions ReadJson = new()
    {
        PropertyNameCaseInsensitive = true,
    };

    private readonly IDatabase _db;

    public StreamsOcrServiceClient(IConnectionMultiplexer connection)
    {
        ArgumentNullException.ThrowIfNull(connection);
        _db = connection.GetDatabase();
    }

    public async Task<EventEnvelope<OcrCompletedPayload>> ProcessOcrJobAsync(
        EventEnvelope<DocumentReceivedPayload> requestEvent,
        CancellationToken ct = default)
    {
        var position = await TailIdAsync(OcrStreams.Completed);

        await _db.StreamAddAsync(
            OcrStreams.DocumentReceived,
            "envelope",
            JsonSerializer.Serialize(requestEvent, WriteJson),
            maxLength: 10000,
            useApproximateMaxLength: true);

        while (true)
        {
            ct.ThrowIfCancellationRequested();
            var entries = await _db.StreamReadAsync(OcrStreams.Completed, position, count: 50);
            foreach (var entry in entries)
            {
                position = entry.Id.ToString();
                var raw = (string?)entry["envelope"];
                if (raw is null)
                {
                    continue;
                }

                var match = TryMatch(raw, requestEvent.JobId);
                if (match is null)
                {
                    continue;
                }

                if (match.Value.IsPoison)
                {
                    await _db.StreamAddAsync(
                        OcrStreams.DeadLetter,
                        new[] { new NameValueEntry("raw", raw), new NameValueEntry("reason", "unparseable-completion") });
                    return PoisonCompletion(requestEvent);
                }

                return match.Value.Envelope!;
            }

            await Task.Delay(TimeSpan.FromMilliseconds(100), ct);
        }
    }

    private async Task<string> TailIdAsync(string stream)
    {
        var tail = await _db.StreamRangeAsync(stream, "-", "+", count: 1, messageOrder: Order.Descending);
        return tail.Length == 0 ? "0-0" : tail[0].Id.ToString();
    }

    private static (EventEnvelope<OcrCompletedPayload>? Envelope, bool IsPoison)? TryMatch(string raw, Guid jobId)
    {
        Guid envelopeJobId;
        try
        {
            using var doc = JsonDocument.Parse(raw);
            if (!doc.RootElement.TryGetProperty("jobId", out var idProp) &&
                !doc.RootElement.TryGetProperty("JobId", out idProp))
            {
                return null;
            }

            envelopeJobId = idProp.GetGuid();
        }
        catch (JsonException)
        {
            return null;
        }

        if (envelopeJobId != jobId)
        {
            return null;
        }

        try
        {
            var envelope = JsonSerializer.Deserialize<EventEnvelope<OcrCompletedPayload>>(raw, ReadJson);
            return envelope is null ? (null, true) : (envelope, false);
        }
        catch (JsonException)
        {
            return (null, true);
        }
    }

    private static EventEnvelope<OcrCompletedPayload> PoisonCompletion(
        EventEnvelope<DocumentReceivedPayload> request) =>
        new(
            EventId: Guid.NewGuid(),
            EventType: "ocr.completed",
            SchemaVersion: "1.0",
            JobId: request.JobId,
            CorrelationId: request.CorrelationId,
            Traceparent: request.Traceparent,
            OccurredAt: DateTimeOffset.UtcNow,
            Payload: new OcrCompletedPayload(
                Outcome: OcrErrorCodes.InvalidEvent,
                ExtractedText: null,
                ArchiveObjectKey: null,
                ArchiveChecksum: null,
                PageCount: 0,
                ProcessingDurationSeconds: 0,
                EngineUsed: "unknown",
                FailureReason: "Unreadable completion; copied to dead-letter.",
                Retryable: false));
}
