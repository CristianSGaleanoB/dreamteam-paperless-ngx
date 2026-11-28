using System.Text.Json;
using System.Text.Json.Serialization;
using PaperlessAcl.Ocr.Mapping;

namespace PaperlessAcl.Ocr.Infrastructure.Events;

/// <summary>Django-owned stable request context, resolved options and held input reference crossing the connector boundary.</summary>
/// <param name="Context">Django-owned stable request and target identity.</param>
/// <param name="Snapshot">Saved resolved options or immutable canonical snapshot.</param>
/// <param name="Input">Held original processing-input descriptor.</param>
/// <param name="DeadlineSeconds">Retained finite execution budget, in seconds.</param>
/// <param name="AdmissionExpiresAt">Signed deadline for first service admission.</param>
public sealed record OcrIntent(OcrRequestContext Context, string Snapshot, JsonElement Input,
    int DeadlineSeconds, DateTimeOffset AdmissionExpiresAt);
/// <summary>Django-committed publisher lease and send counter permitting one bounded dispatch.</summary>
/// <param name="PublisherToken">Django-owned fenced publisher token.</param>
/// <param name="Revision">Durable state or evidence revision.</param>
/// <param name="SendCount">Durably reserved one-based send count.</param>
/// <param name="LeaseUntil">Absolute publisher lease expiry.</param>
public sealed record OcrSendReservation(Guid PublisherToken, long Revision, int SendCount, DateTimeOffset LeaseUntil);
/// <summary>Assertion identifying an already committed Django receipt before broker acknowledgement.</summary>
/// <param name="ReceiptId">Committed Django receipt row identity.</param>
/// <param name="EventId">Stable event identity.</param>
/// <param name="BodyDigest">Digest of exact retained outcome bytes.</param>
/// <param name="Disposition">Classification of this bounded operation.</param>
public sealed record OcrCommittedReceipt(long ReceiptId, string? EventId, string BodyDigest, string Disposition);
/// <summary>One dispatch, receive or confirm operation over an unchanged Django-owned intent.</summary>
/// <param name="Version">Connector or comparison protocol revision.</param>
/// <param name="Operation">Dispatch, receive, confirm or materialize operation.</param>
/// <param name="Intent">Django-owned stable intent carried unchanged across calls.</param>
/// <param name="Reservation">Committed send reservation required only for dispatch.</param>
/// <param name="ConfirmationHandle">Ephemeral ACL handle required only for receipt confirmation.</param>
/// <param name="Receipt">Already committed Django receipt assertion.</param>
public sealed record OcrConnectorRequest(int Version, string Operation, OcrIntent Intent,
    OcrSendReservation? Reservation = null, string? ConfirmationHandle = null, OcrCommittedReceipt? Receipt = null);
/// <summary>Broker entry and detached signature delivered to the active ACL connector.</summary>
/// <param name="Id">Broker delivery identity used for acknowledgement.</param>
/// <param name="Body">Immutable retained request or event body.</param>
/// <param name="DeliveryCount">Observed consumer-group delivery count.</param>
/// <param name="Trust">Optional detached signature beside the canonical envelope.</param>
public sealed record OcrDelivery(string Id, string Body, long DeliveryCount, string? Trust);
/// <summary>Bounded connector disposition with request/receipt evidence and optional ephemeral confirmation handle.</summary>
/// <param name="Status">Active connector disposition returned to the Django coordinator.</param>
/// <param name="RequestBody">Canonical retained request envelope.</param>
/// <param name="RequestDigest">Canonical digest of the prepared request.</param>
/// <param name="Body">Immutable retained request or event body.</param>
/// <param name="BodyDigest">Digest of exact retained outcome bytes.</param>
/// <param name="EventId">Stable event identity.</param>
/// <param name="Stream">Outcome stream containing the received entry.</param>
/// <param name="Group">Consumer group owning the pending entry.</param>
/// <param name="EntryId">Exact received stream entry identity.</param>
/// <param name="ConfirmationHandle">Ephemeral ACL handle required only for receipt confirmation.</param>
/// <param name="Disposition">Classification of this bounded operation.</param>
/// <param name="SafeCode">Bounded non-sensitive rejection/failure code.</param>
public sealed record OcrConnectorResponse(string Status, string? RequestBody = null, string? RequestDigest = null,
    string? Body = null, string? BodyDigest = null, string? EventId = null, string? Stream = null,
    string? Group = null, string? EntryId = null, string? ConfirmationHandle = null,
    string? Disposition = null, string? SafeCode = null);

