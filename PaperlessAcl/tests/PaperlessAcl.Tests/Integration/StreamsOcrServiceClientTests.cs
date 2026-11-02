using System.Text.Json;
using PaperlessAcl.Abstractions;
using PaperlessAcl.Ocr.Infrastructure;
using PaperlessAcl.Ocr.Models.Contract;
using StackExchange.Redis;

namespace PaperlessAcl.Tests.Integration;

public sealed class StreamsOcrServiceClientTests
{
    private static readonly JsonSerializerOptions CamelCase = new()
    {
        PropertyNamingPolicy = JsonNamingPolicy.CamelCase,
    };

    private static (StreamsOcrServiceClient Client, IDatabase Db) CreateClient()
    {
        var connection = ConnectionMultiplexer.Connect(
            Environment.GetEnvironmentVariable("PAPERLESS_ACL_TEST_REDIS")!);
        return (new StreamsOcrServiceClient(connection), connection.GetDatabase());
    }

    private static EventEnvelope<DocumentReceivedPayload> Request() =>
        new(
            Guid.NewGuid(), "ocr.document-received", "1.0",
            Guid.NewGuid(), Guid.NewGuid(), "00-trace", DateTimeOffset.UtcNow,
            new DocumentReceivedPayload(
                "CONSUME", "jobs/x/input/a.pdf", "application/pdf", "c", 3,
                new OcrOptionsSnapshot("eng", "auto", "pdfa", true, false, 300)));

    private static EventEnvelope<OcrCompletedPayload> CompletionFor(
        EventEnvelope<DocumentReceivedPayload> request) =>
        new(
            Guid.NewGuid(), "ocr.completed", "1.0",
            request.JobId, request.CorrelationId, request.Traceparent,
            DateTimeOffset.UtcNow,
            new OcrCompletedPayload(
                OcrOutcomes.Success, "text", null, null, 1, 0.1, "test-worker"));

    [RequiresRedisFact]
    public async Task PublishedCompletion_IsReceived()
    {
        var (client, db) = CreateClient();
        var request = Request();
        using var cts = new CancellationTokenSource(TimeSpan.FromSeconds(15));

        var waiting = client.ProcessOcrJobAsync(request, cts.Token);
        await Task.Delay(300, CancellationToken.None);
        await db.StreamAddAsync(
            OcrStreams.Completed, "envelope",
            JsonSerializer.Serialize(CompletionFor(request), CamelCase));

        var completion = await waiting;

        Assert.Equal(request.JobId, completion.JobId);
        Assert.Equal(OcrOutcomes.Success, completion.Payload.Outcome);
    }

    [RequiresRedisFact]
    public async Task OtherJobCompletions_AreIgnored()
    {
        var (client, db) = CreateClient();
        var request = Request();
        var other = Request();
        using var cts = new CancellationTokenSource(TimeSpan.FromSeconds(15));

        var waiting = client.ProcessOcrJobAsync(request, cts.Token);
        await Task.Delay(300, CancellationToken.None);
        await db.StreamAddAsync(
            OcrStreams.Completed, "envelope",
            JsonSerializer.Serialize(CompletionFor(other), CamelCase));
        await db.StreamAddAsync(
            OcrStreams.Completed, "envelope",
            JsonSerializer.Serialize(CompletionFor(request), CamelCase));

        var completion = await waiting;

        Assert.Equal(request.JobId, completion.JobId);
    }

    [RequiresRedisFact]
    public async Task PoisonCompletion_GoesToDeadLetter()
    {
        var (client, db) = CreateClient();
        var request = Request();
        using var cts = new CancellationTokenSource(TimeSpan.FromSeconds(15));

        var waiting = client.ProcessOcrJobAsync(request, cts.Token);
        await Task.Delay(300, CancellationToken.None);
        await db.StreamAddAsync(
            OcrStreams.Completed, "envelope",
            $"{{\"jobId\":\"{request.JobId}\",\"payload\":123}}");

        var completion = await waiting;

        Assert.Equal(OcrErrorCodes.InvalidEvent, completion.Payload.Outcome);
        Assert.False(completion.Payload.Retryable);

        var dead = await db.StreamRangeAsync(OcrStreams.DeadLetter, "-", "+", count: 10);
        Assert.Contains(dead, e => ((string?)e["raw"])!.Contains(request.JobId.ToString()));
    }

    [RequiresRedisFact]
    public async Task NoCompletion_HonorsCancellation()
    {
        var (client, _) = CreateClient();
        using var cts = new CancellationTokenSource(TimeSpan.FromMilliseconds(400));

        await Assert.ThrowsAnyAsync<OperationCanceledException>(
            () => client.ProcessOcrJobAsync(Request(), cts.Token));
    }
}
