using PaperlessAcl.Abstractions;
using PaperlessAcl.Ocr.Models.Contract;
using PaperlessAcl.Ocr.Models.Legacy;

namespace PaperlessAcl.Ocr.Interfaces;

/// <summary>
/// Contract of the ACL adapter for the OCR module.
/// </summary>
public interface IOcrAclAdapter
{
    /// <summary>Processes a legacy-shaped document through the historical ACL contract and returns its adapter result.</summary>
    /// <param name="legacyDoc">Legacy document input projected into the historical v1 contract.</param>
    /// <param name="config">Resolved legacy OCR configuration for historical translation.</param>
    /// <param name="inputContent">Optional original bytes staged through the historical claim check.</param>
    /// <param name="ct">Cooperative cancellation for this operation and its delegated I/O.</param>
    /// <returns>A task yielding historical adapter handling result with legacy-shaped output or failure information.</returns>
    Task<AclResult<LegacyDocumentResult>> ProcessDocumentAsync(
        LegacyConsumableDocument legacyDoc,
        LegacyOcrConfig config,
        Stream? inputContent = null,
        CancellationToken ct = default);

    /// <summary>Maps a historical terminal envelope into a legacy-shaped result without writing canonical document state.</summary>
    /// <param name="completedEvent">Historical v1 completion envelope correlated by job ID.</param>
    /// <param name="documentId">Existing legacy document identity, when available.</param>
    /// <param name="ct">Cooperative cancellation for this operation and its delegated I/O.</param>
    /// <returns>A task yielding historical adapter handling result with legacy-shaped output or failure information.</returns>
    Task<AclResult<LegacyDocumentResult>> HandleOcrCompletedEventAsync(
        EventEnvelope<OcrCompletedPayload> completedEvent,
        int? documentId = null,
        CancellationToken ct = default);
}
