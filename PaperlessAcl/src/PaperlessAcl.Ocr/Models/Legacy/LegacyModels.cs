namespace PaperlessAcl.Ocr.Models.Legacy;

/// <summary>
/// Document in the legacy Paperless-ngx pipeline (ConsumableDocument).
/// </summary>
public sealed record LegacyConsumableDocument(
    string SourcePath,
    string OriginalFilename,
    string MimeType,
    string Checksum,
    int? DocumentId = null,
    int? RootDocumentId = null,
    int? MailRuleId = null,
    long SizeBytes = 0);

/// <summary>
/// OCR options read from ApplicationConfiguration and Django settings.
/// </summary>
public sealed record LegacyOcrConfig(
    string Language = "eng",
    string Mode = "auto",
    string OutputType = "pdfa",
    bool ProduceArchive = true,
    bool AllowRemoteOcr = false,
    int Dpi = 300,
    string? UserArgs = null);

/// <summary>
/// Result in the shape the legacy model expects for persistence.
/// </summary>
public sealed record LegacyDocumentResult(
    int? DocumentId,
    string ExtractedText,
    string? ArchiveFilename,
    string? ArchiveChecksum,
    int PageCount,
    bool IsSuccess,
    string? ErrorMessage = null,
    string? TaskStatus = "SUCCESS",
    string? ArchiveContentBase64 = null);
