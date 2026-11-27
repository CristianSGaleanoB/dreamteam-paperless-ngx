using OcrEventContracts = PaperlessAcl.Contracts.G5Contracts;
using System.Security.Cryptography;
using System.Text.Json;
using PaperlessAcl.Contracts;
using PaperlessAcl.Ocr.Mapping;

namespace PaperlessAcl.Ocr.Infrastructure.Events;

/// <summary>Ephemeral handles are never receipt authority. Losing a handle leaves the
/// outcome pending; Django deduplicates the receipt and confirms a newly reclaimed handle.</summary>
public sealed class OcrEventConnector
{
    /// <summary>Ephemeral client/intent-bound delivery evidence awaiting a committed Django receipt assertion.</summary>
    /// <param name="Client">Authenticated machine identity bound to the ephemeral handle.</param>
    /// <param name="IntentDigest">Digest binding the handle to the original Django intent.</param>
    /// <param name="Delivery">Pending broker delivery observed by the ACL.</param>
    /// <param name="Digest">Digest of exact observed delivery bytes.</param>
    /// <param name="EventId">Stable event identity.</param>
    /// <param name="Disposition">Classification of this bounded operation.</param>
    /// <param name="Expires">Absolute ephemeral-handle expiry.</param>
    private sealed record Candidate(string Client, string IntentDigest, OcrDelivery Delivery,
        string Digest, string? EventId, string Disposition, DateTimeOffset Expires);
    /// <summary>Verified observations remain pending in the broker. Cache pressure may
    /// evict observations for progress; live confirmation handles remain protected.
    /// Eviction requires ordinary reclaim and never authorizes acknowledgement.</summary>
    /// <param name="RequestId">Stable integration request identifier.</param>
    /// <param name="Delivery">Pending broker delivery observed by the ACL.</param>
    private sealed record Deferred(string RequestId, OcrDelivery Delivery);
    /// <summary>Live confirmation handles protected from cache-pressure eviction until expiry.</summary>
    private readonly Dictionary<string, Candidate> candidates = new(StringComparer.Ordinal);
    /// <summary>Verified observations for other requests; eviction leaves their broker entries pending.</summary>
    private readonly Dictionary<string, Deferred> deferred = new(StringComparer.Ordinal);
    /// <summary>Serializes delivery observation, ephemeral-handle mutation and confirmation.</summary>
    private readonly SemaphoreSlim gate = new(1, 1);
    /// <summary>Versioned processing-event validation and binding boundary.</summary>
    private readonly OcrEventContracts contracts;
    /// <summary>Authenticated signed-event transport; durable receipt authority remains Django-owned.</summary>
    private readonly IOcrEventTransport transport;
    /// <summary>Read-only held-input and outcome artifact validator.</summary>
    private readonly IOcrConnectorArtifacts artifacts;
    /// <summary>Maximum lifetime of a client/intent-bound confirmation handle.</summary>
    private readonly TimeSpan handleLifetime;
    /// <summary>Bound on combined live candidates and deferred observations.</summary>
    private readonly int maximumHandles;
    /// <summary>Clock used for reservation and ephemeral-handle expiry.</summary>
    private readonly TimeProvider time;

    /// <summary>Requires bounded confirmation policy and binds active event/held-artifact dependencies.</summary>
    /// <param name="contracts">Validated event-contract boundary.</param>
    /// <param name="artifacts">Artifact adapter used under live request holds.</param>
    /// <param name="handleLifetime">Bounded lifetime of ephemeral receipt-confirmation handles.</param>
    /// <param name="maximumHandles">Capacity for live confirmation handles and deferred observations.</param>
    /// <param name="clock">Optional clock for signing and admission/handle timing.</param>
    /// <param name="transport">Signed request/outcome event transport with explicit acknowledgement.</param>
    public OcrEventConnector(OcrEventContracts contracts, IOcrEventTransport transport, IOcrConnectorArtifacts artifacts,
        TimeSpan handleLifetime, int maximumHandles, TimeProvider? clock = null)
    {
        if (handleLifetime <= TimeSpan.Zero || handleLifetime > TimeSpan.FromMinutes(1) || maximumHandles < 1)
            throw new ArgumentException("Explicit bounded confirmation policy required.");
        this.contracts = contracts; this.transport = transport; this.artifacts = artifacts;
        this.handleLifetime = handleLifetime; this.maximumHandles = maximumHandles; time = clock ?? TimeProvider.System;
    }

    /// <summary>Runs a version-1 compare connector operation over Django-owned intent.</summary>
    /// <param name="request">Validated request envelope to process.</param>
    /// <param name="clientId">Authenticated Django machine-client identity.</param>
    /// <param name="ct">Cooperative cancellation for this operation and its delegated I/O.</param>
    /// <returns>A task yielding connector knowledge and checked receipt evidence, including an ephemeral handle when a candidate is returned.</returns>
    public Task<OcrConnectorResponse> ExecuteAsync(OcrConnectorRequest request, string clientId, CancellationToken ct = default)
        => Execute(request, clientId, 1, "compare", ct);

