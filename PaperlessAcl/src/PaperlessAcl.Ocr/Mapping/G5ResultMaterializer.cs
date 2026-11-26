using System.Security.Cryptography;
using System.Text;
using System.Text.Json;
using System.Text.Json.Serialization;
using PaperlessAcl.Contracts;
using PaperlessAcl.Ocr.Infrastructure.G5;

namespace PaperlessAcl.Ocr.Mapping;

public interface IG5MaterializationArtifacts
{
    Task<byte[]> ReadAsync(G5Intent intent, JsonElement descriptor, string role, CancellationToken ct);
}

public sealed record G5MaterializedResult(string RequestId, long Generation, long ReceiptId,
    string ReceiptDigest, string InputDigest, string OptionsDigest, string Text, byte[]? WorkingArchive,
    [property: JsonIgnore(Condition = JsonIgnoreCondition.WhenWritingNull)] DocumentExtraction? Extraction = null);

/// <summary>Checks a Django-committed authoritative receipt and its held artifacts.
/// The returned bytes grant no application authority; Django must still claim the
/// current target and own the complete original continuation.</summary>
public sealed class G5ResultMaterializer(G5Contracts contracts, IG5MaterializationArtifacts artifacts)
{
    public async Task<G5MaterializedResult> MaterializeAsync(G5Intent intent, G5CommittedReceipt receipt,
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
        var request = new G5RequestPreparation(contracts).Prepare(intent.Context, intent.Snapshot,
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
            completed.GetProperty("schema_id").GetString() is G5Contracts.MultiformatSchemaId or G5Contracts.CloudSchemaId
                ? DocumentExtraction.Read(payload.GetProperty("extraction"), archive is not null) : null);

        async Task<byte[]> Read(JsonElement descriptor, string role)
        {
            if (descriptor.GetProperty("role").GetString() != role) throw new ContractException("ARTIFACT_ROLE");
            var bytes = await artifacts.ReadAsync(intent, descriptor, role, ct);
            contracts.VerifyArtifact(descriptor, bytes, completed.GetProperty("schema_id").GetString()!);
            return bytes;
        }
    }
}
