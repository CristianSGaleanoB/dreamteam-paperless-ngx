using System.Security.Cryptography;
using System.Text.Json;
using PaperlessAcl.Contracts;
using PaperlessAcl.Ocr.Mapping;

namespace PaperlessAcl.Ocr.Infrastructure.G5;

/// <summary>Ephemeral handles are never receipt authority. Losing a handle leaves the
/// outcome pending; Django deduplicates the receipt and confirms a newly reclaimed handle.</summary>
public sealed class G5Connector
{
    private sealed record Candidate(string Client, string IntentDigest, G5Delivery Delivery,
        string Digest, string? EventId, string Disposition, DateTimeOffset Expires);
    /// <summary>Verified observations remain pending in the broker. Cache pressure may
    /// evict observations for progress; live confirmation handles remain protected.
    /// Eviction requires ordinary reclaim and never authorizes acknowledgement.</summary>
    private sealed record Deferred(string RequestId, G5Delivery Delivery);
    private readonly Dictionary<string, Candidate> candidates = new(StringComparer.Ordinal);
    private readonly Dictionary<string, Deferred> deferred = new(StringComparer.Ordinal);
    private readonly SemaphoreSlim gate = new(1, 1);
    private readonly G5Contracts contracts;
    private readonly IG5ConnectorTransport transport;
    private readonly IG5ConnectorArtifacts artifacts;
    private readonly TimeSpan handleLifetime;
    private readonly int maximumHandles;
    private readonly TimeProvider time;

    public G5Connector(G5Contracts contracts, IG5ConnectorTransport transport, IG5ConnectorArtifacts artifacts,
        TimeSpan handleLifetime, int maximumHandles, TimeProvider? clock = null)
    {
        if (handleLifetime <= TimeSpan.Zero || handleLifetime > TimeSpan.FromMinutes(1) || maximumHandles < 1)
            throw new ArgumentException("Explicit bounded confirmation policy required.");
        this.contracts = contracts; this.transport = transport; this.artifacts = artifacts;
        this.handleLifetime = handleLifetime; this.maximumHandles = maximumHandles; time = clock ?? TimeProvider.System;
    }

    public Task<G5ConnectorResponse> ExecuteAsync(G5ConnectorRequest request, string clientId, CancellationToken ct = default)
        => Execute(request, clientId, 1, "compare", ct);

    public Task<G5ConnectorResponse> ExecuteReprocessAsync(G5ConnectorRequest request, string clientId, CancellationToken ct = default)
        => Execute(request, clientId, 2, "authoritative", ct);

    public Task<G5ConnectorResponse> ExecuteIntakeAsync(G5ConnectorRequest request, string clientId, CancellationToken ct = default)
        => Execute(request, clientId, 3, "authoritative", ct);

