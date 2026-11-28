using PaperlessAcl.Ocr.Models.Contract;
using PaperlessAcl.Ocr.Models.Legacy;

namespace PaperlessAcl.Ocr.Mapping;

/// <summary>
/// Pure translation between legacy models and v1 contracts. No network, no clock.
/// </summary>
public static class OcrContractMapper
{
    /// <summary>Historical v1 envelope schema version.</summary>
    public const string SchemaVersion = "1.0";

    /// <summary>Maps retained legacy skip aliases to historical Auto behavior.</summary>
    /// <param name="mode">Unix permissions applied before publishing the private temporary file.</param>
    /// <returns>The historical normalized mode, preserving other supplied values.</returns>
    public static string NormalizeMode(string mode) =>
        mode.ToLowerInvariant() switch
        {
            "skip" => "auto",
            "skip_noarchive" => "auto",
            _ => mode,
        };

    /// <summary>Maps legacy settings into the historical normalized options shape.</summary>
    /// <param name="config">Resolved legacy OCR configuration for historical translation.</param>
    /// <returns>The historical normalized options value.</returns>
    public static OcrOptionsSnapshot ToOptionsSnapshot(LegacyOcrConfig config) =>
        new(
            Language: string.IsNullOrWhiteSpace(config.Language) ? "eng" : config.Language,
            Mode: NormalizeMode(config.Mode),
            OutputType: config.OutputType ?? "pdfa",
            ProduceArchive: config.ProduceArchive,
            RemoteOcr: config.AllowRemoteOcr,
            Dpi: config.Dpi > 0 ? config.Dpi : 300);

    /// <summary>Selects consume or reprocess from the presence of a legacy document ID.</summary>
    /// <param name="document">Legacy document metadata projected into the retained v1 request contract.</param>
    /// <returns>The historical consume/reprocess trigger for this document.</returns>
    public static string ResolveTrigger(LegacyConsumableDocument document) =>
        document.DocumentId.HasValue ? OcrTriggers.Reprocess : OcrTriggers.Consume;

    /// <summary>Builds a historical input object key using the job identity and source basename.</summary>
    /// <param name="jobId">Historical ACL job identity; distinct from active request/generation identity.</param>
    /// <param name="sourcePath">Legacy source path whose basename becomes the historical input key.</param>
    /// <returns>The historical job input prefix plus source basename.</returns>
    public static string BuildInputObjectKey(Guid jobId, string sourcePath) =>
        $"jobs/{jobId}/input/{Path.GetFileName(sourcePath)}";

    /// <summary>Builds the historical request payload without performing transport or file I/O.</summary>
    /// <param name="document">Legacy document metadata projected into the retained v1 request contract.</param>
    /// <param name="config">Resolved legacy OCR configuration for historical translation.</param>
    /// <param name="jobId">Historical ACL job identity; distinct from active request/generation identity.</param>
    /// <param name="deadlineSeconds">Finite execution budget retained with the request.</param>
    /// <returns>The historical v1 request body.</returns>
    public static DocumentReceivedPayload ToDocumentReceived(
        LegacyConsumableDocument document,
        LegacyOcrConfig config,
        Guid jobId,
        int deadlineSeconds) =>
        new(
            Trigger: ResolveTrigger(document),
            ObjectKey: BuildInputObjectKey(jobId, document.SourcePath),
            MimeType: document.MimeType,
            Checksum: document.Checksum,
            SizeBytes: document.SizeBytes,
            Options: ToOptionsSnapshot(config),
            DeadlineSeconds: deadlineSeconds);

    /// <summary>Maps the historical success payload and optional archive bytes into the legacy result shape.</summary>
    /// <param name="payload">Historical completion payload to translate.</param>
    /// <param name="jobId">Historical ACL job identity; distinct from active request/generation identity.</param>
    /// <param name="documentId">Existing legacy document identity, when available.</param>
    /// <param name="archiveContentBase64">Optional historical archive bytes represented for the legacy result.</param>
    /// <returns>The historical legacy-shaped result; no database row is written.</returns>
    public static LegacyDocumentResult ToLegacyResult(
        OcrCompletedPayload payload,
        Guid jobId,
        int? documentId,
        string? archiveContentBase64 = null) =>
        new(
            DocumentId: documentId,
            ExtractedText: payload.ExtractedText ?? string.Empty,
            ArchiveFilename: string.IsNullOrWhiteSpace(payload.ArchiveObjectKey) ? null : $"archive_{jobId}.pdf",
            ArchiveChecksum: payload.ArchiveChecksum,
            PageCount: payload.PageCount,
            IsSuccess: true,
            TaskStatus: "SUCCESS",
            ArchiveContentBase64: archiveContentBase64);
}
