using PaperlessAcl.Ocr.Models.Contract;
using PaperlessAcl.Ocr.Models.Legacy;

namespace PaperlessAcl.Ocr.Mapping;

/// <summary>
/// Pure translation between legacy models and v1 contracts. No network, no clock.
/// </summary>
public static class OcrContractMapper
{
    public const string SchemaVersion = "1.0";

    public static string NormalizeMode(string mode) =>
        mode.ToLowerInvariant() switch
        {
            "skip" => "auto",
            "skip_noarchive" => "auto",
            _ => mode,
        };

    public static OcrOptionsSnapshot ToOptionsSnapshot(LegacyOcrConfig config) =>
        new(
            Language: string.IsNullOrWhiteSpace(config.Language) ? "eng" : config.Language,
            Mode: NormalizeMode(config.Mode),
            OutputType: config.OutputType ?? "pdfa",
            ProduceArchive: config.ProduceArchive,
            RemoteOcr: config.AllowRemoteOcr,
            Dpi: config.Dpi > 0 ? config.Dpi : 300);

    public static string ResolveTrigger(LegacyConsumableDocument document) =>
        document.DocumentId.HasValue ? OcrTriggers.Reprocess : OcrTriggers.Consume;

    public static string BuildInputObjectKey(Guid jobId, string sourcePath) =>
        $"jobs/{jobId}/input/{Path.GetFileName(sourcePath)}";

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
