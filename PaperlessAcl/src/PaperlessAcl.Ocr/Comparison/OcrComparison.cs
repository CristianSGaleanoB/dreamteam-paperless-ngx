using OcrEventContracts = PaperlessAcl.Contracts.G5Contracts;
using System.Security.Cryptography;
using System.Text;
using System.Text.Json;
using System.Text.RegularExpressions;
using PaperlessAcl.Contracts;
using PaperlessAcl.Ocr.Infrastructure.Events;
using PaperlessAcl.Ocr.Mapping;

namespace PaperlessAcl.Ocr.Comparison;

/// <summary>Compares a checked synthetic G5 receipt against a bound legacy reference without rewriting either result.</summary>
/// <param name="contracts">Validated event-contract boundary.</param>
/// <param name="artifacts">Artifact adapter used under live request holds.</param>
/// <param name="pdf">Read-only structural/page/text inspector for comparison evidence.</param>
public sealed class OcrComparison(OcrEventContracts contracts, IComparisonArtifacts artifacts, IComparisonPdfInspector pdf)
{
    /// <summary>Validates compare-only receipt/reference binding and classifies text/PDF evidence as exact, semantic, deviation or not_verified.</summary>
    /// <param name="request">Validated request envelope to process.</param>
    /// <param name="ct">Cooperative cancellation for this operation and its delegated I/O.</param>
    /// <returns>A task yielding bound comparison checks and their scoped aggregate classification.</returns>
    public async Task<OcrComparisonReport> CompareAsync(OcrComparisonRequest request, CancellationToken ct = default)
    {
        ct.ThrowIfCancellationRequested();
        if (request.Version != 1 || request.Intent.Context.Purpose != "compare" ||
            request.Receipt.ReceiptId < 1 || request.Receipt.Disposition != "received" ||
            request.Receipt.BodyDigest != Digest(Encoding.UTF8.GetBytes(request.Outcome)))
            throw new ContractException("COMPARISON_RECEIPT");
        var snapshot = contracts.ReadSnapshot(request.Intent.Snapshot);
        using var options = JsonDocument.Parse(snapshot.CanonicalJson);
        if (OcrEventContracts.IsGeneralSnapshot(options.RootElement)) throw new ContractException("COMPARISON_PROFILE");
        if (request.Reference.InputDigest != request.Intent.Input.GetProperty("digest").GetString() ||
            request.Reference.OptionsDigest != snapshot.OptionsDigest ||
            !Regex.IsMatch(request.Reference.EngineManifestDigest, "\\A[0-9a-f]{64}\\z", RegexOptions.CultureInvariant, TimeSpan.FromSeconds(1)))
            throw new ContractException("COMPARISON_REFERENCE_BINDING");
        using var outcome = JsonDocument.Parse(contracts.Read(request.Outcome));
        if (outcome.RootElement.GetProperty("event_id").GetString() != request.Receipt.EventId)
            throw new ContractException("COMPARISON_RECEIPT");
        var checks = new List<OcrComparisonCheck>();
        var referenceDigest = JsonCanonicalization.Digest(JsonSerializer.Serialize(request.Reference, OcrConnectorJson.Options));
        // Builds the comparison classification from checked evidence without granting rollout or application approval.
        OcrComparisonReport Report() => new(1, "g5-normalized-exact/1", request.Intent.Context.RequestId,
            request.Receipt.ReceiptId, request.Receipt.BodyDigest, referenceDigest, contracts.ProfileDigest,
            snapshot.OptionsDigest, options.RootElement.GetProperty("engine_manifest").GetProperty("digest").GetString()!,
            request.Reference.EngineManifestDigest, checks.Any(c => c.Classification == "not_verified") ? "not_verified" :
            checks.Any(c => c.Classification == "deviation") ? "deviation" :
            checks.All(c => c.Classification == "exact") ? "exact" : "semantic", checks);
        try
        {
            var input = await artifacts.ReadAsync(request.Intent, request.Intent.Input, "processing_input", ct);
            contracts.VerifyArtifact(request.Intent.Input, input);
            var body = new OcrRequestMapper(contracts).Prepare(request.Intent.Context, request.Intent.Snapshot,
                request.Intent.Input, input, request.Intent.DeadlineSeconds);
            contracts.ValidateOutcome(body, request.Outcome, request.Intent.Context.AttemptGeneration, request.Reference.InputDigest);
            if (outcome.RootElement.GetProperty("event_type").GetString() != "OcrCompleted")
            {
                checks.Add(new("remote_outcome", "not_verified"));
                return Report();
            }
            var payload = outcome.RootElement.GetProperty("payload");
            // Requires a held artifact of the exact requested role and verifies its descriptor.
            async Task<byte[]> Read(JsonElement descriptor, string role)
            {
                if (descriptor.GetProperty("role").GetString() != role) throw new ContractException("ARTIFACT_ROLE");
                var bytes = await artifacts.ReadAsync(request.Intent, descriptor, role, ct);
                contracts.VerifyArtifact(descriptor, bytes);
                return bytes;
            }
            var textPayload = payload.GetProperty("text");
            var remoteText = textPayload.GetProperty("representation").GetString() == "inline"
                ? Encoding.UTF8.GetBytes(textPayload.GetProperty("value").GetString()!)
                : await Read(textPayload.GetProperty("artifact"), "text");
            var referenceText = await Read(request.Reference.Text, "text");
            checks.Add(new("text", remoteText.AsSpan().SequenceEqual(referenceText) ? "exact" :
                Normalize(Encoding.UTF8.GetString(remoteText)) == Normalize(Encoding.UTF8.GetString(referenceText)) ? "semantic" : "deviation"));
            var remotePdf = await Read(payload.GetProperty("archive").GetProperty("artifact"), "working_archive");
            var referencePdf = await Read(request.Reference.Archive, "working_archive");
            var remoteInfo = await pdf.InspectAsync(remotePdf, ct);
            var referenceInfo = await pdf.InspectAsync(referencePdf, ct);
            checks.Add(new("working_pdf", !remoteInfo.Valid || !referenceInfo.Valid ||
                remoteInfo.Pages != 1 || referenceInfo.Pages != 1 || Normalize(remoteInfo.Text) != Normalize(referenceInfo.Text)
                ? "deviation" : remotePdf.AsSpan().SequenceEqual(referencePdf) ? "exact" : "semantic"));
            return Report();
        }
        catch (ContractException error) when (error.Code.StartsWith("ARTIFACT_", StringComparison.Ordinal) ||
            error.Code is "HOLD_REQUIRED" or "NAMESPACE_CLOSED" or "COMPARISON_TOOL_LIMIT" or "COMPARISON_TOOL_TIMEOUT")
        {
            checks.Add(new(error.Code, "not_verified"));
            return Report();
        }
    }

