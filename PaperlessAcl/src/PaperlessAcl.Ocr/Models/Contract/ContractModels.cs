namespace PaperlessAcl.Ocr.Models.Contract;

/// <summary>
/// Snapshot of normalized options in the DocumentReceived event.
/// </summary>
public sealed record OcrOptionsSnapshot(
    string Language,
    string Mode,
    string OutputType,
    bool ProduceArchive,
    bool RemoteOcr,
    int Dpi);

/// <summary>
/// Payload of ocr.document-received.v1, published by the ACL.
/// </summary>
public sealed record DocumentReceivedPayload(
    string Trigger,
    string ObjectKey,
    string MimeType,
    string Checksum,
    long SizeBytes,
    OcrOptionsSnapshot Options,
    int DeadlineSeconds = 120);

/// <summary>
/// Payload of ocr.completed.v1, published by the OCR microservice.
/// </summary>
public sealed record OcrCompletedPayload(
    string Outcome,
    string? ExtractedText,
    string? ArchiveObjectKey,
    string? ArchiveChecksum,
    int PageCount,
    double ProcessingDurationSeconds,
    string EngineUsed,
    string? FailureReason = null,
    bool Retryable = false);
