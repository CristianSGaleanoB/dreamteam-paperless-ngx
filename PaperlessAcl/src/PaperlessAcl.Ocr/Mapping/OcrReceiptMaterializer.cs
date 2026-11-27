using OcrEventContracts = PaperlessAcl.Contracts.G5Contracts;
using System.Security.Cryptography;
using System.Text;
using System.Text.Json;
using System.Text.Json.Serialization;
using PaperlessAcl.Contracts;
using PaperlessAcl.Ocr.Infrastructure.Events;

namespace PaperlessAcl.Ocr.Mapping;

/// <summary>Read-only access to held artifacts needed to materialize a committed Django receipt.</summary>
public interface IOcrMaterializationArtifacts
{
    /// <summary>Reads the exact role-bound descriptor under the intent's durable artifact obligation.</summary>
    /// <param name="intent">Django-owned stable context, options and held input reference.</param>
    /// <param name="descriptor">Digest-bound artifact descriptor to validate against stored bytes.</param>
    /// <param name="role">Artifact role allowed by this boundary.</param>
    /// <param name="ct">Cooperative cancellation for this operation and its delegated I/O.</param>
    /// <returns>A task yielding the exact bounded artifact, rendition or checkpoint bytes produced or verified by this boundary.</returns>
    Task<byte[]> ReadAsync(OcrIntent intent, JsonElement descriptor, string role, CancellationToken ct);
}

/// <summary>Receipt-bound extracted text, optional working archive and extraction evidence returned for Django continuation.</summary>
/// <param name="RequestId">Stable integration request identifier.</param>
/// <param name="Generation">Positive attempt generation distinguishing reprocessing work.</param>
/// <param name="ReceiptId">Committed Django receipt row identity.</param>
/// <param name="ReceiptDigest">Digest of the committed terminal receipt bytes.</param>
/// <param name="InputDigest">Digest of the original held processing input.</param>
/// <param name="OptionsDigest">Digest of the immutable effective options snapshot.</param>
/// <param name="Text">Recognized or extracted text.</param>
/// <param name="WorkingArchive">Optional verified working archive bytes.</param>
/// <param name="Extraction">Document extraction and metadata evidence when available.</param>
public sealed record OcrMaterializedResult(string RequestId, long Generation, long ReceiptId,
    string ReceiptDigest, string InputDigest, string OptionsDigest, string Text, byte[]? WorkingArchive,
    [property: JsonIgnore(Condition = JsonIgnoreCondition.WhenWritingNull)] DocumentExtraction? Extraction = null);

/// <summary>Checks a Django-committed authoritative receipt and its held artifacts.
/// The returned bytes grant no application authority; Django must still claim the
/// current target and own the complete original continuation.</summary>
/// <param name="contracts">Validated event-contract boundary.</param>
/// <param name="artifacts">Artifact adapter used under live request holds.</param>
public sealed class OcrReceiptMaterializer(OcrEventContracts contracts, IOcrMaterializationArtifacts artifacts)
{
    /// <summary>Validates the committed receipt assertion, original request/outcome binding and held artifacts before returning legacy-consumable bytes.</summary>
    /// <param name="intent">Django-owned stable context, options and held input reference.</param>
    /// <param name="receipt">Assertion of an already committed Django receipt.</param>
    /// <param name="outcome">Retained terminal envelope asserted by the committed receipt.</param>
    /// <param name="ct">Cooperative cancellation for this operation and its delegated I/O.</param>
    /// <returns>A task yielding checked receipt/input/options identity, text, optional working archive and extraction evidence.</returns>
    public async Task<OcrMaterializedResult> MaterializeAsync(OcrIntent intent, OcrCommittedReceipt receipt,
        string outcome, CancellationToken ct = default)
    {
        ct.ThrowIfCancellationRequested();
        ArgumentNullException.ThrowIfNull(intent);
        ArgumentNullException.ThrowIfNull(receipt);
        if (intent.Context.Purpose != "authoritative" || receipt.ReceiptId < 1 ||
            receipt.Disposition != "received" || receipt.BodyDigest !=
            Convert.ToHexStringLower(SHA256.HashData(Encoding.UTF8.GetBytes(outcome))))
            throw new ContractException("APPLICATION_RECEIPT");
        using var parsed = JsonDocument.Parse(contracts.Read(outcome));
        var completed = parsed.RootElement;
        if (completed.GetProperty("event_id").GetString() != receipt.EventId)
            throw new ContractException("APPLICATION_RECEIPT");
        var input = await Read(intent.Input, "processing_input");
        var request = new OcrRequestMapper(contracts).Prepare(intent.Context, intent.Snapshot,
            intent.Input, input, intent.DeadlineSeconds);
        var inputDigest = intent.Input.GetProperty("digest").GetString()!;
        contracts.ValidateOutcome(request, outcome, intent.Context.AttemptGeneration, inputDigest);
        if (completed.GetProperty("event_type").GetString() != "OcrCompleted")
            throw new ContractException("APPLICATION_OUTCOME_FAILED");
        var payload = completed.GetProperty("payload");
        var textPayload = payload.GetProperty("text");
        var text = textPayload.GetProperty("representation").GetString() == "inline"
            ? textPayload.GetProperty("value").GetString()!
            : new UTF8Encoding(false, true).GetString(await Read(textPayload.GetProperty("artifact"), "text"));
        var archive = payload.GetProperty("archive").GetProperty("present").GetBoolean()
            ? await Read(payload.GetProperty("archive").GetProperty("artifact"), "working_archive") : null;
        ct.ThrowIfCancellationRequested();
        return new(intent.Context.RequestId, intent.Context.AttemptGeneration, receipt.ReceiptId,
            receipt.BodyDigest, inputDigest, completed.GetProperty("options_digest").GetString()!, text, archive,
            completed.GetProperty("schema_id").GetString() is OcrEventContracts.MultiformatSchemaId or OcrEventContracts.CloudSchemaId
                ? DocumentExtraction.Read(payload.GetProperty("extraction"), archive is not null) : null);

        // Requires the exact artifact role and verifies returned bytes against the outcome's versioned descriptor.
        async Task<byte[]> Read(JsonElement descriptor, string role)
        {
            if (descriptor.GetProperty("role").GetString() != role) throw new ContractException("ARTIFACT_ROLE");
            var bytes = await artifacts.ReadAsync(intent, descriptor, role, ct);
            contracts.VerifyArtifact(descriptor, bytes, completed.GetProperty("schema_id").GetString()!);
            return bytes;
        }
    }
}
