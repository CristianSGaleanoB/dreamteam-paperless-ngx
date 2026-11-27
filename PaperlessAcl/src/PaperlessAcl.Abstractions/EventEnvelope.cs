namespace PaperlessAcl.Abstractions;

/// <summary>
/// Common envelope for v1 events between the ACL and the OCR microservice.
/// </summary>
/// <param name="EventId">Stable event identity.</param>
/// <param name="EventType">Versioned event type identifying the historical envelope operation.</param>
/// <param name="SchemaVersion">Historical envelope schema version.</param>
/// <param name="JobId">Historical ACL job identity.</param>
/// <param name="CorrelationId">Correlation identity propagated across component boundaries.</param>
/// <param name="Traceparent">Historical distributed trace context.</param>
/// <param name="OccurredAt">Historical event creation timestamp.</param>
/// <param name="Payload">Historical typed event body.</param>
/// <typeparam name="T">Type of the historical event payload.</typeparam>
public sealed record EventEnvelope<T>(
    Guid EventId,
    string EventType,
    string SchemaVersion,
    Guid JobId,
    Guid CorrelationId,
    string Traceparent,
    DateTimeOffset OccurredAt,
    T Payload);
