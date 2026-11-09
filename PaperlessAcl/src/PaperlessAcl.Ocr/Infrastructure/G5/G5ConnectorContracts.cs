using System.Text.Json;
using System.Text.Json.Serialization;
using PaperlessAcl.Ocr.Mapping;

namespace PaperlessAcl.Ocr.Infrastructure.G5;

public sealed record G5Intent(G5RequestContext Context, string Snapshot, JsonElement Input,
    int DeadlineSeconds, DateTimeOffset AdmissionExpiresAt);
public sealed record G5SendReservation(Guid PublisherToken, long Revision, int SendCount, DateTimeOffset LeaseUntil);
public sealed record G5CommittedReceipt(long ReceiptId, string? EventId, string BodyDigest, string Disposition);
public sealed record G5ConnectorRequest(int Version, string Operation, G5Intent Intent,
    G5SendReservation? Reservation = null, string? ConfirmationHandle = null, G5CommittedReceipt? Receipt = null);
public sealed record G5Delivery(string Id, string Body, long DeliveryCount, string? Trust);
public sealed record G5ConnectorResponse(string Status, string? RequestBody = null, string? RequestDigest = null,
    string? Body = null, string? BodyDigest = null, string? EventId = null, string? Stream = null,
    string? Group = null, string? EntryId = null, string? ConfirmationHandle = null,
    string? Disposition = null, string? SafeCode = null);

public static class G5ConnectorJson
{
    public static readonly JsonSerializerOptions Options = new()
    {
        PropertyNamingPolicy = JsonNamingPolicy.SnakeCaseLower,
        UnmappedMemberHandling = JsonUnmappedMemberHandling.Disallow,
        RespectRequiredConstructorParameters = true
    };
}

/// <summary>One authenticated connector operation; transport remains an event boundary.
/// A confirmation is a trusted Django machine assertion after its receipt transaction commits.</summary>
public interface IG5ConnectorTransport
{
    string OutcomeStream { get; }
    string OutcomeGroup { get; }
    Task PublishAsync(string body, DateTimeOffset admissionExpiresAt, CancellationToken ct);
    Task<IReadOnlyList<G5Delivery>> ReceiveAsync(CancellationToken ct);
    string? Verify(G5Delivery delivery);
    Task AcknowledgeAsync(string id, CancellationToken ct);
}

public interface IG5ConnectorArtifacts
{
    Task<byte[]> ReadInputAsync(G5Intent intent, CancellationToken ct);
    Task ValidateOutcomeAsync(G5Intent intent, string outcome, CancellationToken ct);
}