    private async Task<G5ConnectorResponse> Execute(G5ConnectorRequest request, string clientId, int version, string purpose, CancellationToken ct)
    {
        ct.ThrowIfCancellationRequested();
        if (clientId != "paperless-django-ocr" || request.Version != version || request.Intent?.Context is not { } context ||
            context.Purpose != purpose || request.Operation is not ("dispatch" or "receive" or "confirm"))
            return new("rejected", SafeCode: "CONNECTOR_REQUEST");
        if (request.Intent.Input.ValueKind != JsonValueKind.Object || string.IsNullOrWhiteSpace(request.Intent.Snapshot))
            return new("rejected", SafeCode: "CONNECTOR_REQUEST");
        if ((version == 3) != context.DocumentId.StartsWith("intake:", StringComparison.Ordinal))
            return new("rejected", SafeCode: "CONNECTOR_REQUEST");
        var intentDigest = JsonCanonicalization.Digest(JsonSerializer.Serialize(request.Intent, G5ConnectorJson.Options));
        if (request.Operation == "confirm") return await Confirm(request, clientId, intentDigest, ct);
        if (request.ConfirmationHandle is not null || request.Receipt is not null)
            return new("rejected", SafeCode: "CONNECTOR_REQUEST");
        if (request.Operation == "dispatch")
        {
            var reservation = request.Reservation;
            if (reservation is null || reservation.PublisherToken == Guid.Empty || reservation.Revision < 1 ||
                reservation.SendCount is < 1 or > 3 || reservation.LeaseUntil <= time.GetUtcNow() ||
                request.Intent.AdmissionExpiresAt <= time.GetUtcNow())
                return new("rejected", SafeCode: "SEND_RESERVATION");
        }
        else if (request.Reservation is not null) return new("rejected", SafeCode: "CONNECTOR_REQUEST");
        string body;
        try
        {
            var input = await artifacts.ReadInputAsync(request.Intent, ct);
            body = new G5RequestPreparation(contracts).Prepare(context, request.Intent.Snapshot,
                request.Intent.Input, input, request.Intent.DeadlineSeconds);
        }
        catch (ContractException error) { return new("rejected", SafeCode: error.Code); }
        var requestDigest = JsonCanonicalization.Digest(body);
        if (request.Operation == "dispatch")
        {
            var now = time.GetUtcNow();
            var expires = request.Reservation!.LeaseUntil < request.Intent.AdmissionExpiresAt
                ? request.Reservation.LeaseUntil : request.Intent.AdmissionExpiresAt;
            if (expires <= now) return new("rejected", SafeCode: "SEND_RESERVATION");
            ct.ThrowIfCancellationRequested();
            using var sending = CancellationTokenSource.CreateLinkedTokenSource(ct);
            sending.CancelAfter(expires - now);
            try { await transport.PublishAsync(body, request.Intent.AdmissionExpiresAt, sending.Token); }
            catch (Exception error) when (error is TimeoutException or IOException or OperationCanceledException)
            { return new("unknown", body, requestDigest, SafeCode: "PUBLICATION_UNKNOWN"); }
            return new("confirmed", body, requestDigest);
        }
        await gate.WaitAsync(ct);
        try
        {
            Expire();
            var remembered = deferred.Values.FirstOrDefault(value => value.RequestId == context.RequestId);
            if (remembered is null && candidates.Count >= maximumHandles)
                return new("none", SafeCode: "RECEIPT_CAPACITY");
            IReadOnlyList<G5Delivery> deliveries = remembered is null ? await transport.ReceiveAsync(ct) : [remembered.Delivery];
            foreach (var delivery in deliveries)
            {
                var reason = transport.Verify(delivery);
                var validatedGeneral = false;
                string? eventId = null;
                if (reason is null)
                {
                    try
                    {
                        using var parsed = JsonDocument.Parse(contracts.Read(delivery.Body));
                        var outcome = parsed.RootElement;
                        var outcomeRequest = outcome.GetProperty("request_id").GetString()!;
                        if (outcomeRequest != context.RequestId)
                        {
                            if (!deferred.ContainsKey(delivery.Id) && MakeRoom())
                                deferred.TryAdd(delivery.Id, new(outcomeRequest, delivery));
                            continue;
                        }
                        deferred.Remove(delivery.Id);
                        contracts.ValidateOutcome(body, delivery.Body, context.AttemptGeneration,
                            request.Intent.Input.GetProperty("digest").GetString()!);
                        await artifacts.ValidateOutcomeAsync(request.Intent, delivery.Body, ct);
                        validatedGeneral = G5Contracts.IsGeneralSchema(outcome.GetProperty("schema_id").GetString());
                        eventId = outcome.GetProperty("event_id").GetString();
                    }
                    catch (ContractException error) { reason = error.Code; }
                }
                if (delivery.DeliveryCount > 3 && !validatedGeneral) reason = "DELIVERY_EXHAUSTED";
                if (!MakeRoom())
                    return new("none", SafeCode: "RECEIPT_CAPACITY");
                var digest = Convert.ToHexStringLower(SHA256.HashData(System.Text.Encoding.UTF8.GetBytes(delivery.Body)));
                var handle = Convert.ToHexStringLower(RandomNumberGenerator.GetBytes(32));
                var disposition = reason is null ? "received" : "quarantined";
                candidates.Add(handle, new(clientId, intentDigest, delivery, digest, reason is null ? eventId : null,
                    disposition, time.GetUtcNow() + handleLifetime));
                return new("candidate", body, requestDigest, reason is null ? delivery.Body : null, digest,
                    reason is null ? eventId : null, transport.OutcomeStream, transport.OutcomeGroup, delivery.Id,
                    handle, disposition, reason);
            }
            return new("none", SafeCode: candidates.Count + deferred.Count >= maximumHandles ? "RECEIPT_CAPACITY" : null);
        }
        finally { gate.Release(); }
    }

    private async Task<G5ConnectorResponse> Confirm(G5ConnectorRequest request, string client, string intentDigest, CancellationToken ct)
    {
        await gate.WaitAsync(ct);
        try
        {
            Expire();
            if (request.Reservation is not null || request.ConfirmationHandle is null ||
                !candidates.TryGetValue(request.ConfirmationHandle, out var candidate) ||
                candidate.Client != client || candidate.IntentDigest != intentDigest || request.Receipt is not { } receipt ||
                receipt.ReceiptId < 1 || receipt.EventId != candidate.EventId || receipt.BodyDigest != candidate.Digest ||
                receipt.Disposition != candidate.Disposition)
                return new("rejected", SafeCode: "RECEIPT_CONFIRMATION");
            await transport.AcknowledgeAsync(candidate.Delivery.Id, ct);
            return new("acknowledged");
        }
        finally { gate.Release(); }
    }

    private void Expire()
    {
        foreach (var key in candidates.Where(p => p.Value.Expires <= time.GetUtcNow()).Select(p => p.Key).ToArray())
            candidates.Remove(key);
    }

    private bool MakeRoom()
    {
        if (candidates.Count + deferred.Count < maximumHandles) return true;
        if (deferred.Count == 0) return false;
        deferred.Remove(deferred.Keys.First());
        return true;
    }
}
