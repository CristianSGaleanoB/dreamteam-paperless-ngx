using PaperlessAcl.Contracts;
using StackExchange.Redis;
using System.Collections.Concurrent;

namespace PaperlessAcl.Ocr.Infrastructure.EventIntegration;

public static class IntegrationStreams
{
    // Separate namespace: never reinterpret the prototype channels as the new contract.
    public const string Requests = "ocr.integration.document-received.v1";
    public const string Outcomes = "ocr.integration.outcomes.v1";
}

public sealed record StreamDelivery(string Id, string Body);
public interface IEventStreams
{
    Task<string> AddAsync(string stream, string body, CancellationToken ct);
    Task<IReadOnlyList<StreamDelivery>> ReadAsync(string stream, string group, string consumer,
        long reclaimAfterMilliseconds, CancellationToken ct);
    Task AckAsync(string stream, string group, string id, CancellationToken ct);
}

/// <summary>Existing StackExchange.Redis client, consumer groups and explicit reclaim.
/// No trimming: retention must be approved against receipts/replay before deployment.</summary>
public sealed class ValkeyEventStreams(IDatabase database) : IEventStreams
{
    private readonly ConcurrentDictionary<(string Stream, string Group), RedisValue> reclaimCursors = new();
    public async Task<string> AddAsync(string stream, string body, CancellationToken ct) =>
        (await database.StreamAddAsync(stream, "envelope", body).WaitAsync(ct)).ToString();

    public async Task<IReadOnlyList<StreamDelivery>> ReadAsync(string stream, string group,
        string consumer, long reclaimAfterMilliseconds, CancellationToken ct)
    {
        if (reclaimAfterMilliseconds < 1) throw new ArgumentOutOfRangeException(nameof(reclaimAfterMilliseconds));
        try { await database.StreamCreateConsumerGroupAsync(stream, group, "0-0", true).WaitAsync(ct); }
        catch (RedisServerException ex) when (ex.Message.StartsWith("BUSYGROUP", StringComparison.Ordinal)) { }
        // One bounded scan page per call; retain the cursor so later pending entries
        // are not starved behind active entries. Restart may safely resume at zero.
        var key = (stream, group);
        var cursor = reclaimCursors.GetOrAdd(key, "0-0");
        var reclaimed = await database.StreamAutoClaimAsync(stream, group, consumer,
            reclaimAfterMilliseconds, cursor, count: 32).WaitAsync(ct);
        reclaimCursors[key] = reclaimed.NextStartId;
        if (reclaimed.ClaimedEntries.Length > 0) return Convert(reclaimed.ClaimedEntries);
        return Convert(await database.StreamReadGroupAsync(stream, group, consumer, ">", count: 32).WaitAsync(ct));
    }

    private static IReadOnlyList<StreamDelivery> Convert(StreamEntry[] entries) =>
        entries.Select(e => new StreamDelivery(e.Id.ToString(),
            e.Values.FirstOrDefault(v => v.Name == "envelope").Value.ToString())).ToArray();

    public async Task AckAsync(string stream, string group, string id, CancellationToken ct) =>
        _ = await database.StreamAcknowledgeAsync(stream, group, id).WaitAsync(ct);
}

public enum PublicationStatus { Accepted, Unknown, Rejected }
public sealed record Publication(PublicationStatus Status, string? StreamId = null, string? SafeCode = null);

public sealed class EventPublisher(IEventStreams streams, EventContracts contracts, int attempts = 3)
{
    private readonly int maximumAttempts = attempts is >= 1 and <= 5
        ? attempts : throw new ArgumentOutOfRangeException(nameof(attempts));

    public async Task<Publication> PublishAsync(string stream, string raw, CancellationToken ct = default)
    {
        try { contracts.Read(raw); }
        catch (ContractException ex) { return new(PublicationStatus.Rejected, SafeCode: ex.Code); }
        for (var attempt = 0; attempt < maximumAttempts; attempt++)
        {
            try { return new(PublicationStatus.Accepted, await streams.AddAsync(stream, raw, ct)); }
            catch (Exception ex) when (ex is RedisConnectionException or RedisTimeoutException or TimeoutException)
            {
                if (attempt + 1 < maximumAttempts) await Task.Delay(TimeSpan.FromMilliseconds(25 * (attempt + 1)), ct);
            }
            catch (OperationCanceledException) { return new(PublicationStatus.Unknown, SafeCode: "PUBLICATION_UNKNOWN"); }
        }
        return new(PublicationStatus.Unknown, SafeCode: "PUBLICATION_UNKNOWN");
    }
}