    /// <summary>Runs a version-2 authoritative existing-document connector operation.</summary>
    /// <param name="request">Validated request envelope to process.</param>
    /// <param name="clientId">Authenticated Django machine-client identity.</param>
    /// <param name="ct">Cooperative cancellation for this operation and its delegated I/O.</param>
    /// <returns>A task yielding connector knowledge and checked receipt evidence, including an ephemeral handle when a candidate is returned.</returns>
    public Task<OcrConnectorResponse> ExecuteReprocessAsync(OcrConnectorRequest request, string clientId, CancellationToken ct = default)
        => Execute(request, clientId, 2, "authoritative", ct);

    /// <summary>Runs a version-3 authoritative intake connector operation.</summary>
    /// <param name="request">Validated request envelope to process.</param>
    /// <param name="clientId">Authenticated Django machine-client identity.</param>
    /// <param name="ct">Cooperative cancellation for this operation and its delegated I/O.</param>
    /// <returns>A task yielding connector knowledge and checked receipt evidence, including an ephemeral handle when a candidate is returned.</returns>
    public Task<OcrConnectorResponse> ExecuteIntakeAsync(OcrConnectorRequest request, string clientId, CancellationToken ct = default)
        => Execute(request, clientId, 3, "authoritative", ct);

    /// <summary>Validates intent/reservation, maps and dispatches requests or observes checked outcomes without receipt authority.</summary>
    /// <remarks>Dispatch timeout or I/O failure returns unknown publication and never authorizes legacy fallback. Receive validates origin, request/outcome binding and held bytes before returning a candidate. Confirm is a trusted machine assertion that Django committed its receipt; losing ACL memory requires ordinary reclaim, not blind ACK.</remarks>
    /// <param name="request">Validated request envelope to process.</param>
    /// <param name="clientId">Authenticated Django machine-client identity.</param>
    /// <param name="version">Connector operation revision selecting compare, reprocess or intake.</param>
    /// <param name="purpose">Required compare or authoritative purpose for this connector revision.</param>
    /// <param name="ct">Cooperative cancellation for this operation and its delegated I/O.</param>
    /// <returns>A task yielding connector knowledge and checked receipt evidence, including an ephemeral handle when a candidate is returned.</returns>
    private async Task<OcrConnectorResponse> Execute(OcrConnectorRequest request, string clientId, int version, string purpose, CancellationToken ct)
    {
        ct.ThrowIfCancellationRequested();
        if (clientId != "paperless-django-ocr" || request.Version != version || request.Intent?.Context is not { } context ||
            context.Purpose != purpose || request.Operation is not ("dispatch" or "receive" or "confirm"))
            return new("rejected", SafeCode: "CONNECTOR_REQUEST");
        if (request.Intent.Input.ValueKind != JsonValueKind.Object || string.IsNullOrWhiteSpace(request.Intent.Snapshot))
            return new("rejected", SafeCode: "CONNECTOR_REQUEST");
        if ((version == 3) != context.DocumentId.StartsWith("intake:", StringComparison.Ordinal))
            return new("rejected", SafeCode: "CONNECTOR_REQUEST");
        var intentDigest = JsonCanonicalization.Digest(JsonSerializer.Serialize(request.Intent, OcrConnectorJson.Options));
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
            body = new OcrRequestMapper(contracts).Prepare(context, request.Intent.Snapshot,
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
            IReadOnlyList<OcrDelivery> deliveries = remembered is null ? await transport.ReceiveAsync(ct) : [remembered.Delivery];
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
                        validatedGeneral = OcrEventContracts.IsGeneralSchema(outcome.GetProperty("schema_id").GetString());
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

    /// <summary>Requires a matching live client/intent handle and committed receipt assertion before acknowledging its outcome entry.</summary>
    /// <param name="request">Validated request envelope to process.</param>
    /// <param name="client">Authenticated machine-client identity or existing service client.</param>
    /// <param name="ct">Cooperative cancellation for this operation and its delegated I/O.</param>
    /// <param name="intentDigest">Digest binding confirmation to the original Django-owned intent.</param>
    /// <returns>A task yielding connector knowledge and checked receipt evidence, including an ephemeral handle when a candidate is returned.</returns>
    private async Task<OcrConnectorResponse> Confirm(OcrConnectorRequest request, string client, string intentDigest, CancellationToken ct)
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

    /// <summary>Removes expired ephemeral handles; the corresponding broker delivery remains pending.</summary>
    private void Expire()
    {
        foreach (var key in candidates.Where(p => p.Value.Expires <= time.GetUtcNow()).Select(p => p.Key).ToArray())
            candidates.Remove(key);
    }

    /// <summary>Evicts only deferred observations under cache pressure, never a live confirmation candidate.</summary>
    /// <returns>True when capacity exists or a deferred observation can be evicted without dropping a live candidate.</returns>
    private bool MakeRoom()
    {
        if (candidates.Count + deferred.Count < maximumHandles) return true;
        if (deferred.Count == 0) return false;
        deferred.Remove(deferred.Keys.First());
        return true;
    }
}
