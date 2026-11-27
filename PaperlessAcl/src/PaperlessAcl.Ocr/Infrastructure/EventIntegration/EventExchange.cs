using System.Security.Cryptography;
using System.Text;
using System.Text.Json;
using PaperlessAcl.Contracts;

namespace PaperlessAcl.Ocr.Infrastructure.EventIntegration;

/// <summary>Disposition of the isolated historical file-journal exchange.</summary>
public enum ReceiptDisposition {
    /// <summary>A new matching journal receipt or processing record was saved.</summary>
    Recorded,
    /// <summary>The same journaled identity was reused.</summary>
    Duplicate,
    /// <summary>Safe conflicting/malformed-delivery evidence was saved before acknowledgement.</summary>
    Quarantined }

/// <summary>Asynchronous transport-only coordinator in the existing ACL project.
/// It has no document model, canonical writer, callback or HTTP endpoint.</summary>
/// <param name="contracts">Validated event-contract boundary.</param>
/// <param name="streams">Streams transport used for append and acknowledgement.</param>
/// <param name="journal">Private isolated synthetic integration journal; not canonical document storage.</param>
/// <param name="isolated">Whether the caller explicitly declares isolated transport-test execution.</param>
public sealed class EventExchange(
    EventContracts contracts, IEventStreams streams, FileEventJournal journal, bool isolated)
{
    /// <summary>Bounded synthetic envelope publisher; it does not publish active G5 processing outcomes.</summary>
    private readonly EventPublisher publisher = new(streams, contracts);
    /// <summary>Rejects use outside the explicitly isolated transport-test scope.</summary>
    private void RequireIsolation()
    {
        if (!isolated) throw new ContractException("ISOLATION_REQUIRED");
    }
    /// <summary>Persists a synthetic request intent before attempting transport publication.</summary>
    /// <param name="request">Validated request envelope to process.</param>
    /// <param name="ct">Cooperative cancellation for this operation and its delegated I/O.</param>
    /// <returns>A task yielding confirmed, rejected or uncertain synthetic publication knowledge.</returns>
    public async Task<Publication> SubmitAsync(OcrEvent request, CancellationToken ct = default)
    {
        RequireIsolation();
        var raw = contracts.Write(request);
        if (IntegrationPolicy.Select("transport-test", true, request) != IntegrationBackend.TransportTest)
            return new(PublicationStatus.Rejected, SafeCode: "UNSUPPORTED_PROFILE");
        using var owner = journal.Acquire("submit:" + request.RequestId);
        var key = "request:" + request.RequestId;
        var existing = journal.Read(key);
        var fingerprint = EventContracts.Fingerprint(request);
        if (existing is not null && existing.Value.GetProperty("Fingerprint").GetString() != fingerprint)
            return new(PublicationStatus.Rejected, SafeCode: "REQUEST_CONFLICT");
        // Persist intent before touching transport. Replay uses the original immutable event.
        journal.Save(key, new { Kind = "request", Fingerprint = fingerprint, Body = raw });
        return await publisher.PublishAsync(IntegrationStreams.Requests, raw, ct);
    }

    /// <summary>Re-publishes exact retained synthetic request bytes from the file journal.</summary>
    /// <param name="ct">Cooperative cancellation for this operation and its delegated I/O.</param>
    public async Task ReplayRequestsAsync(CancellationToken ct = default)
    {
        RequireIsolation();
        foreach (var record in journal.Records().ToArray())
            if (record.GetProperty("Kind").GetString() == "request")
                await publisher.PublishAsync(IntegrationStreams.Requests, record.GetProperty("Body").GetString()!, ct);
    }

    /// <summary>Validates isolated synthetic input, journals a bound result before ACK and reuses it on duplicates.</summary>
    /// <param name="delivery">Observed stream delivery to consume or quarantine.</param>
    /// <param name="group">Consumer group owning the entry.</param>
    /// <param name="processor">Isolated synthetic request processor whose validated result is journaled before acknowledgement.</param>
    /// <param name="ct">Cooperative cancellation for this operation and its delegated I/O.</param>
    /// <returns>A task yielding the isolated journal exchange receipt, duplicate or quarantine disposition.</returns>
    public async Task<ReceiptDisposition> ReceiveRequestAsync(StreamDelivery delivery,
        string group, Func<OcrEvent, CancellationToken, Task<OcrEvent>> processor, CancellationToken ct = default)
    {
        RequireIsolation();
        OcrEvent request;
        try
        {
            request = contracts.Read(delivery.Body);
            if (request.EventType != OcrProtocol.Request || !IntegrationPolicy.IsSynthetic(request))
                throw new ContractException("UNSUPPORTED_PROFILE");
        }
        catch (ContractException ex) { return await Quarantine(delivery, IntegrationStreams.Requests, group, ex.Code, ct); }
        using var owner = journal.Acquire("process:" + request.RequestId);
        var key = "processed:" + request.RequestId;
        var record = journal.Read(key);
        var fingerprint = EventContracts.Fingerprint(request);
        if (!RecordEventIdentity(request, fingerprint))
            return await Quarantine(delivery, IntegrationStreams.Requests, group, "EVENT_CONFLICT", ct);
        var duplicate = record is not null;
        if (duplicate && record!.Value.GetProperty("Fingerprint").GetString() != fingerprint)
            return await Quarantine(delivery, IntegrationStreams.Requests, group, "REQUEST_CONFLICT", ct);
        string outcomeRaw;
        if (record is null)
        {
            // Only side-effect-free synthetic processing is admitted. General engine crash
            // recovery requires a separately approved execution claim/state machine.
            using var deadline = CancellationTokenSource.CreateLinkedTokenSource(ct);
            deadline.CancelAfter(TimeSpan.FromSeconds(request.Payload.GetProperty("deadline_seconds").GetInt32()));
            OcrEvent outcome;
            try { outcome = await processor(request, deadline.Token).WaitAsync(deadline.Token); }
            catch (OperationCanceledException) when (!ct.IsCancellationRequested)
            {
                // Only the isolated side-effect-free synthetic processor is admitted here.
                // General OCR deadlines/unknown execution need the production recovery protocol.
                outcome = request with
                {
                    EventType = OcrProtocol.Failed, SchemaId = OcrProtocol.SchemaId(OcrProtocol.Failed),
                    EventId = Guid.NewGuid().ToString(), CausationId = request.EventId, Producer = "ocr-service",
                    Payload = JsonSerializer.SerializeToElement(new
                    {
                        disposition = "processing_failed", category = "deadline_exceeded",
                        safe_code = "SYNTHETIC_DEADLINE", retryable = false
                    })
                };
            }
            EventContracts.ValidateBinding(request, outcome);
            outcomeRaw = contracts.Write(outcome);
            journal.Save(key, new { Kind = "processed", Fingerprint = fingerprint, Body = outcomeRaw });
        }
        else outcomeRaw = record.Value.GetProperty("Body").GetString()!;
        await streams.AckAsync(IntegrationStreams.Requests, group, delivery.Id, ct);
        await publisher.PublishAsync(IntegrationStreams.Outcomes, outcomeRaw, ct);
        return duplicate ? ReceiptDisposition.Duplicate : ReceiptDisposition.Recorded;
    }

    /// <summary>Re-publishes exact processed synthetic outcomes retained by the journal.</summary>
    /// <param name="ct">Cooperative cancellation for this operation and its delegated I/O.</param>
    public async Task ReplayOutcomesAsync(CancellationToken ct = default)
    {
        RequireIsolation();
        foreach (var record in journal.Records().ToArray())
            if (record.GetProperty("Kind").GetString() == "processed")
                await publisher.PublishAsync(IntegrationStreams.Outcomes, record.GetProperty("Body").GetString()!, ct);
    }

    /// <summary>Validates the synthetic outcome against journaled intent and saves a receipt before ACK.</summary>
    /// <param name="delivery">Observed stream delivery to consume or quarantine.</param>
    /// <param name="group">Consumer group owning the entry.</param>
    /// <param name="ct">Cooperative cancellation for this operation and its delegated I/O.</param>
    /// <returns>A task yielding the isolated journal exchange receipt, duplicate or quarantine disposition.</returns>
    public async Task<ReceiptDisposition> ReceiveOutcomeAsync(StreamDelivery delivery, string group, CancellationToken ct = default)
    {
        RequireIsolation();
        try
        {
            var outcome = contracts.Read(delivery.Body);
            var intent = journal.Read("request:" + outcome.RequestId);
            if (intent is null) throw new ContractException("UNKNOWN_REQUEST");
            var request = contracts.Read(intent.Value.GetProperty("Body").GetString()!);
            EventContracts.ValidateBinding(request, outcome);
            using var owner = journal.Acquire("receipt:" + outcome.RequestId);
            var key = "terminal:" + outcome.RequestId;
            var existing = journal.Read(key);
            var fingerprint = EventContracts.Fingerprint(outcome);
            if (!RecordEventIdentity(outcome, fingerprint)) throw new ContractException("EVENT_CONFLICT");
            if (existing is not null && existing.Value.GetProperty("Fingerprint").GetString() != fingerprint)
                throw new ContractException("TERMINAL_CONFLICT");
            journal.Save(key, new { Kind = "receipt", Fingerprint = fingerprint, Body = contracts.Write(outcome) });
            await streams.AckAsync(IntegrationStreams.Outcomes, group, delivery.Id, ct);
            return existing is null ? ReceiptDisposition.Recorded : ReceiptDisposition.Duplicate;
        }
        catch (ContractException ex) { return await Quarantine(delivery, IntegrationStreams.Outcomes, group, ex.Code, ct); }
    }

    /// <summary>Locks and journals an immutable event fingerprint, rejecting conflicting ID reuse.</summary>
    /// <param name="value">Validated synthetic event bound to its canonical fingerprint.</param>
    /// <param name="fingerprint">Canonical envelope digest used to detect identity reuse.</param>
    /// <returns>True when the isolated event ID has the same retained fingerprint.</returns>
    private bool RecordEventIdentity(OcrEvent value, string fingerprint)
    {
        using var owner = journal.Acquire("event-owner:" + value.EventId);
        var key = "event:" + value.EventId;
        var previous = journal.Read(key);
        if (previous is not null && previous.Value.GetProperty("Fingerprint").GetString() != fingerprint)
            return false;
        journal.Save(key, new { Kind = "event", Fingerprint = fingerprint });
        return true;
    }

    /// <summary>Journals only digest and safe reason before acknowledging a rejected synthetic delivery.</summary>
    /// <param name="delivery">Observed stream delivery to consume or quarantine.</param>
    /// <param name="stream">Exact isolated integration stream identity.</param>
    /// <param name="group">Consumer group owning the entry.</param>
    /// <param name="reason">Safe rejection code without event content.</param>
    /// <param name="ct">Cooperative cancellation for this operation and its delegated I/O.</param>
    /// <returns>A task yielding the isolated journal exchange receipt, duplicate or quarantine disposition.</returns>
    private async Task<ReceiptDisposition> Quarantine(StreamDelivery delivery, string stream,
        string group, string reason, CancellationToken ct)
    {
        var digest = Convert.ToHexStringLower(SHA256.HashData(Encoding.UTF8.GetBytes(delivery.Body)));
        // No raw document text, payload, credential or provider exception in diagnostics.
        journal.Save("quarantine:" + stream + ":" + digest, new { Kind = "quarantine", Digest = digest, Reason = reason });
        await streams.AckAsync(stream, group, delivery.Id, ct);
        return ReceiptDisposition.Quarantined;
    }
}
