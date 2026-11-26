using System.Text.Json;
using System.Text.Json.Nodes;
using PaperlessAcl.Contracts;

namespace PaperlessAcl.Ocr.Mapping;

/// <summary>Explicit operation identity supplied by the approved adapter/coordination seam.
/// Preparing an event does not authorize dispatch, publication, OCR or canonical application.</summary>
public sealed record G5RequestContext(
    string EventId, string RequestId, string CorrelationId, string DocumentId,
    long AttemptGeneration, string Purpose);

/// <summary>Pure C# preparation for versioned G5 profiles. It does not apply
/// legacy defaults, mint identities or access any transport, database or document model.</summary>
public sealed class G5RequestPreparation(G5Contracts contracts)
{
    public const string GeneralOptionsProtocol = "paperless-ocr-options/1";
    public const string DocumentOptionsProtocol = "paperless-ocr-options/2";
    public const string MultiformatOptionsProtocol = "paperless-ocr-options/3";
    public const string CloudOptionsProtocol = "paperless-ocr-options/4";

    public static bool IsGeneralOptions(JsonElement value) => value.ValueKind == JsonValueKind.Object &&
        value.TryGetProperty("protocol", out var protocol) && protocol.ValueKind == JsonValueKind.String &&
        protocol.GetString() is GeneralOptionsProtocol or DocumentOptionsProtocol or MultiformatOptionsProtocol or CloudOptionsProtocol;

    /// <summary>Translates resolved Django settings into a pinned service snapshot. The caller
    /// owns archive intent; profile and engine identity are supplied by the existing ACL runtime.</summary>
    public G5Snapshot ResolveSnapshot(string supplied)
    {
        using var parsed = JsonDocument.Parse(JsonCanonicalization.Canonicalize(supplied));
        if (!IsGeneralOptions(parsed.RootElement)) return contracts.ReadSnapshot(supplied);
        var root = parsed.RootElement;
        var cloud = root.GetProperty("protocol").GetString() == CloudOptionsProtocol;
        var multiformat = cloud || root.GetProperty("protocol").GetString() == MultiformatOptionsProtocol;
        var documentInput = multiformat || root.GetProperty("protocol").GetString() == DocumentOptionsProtocol;
        if (root.EnumerateObject().Count() != (cloud ? 5 : multiformat ? 4 : 3) || !root.TryGetProperty("effective_options", out var rawOptions) ||
            rawOptions.ValueKind != JsonValueKind.Object ||
            !root.TryGetProperty("archive_intent", out var archive) || archive.ValueKind is not (JsonValueKind.True or JsonValueKind.False))
            throw new ContractException("GENERAL_OPTIONS");
        var options = JsonNode.Parse(rawOptions.GetRawText())!.AsObject();
        if (options["languages"] is not JsonValue language || !language.TryGetValue<string>(out var languages) || languages is null)
            throw new ContractException("GENERAL_OPTIONS");
        options["languages"] = JsonSerializer.SerializeToNode(languages.Split('+', StringSplitOptions.None));
        CloudExecutionPolicy? policy = null;
        if (cloud)
        {
            if (!root.TryGetProperty("execution_policy", out var suppliedPolicy)) throw new ContractException("GENERAL_OPTIONS");
            policy = suppliedPolicy.Deserialize<CloudExecutionPolicy>() ?? throw new ContractException("GENERAL_OPTIONS");
        }
        var snapshot = JsonSerializer.Serialize(new
        {
            digest_algorithm = "sha256-jcs/1",
            profile = new
            {
                id = documentInput ? G5Contracts.DocumentProfileId : G5Contracts.GeneralProfileId,
                revision = cloud ? 3 : multiformat ? 2 : 1,
                semantic_digest = cloud ? contracts.CloudProfileDigest : multiformat ? contracts.MultiformatProfileDigest : documentInput ? contracts.DocumentProfileDigest : contracts.GeneralProfileDigest
            },
            engine_manifest = new { algorithm = "sha256", digest = cloud ? policy!.ManifestDigest : multiformat ? contracts.MultiformatEngineDigest : contracts.EngineDigest },
            effective_options = options,
            required_outputs = new { text = true, archive_intent = archive.GetBoolean() }
        });
        if (multiformat)
        {
            if (!root.TryGetProperty("document_options", out var documentOptions)) throw new ContractException("GENERAL_OPTIONS");
            var value = JsonNode.Parse(snapshot)!.AsObject();
            value["document_options"] = JsonNode.Parse(documentOptions.GetRawText());
            if (cloud) value["execution_policy"] = root.GetProperty("execution_policy").Deserialize<JsonNode>();
            snapshot = value.ToJsonString();
        }
        return contracts.ReadSnapshot(snapshot);
    }

    /// <summary>Validates the supplied bytes against their reference and preserves the
    /// resolved snapshot. PDF/profile eligibility, synthetic provenance and dispatch
    /// authorization still require their separate admission checks.</summary>
    public string Prepare(G5RequestContext context, string resolvedSnapshot,
        JsonElement inputArtifact, ReadOnlySpan<byte> stagedInput, int deadlineSeconds)
    {
        ArgumentNullException.ThrowIfNull(context);
        var snapshot = ResolveSnapshot(resolvedSnapshot);
        using var options = JsonDocument.Parse(snapshot.CanonicalJson);
        var general = G5Contracts.IsGeneralSnapshot(options.RootElement);
        var schema = G5Contracts.SchemaForSnapshot(options.RootElement);
        contracts.VerifyArtifact(inputArtifact, stagedInput, schema);
        if (general) contracts.ValidateInputContent(inputArtifact, stagedInput, schema);
        var intake = context.DocumentId.StartsWith("intake:", StringComparison.Ordinal);
        var raw = JsonSerializer.Serialize(new
        {
            event_type = "DocumentReceived",
            event_version = G5Contracts.EventVersion(schema),
            schema_id = schema,
            event_id = context.EventId,
            request_id = context.RequestId,
            correlation_id = context.CorrelationId,
            producer = "paperless-acl",
            purpose = context.Purpose,
            operation = intake ? "ingest" : "reprocess",
            target = new
            {
                document_id = context.DocumentId,
                document_version = intake ? "1" : $"row:{context.DocumentId}:index:root"
            },
            attempt_generation = context.AttemptGeneration,
            checksum = new
            {
                algorithm = "sha256",
                role = "processing_input",
                digest = inputArtifact.GetProperty("digest").GetString()
            },
            snapshot = options.RootElement,
            options_digest = snapshot.OptionsDigest,
            payload = new { input = inputArtifact, deadline_seconds = deadlineSeconds }
        });
        return contracts.Read(raw);
    }
}
