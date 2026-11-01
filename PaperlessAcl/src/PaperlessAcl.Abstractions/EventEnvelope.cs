namespace PaperlessAcl.Abstractions;

/// <summary>
/// Common envelope for v1 events between the ACL and the OCR microservice.
/// </summary>
public sealed record EventEnvelope<T>(
    Guid EventId,
    string EventType,
    string SchemaVersion,
    Guid JobId,
    Guid CorrelationId,
    string Traceparent,
    DateTimeOffset OccurredAt,
    T Payload);
