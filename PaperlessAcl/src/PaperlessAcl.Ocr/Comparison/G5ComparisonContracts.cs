using System.Text.Json;
using PaperlessAcl.Ocr.Infrastructure.G5;

namespace PaperlessAcl.Ocr.Comparison;

public sealed record G5LegacyReference(string InputDigest, string OptionsDigest, string EngineManifestDigest,
    JsonElement Text, JsonElement Archive);
public sealed record G5ComparisonRequest(int Version, G5Intent Intent, G5CommittedReceipt Receipt,
    string Outcome, G5LegacyReference Reference);
public sealed record G5ComparisonCheck(string Name, string Classification);
public sealed record G5ComparisonReport(int Version, string RuleId, string RequestId, long ReceiptId,
    string ReceiptDigest, string ReferenceDigest, string ProfileDigest, string OptionsDigest,
    string ServiceEngineDigest, string ReferenceEngineDigest, string Classification,
    IReadOnlyList<G5ComparisonCheck> Checks);
public sealed record ComparisonPdf(bool Valid, int Pages, string Text);

public interface IComparisonArtifacts
{
    Task<byte[]> ReadAsync(G5Intent intent, JsonElement descriptor, string role, CancellationToken ct);
}

public interface IComparisonPdfInspector
{
    Task<ComparisonPdf> InspectAsync(byte[] pdf, CancellationToken ct);
}