    /// <summary>Computes the exact-byte receipt/reference digest used for comparison binding.</summary>
    /// <param name="content">Exact content bytes consumed by this operation.</param>
    /// <returns>The lowercase SHA-256 identity of exact supplied bytes.</returns>
    private static string Digest(byte[] content) => Convert.ToHexStringLower(SHA256.HashData(content));

    /// <summary>Comparison metrics only; the pinned G5 whitespace table avoids host-language
    /// Unicode differences. Stored OCR text and reference artifacts are never rewritten.</summary>
    /// <param name="text">Extracted text to normalize.</param>
    /// <returns>Text normalized only by this component's explicit whitespace rules.</returns>
    public static string Normalize(string text)
    {
        const string horizontal = "[\\u0009\\u000B\\u000C\\u001C-\\u0020\\u0085\\u00A0\\u1680\\u2000-\\u200A\\u2028\\u2029\\u202F\\u205F\\u3000]";
        var collapsed = Regex.Replace(text, horizontal + "+", " ", RegexOptions.CultureInvariant, TimeSpan.FromSeconds(1));
        var leading = Regex.Replace(collapsed, "([\\n\\r]+)" + horizontal + "+", "$1", RegexOptions.CultureInvariant, TimeSpan.FromSeconds(1));
        var trailing = Regex.Replace(leading, horizontal + "+$", "", RegexOptions.CultureInvariant, TimeSpan.FromSeconds(1));
        return trailing.Trim(' ', '\r', '\n').Replace('\0', ' ');
    }
}
