using PaperlessAcl.Abstractions;
using PaperlessAcl.Ocr.Models.Contract;
using PaperlessAcl.Ocr.Models.Legacy;

namespace PaperlessAcl.Ocr.Interfaces;

/// <summary>
/// Contract of the ACL adapter for the OCR module.
/// </summary>
public interface IOcrAclAdapter
{
    Task<AclResult<LegacyDocumentResult>> ProcessDocumentAsync(
        LegacyConsumableDocument legacyDoc,
        LegacyOcrConfig config,
        Stream? inputContent = null,
        CancellationToken ct = default);

    Task<AclResult<LegacyDocumentResult>> HandleOcrCompletedEventAsync(
        EventEnvelope<OcrCompletedPayload> completedEvent,
        int? documentId = null,
        CancellationToken ct = default);
}
