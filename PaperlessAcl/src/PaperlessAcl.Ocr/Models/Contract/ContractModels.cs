namespace PaperlessAcl.Ocr.Models.Contract;

/// <summary>
/// Snapshot of normalized options in the DocumentReceived event.
/// </summary>
/// <param name="Language">Recognition language identifiers.</param>
/// <param name="Mode">Requested recognition mode.</param>
/// <param name="OutputType">Requested PDF or PDF/A output type.</param>
/// <param name="ProduceArchive">Whether an archive is requested before document-specific archive policy is evaluated.</param>
/// <param name="RemoteOcr">Historical v1 remote-recognition option marker.</param>
/// <param name="Dpi">Historical source DPI option.</param>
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
/// <param name="Trigger">Historical consume or reprocess trigger.</param>
/// <param name="ObjectKey">Historical claim-check reference to original input.</param>
/// <param name="MimeType">Original declared media identity.</param>
/// <param name="Checksum">Legacy checksum identity carried into historical translation.</param>
/// <param name="SizeBytes">Original source byte length.</param>
/// <param name="Options">Historical normalized OCR option snapshot.</param>
/// <param name="DeadlineSeconds">Retained finite execution budget, in seconds.</param>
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
/// <param name="Outcome">Historical v1 completion outcome marker.</param>
/// <param name="ExtractedText">Historical synthetic or legacy-shaped extracted content.</param>
/// <param name="ArchiveObjectKey">Optional historical claim-check reference to a produced archive.</param>
/// <param name="ArchiveChecksum">Historical archive checksum supplied by the completion.</param>
/// <param name="PageCount">Historical legacy page-count projection.</param>
/// <param name="ProcessingDurationSeconds">Historical reported processing interval, in seconds.</param>
/// <param name="EngineUsed">Historical reporting identity of the processing engine.</param>
/// <param name="FailureReason">Historical failure diagnostic detail.</param>
/// <param name="Retryable">Terminal retry recommendation; not authority to replay locally.</param>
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
