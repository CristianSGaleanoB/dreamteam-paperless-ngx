using PaperlessAcl.Contracts;
using StackExchange.Redis;
using System.Collections.Concurrent;

namespace PaperlessAcl.Ocr.Infrastructure.EventIntegration;

/// <summary>Separate namespace for the retained isolated contract-integration harness.</summary>
public static class IntegrationStreams
{
    // Separate namespace: never reinterpret the prototype channels as the new contract.
    /// <summary>Synthetic integration request stream; distinct from historical prototype and active configured Streams.</summary>
    public const string Requests = "ocr.integration.document-received.v1";
    /// <summary>Synthetic integration outcome stream; not the active configured result channel.</summary>
    public const string Outcomes = "ocr.integration.outcomes.v1";
}

/// <summary>Stream entry identity and serialized envelope delivered by the isolated integration transport.</summary>
/// <param name="Id">Broker delivery identity used for acknowledgement.</param>
/// <param name="Body">Immutable retained request or event body.</param>
public sealed record StreamDelivery(string Id, string Body);
/// <summary>Streams operations for the retained isolated file-journal integration exchange.</summary>
public interface IEventStreams
{
    /// <summary>Appends one isolated integration envelope and returns the broker entry identity.</summary>
    /// <param name="stream">Exact isolated integration stream identity.</param>
    /// <param name="body">Serialized event envelope to validate or retain.</param>
    /// <param name="ct">Cooperative cancellation for this operation and its delegated I/O.</param>
    /// <returns>A task yielding the broker entry identity returned by the append.</returns>
    Task<string> AddAsync(string stream, string body, CancellationToken ct);
    /// <summary>Reclaims idle pending or reads new integration deliveries under the specified group.</summary>
    /// <param name="stream">Exact isolated integration stream identity.</param>
    /// <param name="group">Consumer group owning the entry.</param>
    /// <param name="consumer">Consumer identity reclaiming or reading pending deliveries.</param>
    /// <param name="reclaimAfterMilliseconds">Positive minimum idle interval before pending delivery reclaim.</param>
    /// <param name="ct">Cooperative cancellation for this operation and its delegated I/O.</param>
    /// <returns>A task yielding bounded request/integration deliveries with their broker identities.</returns>
    Task<IReadOnlyList<StreamDelivery>> ReadAsync(string stream, string group, string consumer,
        long reclaimAfterMilliseconds, CancellationToken ct);
    /// <summary>Acknowledges one entry after the integration coordinator's journal policy is satisfied.</summary>
    /// <param name="stream">Exact isolated integration stream identity.</param>
    /// <param name="group">Consumer group owning the entry.</param>
    /// <param name="id">Exact broker entry identity.</param>
    /// <param name="ct">Cooperative cancellation for this operation and its delegated I/O.</param>
    Task AckAsync(string stream, string group, string id, CancellationToken ct);
}

/// <summary>Existing StackExchange.Redis client, consumer groups and explicit reclaim.
/// No trimming: retention must be approved against receipts/replay before deployment.</summary>
/// <param name="database">Configured Valkey database used by this transport.</param>
public sealed class ValkeyEventStreams(IDatabase database) : IEventStreams
{
    /// <summary>Per-stream/group scan hints for bounded XAUTOCLAIM; journal identity owns replay correctness.</summary>
    private readonly ConcurrentDictionary<(string Stream, string Group), RedisValue> reclaimCursors = new();
    /// <summary>Appends the isolated envelope without trimming stream history.</summary>
    /// <param name="stream">Exact isolated integration stream identity.</param>
    /// <param name="body">Serialized event envelope to validate or retain.</param>
    /// <param name="ct">Cooperative cancellation for this operation and its delegated I/O.</param>
    /// <returns>A task yielding the broker entry identity returned by the append.</returns>
    public async Task<string> AddAsync(string stream, string body, CancellationToken ct) =>
        (await database.StreamAddAsync(stream, "envelope", body).WaitAsync(ct)).ToString();

    /// <summary>Performs a bounded reclaim scan before reading new entries from the integration group.</summary>
    /// <param name="stream">Exact isolated integration stream identity.</param>
    /// <param name="group">Consumer group owning the entry.</param>
    /// <param name="consumer">Consumer identity reclaiming or reading pending deliveries.</param>
    /// <param name="reclaimAfterMilliseconds">Positive minimum idle interval before pending delivery reclaim.</param>
    /// <param name="ct">Cooperative cancellation for this operation and its delegated I/O.</param>
    /// <returns>A task yielding bounded request/integration deliveries with their broker identities.</returns>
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

    /// <summary>Projects broker entries to the isolated integration delivery shape.</summary>
    /// <param name="entries">Broker entries projected into isolated deliveries.</param>
    /// <returns>Bounded request/integration deliveries with their broker identities.</returns>
    private static IReadOnlyList<StreamDelivery> Convert(StreamEntry[] entries) =>
        entries.Select(e => new StreamDelivery(e.Id.ToString(),
            e.Values.FirstOrDefault(v => v.Name == "envelope").Value.ToString())).ToArray();

    /// <summary>Acknowledges one specified isolated integration entry.</summary>
    /// <param name="stream">Exact isolated integration stream identity.</param>
    /// <param name="group">Consumer group owning the entry.</param>
    /// <param name="id">Exact broker entry identity.</param>
    /// <param name="ct">Cooperative cancellation for this operation and its delegated I/O.</param>
    public async Task AckAsync(string stream, string group, string id, CancellationToken ct) =>
        _ = await database.StreamAcknowledgeAsync(stream, group, id).WaitAsync(ct);
}

/// <summary>Acceptance knowledge from the bounded synthetic integration publisher.</summary>
public enum PublicationStatus {
    /// <summary>A broker append returned an entry identity.</summary>
    Accepted,
    /// <summary>The send sequence did not establish whether publication occurred.</summary>
    Unknown,
    /// <summary>Contract validation rejected the envelope before publication.</summary>
    Rejected }
/// <summary>Synthetic publication acceptance knowledge and optional broker ID or safe rejection code.</summary>
/// <param name="Status">Confirmed, uncertain or rejected synthetic publication knowledge.</param>
/// <param name="SafeCode">Bounded non-sensitive rejection/failure code.</param>
/// <param name="StreamId">Broker entry identity returned only by a confirmed append.</param>
public sealed record Publication(PublicationStatus Status, string? StreamId = null, string? SafeCode = null);

/// <summary>Validates and makes bounded synthetic envelope append attempts without claiming exactly-once delivery.</summary>
/// <param name="streams">Streams transport used for append and acknowledgement.</param>
/// <param name="contracts">Validated event-contract boundary.</param>
/// <param name="attempts">Maximum append attempts for one synthetic publication call.</param>
public sealed class EventPublisher(IEventStreams streams, EventContracts contracts, int attempts = 3)
{
    /// <summary>Validated per-call append-attempt limit.</summary>
    private readonly int maximumAttempts = attempts is >= 1 and <= 5
        ? attempts : throw new ArgumentOutOfRangeException(nameof(attempts));

    /// <summary>Validates the frozen envelope and returns accepted, rejected or uncertain publication knowledge.</summary>
    /// <param name="stream">Exact isolated integration stream identity.</param>
    /// <param name="raw">Serialized retained envelope to validate and publish.</param>
    /// <param name="ct">Cooperative cancellation for this operation and its delegated I/O.</param>
    /// <returns>A task yielding confirmed, rejected or uncertain synthetic publication knowledge.</returns>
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