/// <summary>Strict snake-case connector serialization with unknown fields rejected.</summary>
public static class OcrConnectorJson
{
    /// <summary>Strict connector JSON settings shared by requests, responses and receipt binding.</summary>
    public static readonly JsonSerializerOptions Options = new()
    {
        PropertyNamingPolicy = JsonNamingPolicy.SnakeCaseLower,
        UnmappedMemberHandling = JsonUnmappedMemberHandling.Disallow,
        RespectRequiredConstructorParameters = true
    };
}

/// <summary>One authenticated connector operation; transport remains an event boundary.
/// A confirmation is a trusted Django machine assertion after its receipt transaction commits.</summary>
public interface IOcrEventTransport
{
    /// <summary>Exact configured terminal-outcome stream.</summary>
    string OutcomeStream { get; }
    /// <summary>Consumer group owning pending outcome deliveries.</summary>
    string OutcomeGroup { get; }
    /// <summary>Publishes a signed DocumentReceived using the supplied first-admission expiry.</summary>
    /// <param name="body">Serialized event envelope to validate or retain.</param>
    /// <param name="admissionExpiresAt">Required first-admission expiry for requests; absent for terminal outcomes.</param>
    /// <param name="ct">Cooperative cancellation for this operation and its delegated I/O.</param>
    Task PublishAsync(string body, DateTimeOffset admissionExpiresAt, CancellationToken ct);
    /// <summary>Returns new or reclaimable outcome entries without acknowledging them.</summary>
    /// <param name="ct">Cooperative cancellation for this operation and its delegated I/O.</param>
    /// <returns>A task yielding pending or new broker outcomes that remain unacknowledged.</returns>
    Task<IReadOnlyList<OcrDelivery>> ReceiveAsync(CancellationToken ct);
    /// <summary>Returns a safe detached-origin rejection code, or null when the expected service origin verifies.</summary>
    /// <param name="delivery">Observed stream delivery to consume or quarantine.</param>
    /// <returns>Null for a verified service origin; otherwise a bounded safe trust rejection code.</returns>
    string? Verify(OcrDelivery delivery);
    /// <summary>Acknowledges the exact outcome entry after Django confirms its durable receipt.</summary>
    /// <param name="id">Exact broker entry identity.</param>
    /// <param name="ct">Cooperative cancellation for this operation and its delegated I/O.</param>
    Task AcknowledgeAsync(string id, CancellationToken ct);
}

/// <summary>Read-only staged-input and outcome validation under the legacy artifact obligation.</summary>
public interface IOcrConnectorArtifacts
{
    /// <summary>Reads and validates the original held processing input for the intent.</summary>
    /// <param name="intent">Django-owned stable context, options and held input reference.</param>
    /// <param name="ct">Cooperative cancellation for this operation and its delegated I/O.</param>
    /// <returns>A task yielding the exact bounded artifact, rendition or checkpoint bytes produced or verified by this boundary.</returns>
    Task<byte[]> ReadInputAsync(OcrIntent intent, CancellationToken ct);
    /// <summary>Checks all artifact-backed successful outputs without applying or deleting them.</summary>
    /// <param name="intent">Django-owned stable context, options and held input reference.</param>
    /// <param name="outcome">Retained terminal envelope asserted by the committed receipt.</param>
    /// <param name="ct">Cooperative cancellation for this operation and its delegated I/O.</param>
    Task ValidateOutcomeAsync(OcrIntent intent, string outcome, CancellationToken ct);
}
