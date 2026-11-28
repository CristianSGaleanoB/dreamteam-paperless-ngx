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
    /// <summary>Historical v1 prototype request stream.</summary>
    public const string DocumentReceived = "ocr.document-received.v1";
    /// <summary>Historical v1 prototype completion stream.</summary>
    public const string Completed = "ocr.completed.v1";
    /// <summary>Historical prototype malformed-completion stream.</summary>
    public const string DeadLetter = "ocr.dead-letter.v1";
}

/// <summary>
/// Transport over Valkey Streams. Publishes the job and waits for the
/// completion correlated by jobId. No consumer groups on purpose: each
/// waiter filters only its own job and competes with nobody yet.
/// </summary>
/// <remarks>Retained historical compatibility path. It uses a tail cursor rather than consumer groups and approximate request-stream trimming; these are not the active G5 durable receipt/recovery guarantees.</remarks>
public sealed class StreamsOcrServiceClient : IOcrServiceClient
{
    /// <summary>Historical camel-case envelope serialization.</summary>
    private static readonly JsonSerializerOptions WriteJson = new()
    {
        PropertyNamingPolicy = JsonNamingPolicy.CamelCase,
    };

    /// <summary>Historical case-insensitive completion deserialization.</summary>
    private static readonly JsonSerializerOptions ReadJson = new()
    {
        PropertyNameCaseInsensitive = true,
    };

    /// <summary>Historical broker database used for tail-based request/wait transport.</summary>
    private readonly IDatabase _db;

    /// <summary>Binds the retained prototype transport to an existing broker connection.</summary>
    /// <param name="connection">Existing shared broker connection whose lifetime remains with its owner.</param>
    public StreamsOcrServiceClient(IConnectionMultiplexer connection)
    {
        ArgumentNullException.ThrowIfNull(connection);
        _db = connection.GetDatabase();
    }

    /// <summary>Publishes the historical v1 request and scans completions after the observed tail for the matching job ID.</summary>
    /// <param name="requestEvent">Historical v1 request envelope.</param>
    /// <param name="ct">Cooperative cancellation for this operation and its delegated I/O.</param>
    /// <returns>A task yielding a historical v1 completion correlated with the supplied job identity.</returns>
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

    /// <summary>Reads the latest historical completion cursor before publication.</summary>
    /// <param name="stream">Historical completion stream whose current tail is observed before a new request.</param>
    /// <returns>A task yielding the observed latest completion entry, or 0-0 for an empty stream.</returns>
    private async Task<string> TailIdAsync(string stream)
    {
        var tail = await _db.StreamRangeAsync(stream, "-", "+", count: 1, messageOrder: Order.Descending);
        return tail.Length == 0 ? "0-0" : tail[0].Id.ToString();
    }

    /// <summary>Recognizes a matching job ID and distinguishes a malformed matching completion from unrelated traffic.</summary>
    /// <param name="raw">Serialized retained envelope to validate and publish.</param>
    /// <param name="jobId">Historical ACL job identity; distinct from active request/generation identity.</param>
    /// <returns>A matching historical completion or poison marker, or null for unrelated/unreadable identity.</returns>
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

    /// <summary>Creates a historical invalid-event completion after the matching malformed envelope is copied to dead-letter.</summary>
    /// <param name="request">Validated request envelope to process.</param>
    /// <returns>A historical v1 completion correlated with the supplied job identity.</returns>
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
