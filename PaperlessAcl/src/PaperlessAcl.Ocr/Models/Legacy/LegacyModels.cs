namespace PaperlessAcl.Ocr.Models.Legacy;

/// <summary>
/// Document in the legacy Paperless-ngx pipeline (ConsumableDocument).
/// </summary>
/// <param name="SourcePath">Legacy source path used only by historical mapping.</param>
/// <param name="OriginalFilename">Original logical filename.</param>
/// <param name="MimeType">Original declared media identity.</param>
/// <param name="Checksum">Legacy checksum identity carried into historical translation.</param>
/// <param name="DocumentId">Legacy document or intake target identity supplied by Django.</param>
/// <param name="RootDocumentId">Optional canonical root identity for a legacy version.</param>
/// <param name="MailRuleId">Optional legacy mail-rule identity.</param>
/// <param name="SizeBytes">Original source byte length.</param>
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
/// <param name="Language">Recognition language identifiers.</param>
/// <param name="Mode">Requested recognition mode.</param>
/// <param name="OutputType">Requested PDF or PDF/A output type.</param>
/// <param name="ProduceArchive">Whether an archive is requested before document-specific archive policy is evaluated.</param>
/// <param name="AllowRemoteOcr">Historical v1 remote-recognition allowance.</param>
/// <param name="Dpi">Historical source DPI option.</param>
/// <param name="UserArgs">Historical user argument representation; active contracts separately constrain supported options.</param>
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
/// <param name="DocumentId">Legacy document or intake target identity supplied by Django.</param>
/// <param name="ExtractedText">Historical synthetic or legacy-shaped extracted content.</param>
/// <param name="ArchiveFilename">Optional legacy-shaped produced archive filename.</param>
/// <param name="ArchiveChecksum">Historical archive checksum supplied by the completion.</param>
/// <param name="PageCount">Historical legacy page-count projection.</param>
/// <param name="IsSuccess">Whether historical processing succeeded.</param>
/// <param name="ErrorMessage">Historical failure diagnostic text.</param>
/// <param name="TaskStatus">Legacy-shaped task status marker.</param>
/// <param name="ArchiveContentBase64">Optional historical archive bytes encoded for the legacy result.</param>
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
