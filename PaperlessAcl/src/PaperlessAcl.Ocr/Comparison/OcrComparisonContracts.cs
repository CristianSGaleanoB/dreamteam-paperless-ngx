using System.Text.Json;
using PaperlessAcl.Ocr.Infrastructure.Events;

namespace PaperlessAcl.Ocr.Comparison;

/// <summary>Held legacy text/archive descriptors bound to original input, options and measured engine identity.</summary>
/// <param name="InputDigest">Digest of the original held processing input.</param>
/// <param name="OptionsDigest">Digest of the immutable effective options snapshot.</param>
/// <param name="EngineManifestDigest">Measured legacy engine identity accompanying comparison evidence.</param>
/// <param name="Text">Held legacy reference text descriptor used for receipt-bound comparison.</param>
/// <param name="Archive">Optional produced PDF bytes; null denotes no archive.</param>
public sealed record OcrLegacyReference(string InputDigest, string OptionsDigest, string EngineManifestDigest,
    JsonElement Text, JsonElement Archive);
/// <summary>Compare-only receipt, remote outcome and legacy reference evidence.</summary>
/// <param name="Version">Connector or comparison protocol revision.</param>
/// <param name="Intent">Django-owned stable intent carried unchanged across calls.</param>
/// <param name="Receipt">Already committed Django receipt assertion.</param>
/// <param name="Outcome">Retained terminal envelope or configured historical mock outcome.</param>
/// <param name="Reference">Held legacy comparison reference bound to the same input/options.</param>
public sealed record OcrComparisonRequest(int Version, OcrIntent Intent, OcrCommittedReceipt Receipt,
    string Outcome, OcrLegacyReference Reference);
/// <summary>One named evidence check and its scoped comparison classification.</summary>
/// <param name="Name">Named comparison evidence check.</param>
/// <param name="Classification">Scoped exact, semantic, deviation or not_verified classification.</param>
public sealed record OcrComparisonCheck(string Name, string Classification);
/// <summary>Bound comparison evidence and aggregate classification; not architectural or cutover approval.</summary>
/// <param name="Version">Connector or comparison protocol revision.</param>
/// <param name="RuleId">Versioned comparison rule identity.</param>
/// <param name="RequestId">Stable integration request identifier.</param>
/// <param name="ReceiptId">Committed Django receipt row identity.</param>
/// <param name="ReceiptDigest">Digest of the committed terminal receipt bytes.</param>
/// <param name="ReferenceDigest">Digest of the supplied legacy reference record.</param>
/// <param name="ProfileDigest">Accepted synthetic processing-profile identity.</param>
/// <param name="OptionsDigest">Digest of the immutable effective options snapshot.</param>
/// <param name="ServiceEngineDigest">Measured service implementation identity.</param>
/// <param name="ReferenceEngineDigest">Measured legacy reference implementation identity.</param>
/// <param name="Classification">Scoped exact, semantic, deviation or not_verified classification.</param>
/// <param name="Checks">Individual checked evidence classifications.</param>
public sealed record OcrComparisonReport(int Version, string RuleId, string RequestId, long ReceiptId,
    string ReceiptDigest, string ReferenceDigest, string ProfileDigest, string OptionsDigest,
    string ServiceEngineDigest, string ReferenceEngineDigest, string Classification,
    IReadOnlyList<OcrComparisonCheck> Checks);
/// <summary>Read-only PDF structural validity, page count and extracted diagnostic text.</summary>
/// <param name="Valid">Whether PDF diagnostic validation succeeded.</param>
/// <param name="Pages">Structurally inspected PDF page count.</param>
/// <param name="Text">Recognized or extracted text.</param>
public sealed record ComparisonPdf(bool Valid, int Pages, string Text);

/// <summary>Read-only held-artifact boundary for comparison evidence.</summary>
public interface IComparisonArtifacts
{
    /// <summary>Returns held artifact bytes for the exact intent, descriptor and role.</summary>
    /// <param name="intent">Django-owned stable context, options and held input reference.</param>
    /// <param name="descriptor">Digest-bound artifact descriptor to validate against stored bytes.</param>
    /// <param name="role">Artifact role allowed by this boundary.</param>
    /// <param name="ct">Cooperative cancellation for this operation and its delegated I/O.</param>
    /// <returns>A task yielding the exact bounded artifact, rendition or checkpoint bytes produced or verified by this boundary.</returns>
    Task<byte[]> ReadAsync(OcrIntent intent, JsonElement descriptor, string role, CancellationToken ct);
}

/// <summary>Bounded read-only PDF inspection used only for synthetic comparison.</summary>
public interface IComparisonPdfInspector
{
    /// <summary>Inspects supplied PDF bytes under finite diagnostic limits without performing OCR.</summary>
    /// <param name="pdf">Held candidate or reference PDF bytes for read-only structural/text inspection.</param>
    /// <param name="ct">Cooperative cancellation for this operation and its delegated I/O.</param>
    /// <returns>A task yielding read-only structural validity, page count and diagnostic text.</returns>
    Task<ComparisonPdf> InspectAsync(byte[] pdf, CancellationToken ct);
}
