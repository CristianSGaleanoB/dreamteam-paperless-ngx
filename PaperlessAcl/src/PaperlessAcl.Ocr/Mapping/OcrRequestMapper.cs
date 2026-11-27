using OcrEventContracts = PaperlessAcl.Contracts.G5Contracts;
using OcrOptionsSnapshot = PaperlessAcl.Contracts.G5Snapshot;
using System.Text.Json;
using System.Text.Json.Nodes;
using PaperlessAcl.Contracts;

namespace PaperlessAcl.Ocr.Mapping;

/// <summary>Explicit operation identity supplied by the approved adapter/coordination seam.
/// Preparing an event does not authorize dispatch, publication, OCR or canonical application.</summary>
/// <param name="EventId">Stable event identity.</param>
/// <param name="RequestId">Stable integration request identifier.</param>
/// <param name="CorrelationId">Correlation identity propagated across component boundaries.</param>
/// <param name="DocumentId">Legacy document or intake target identity supplied by Django.</param>
/// <param name="AttemptGeneration">Positive attempt generation for this request.</param>
/// <param name="Purpose">Compare or authoritative processing purpose; not canonical application authority.</param>
public sealed record OcrRequestContext(
    string EventId, string RequestId, string CorrelationId, string DocumentId,
    long AttemptGeneration, string Purpose);

/// <summary>Pure C# preparation for versioned G5 profiles. It does not apply
/// legacy defaults, mint identities or access any transport, database or document model.</summary>
/// <param name="contracts">Validated event-contract boundary.</param>
/// <remarks>ResolveSnapshot validates the optional remote_ocr_engine marker against its wrapper and cloud policy, converts language strings to the versioned array shape and binds the known profile/manifest. Prepare propagates Django-supplied event, request, correlation and generation identity into DocumentReceived; it does not mint identities or authorize publication. Shared validators remain byte-pinned and are not modified here.</remarks>
public sealed class OcrRequestMapper(OcrEventContracts contracts)
{
    /// <summary>Resolved Django options wrapper for General PDF processing.</summary>
    public const string GeneralOptionsProtocol = "paperless-ocr-options/1";
    /// <summary>Resolved options wrapper for the retained additive document profile.</summary>
    public const string DocumentOptionsProtocol = "paperless-ocr-options/2";
    /// <summary>Resolved options wrapper for independent multiformat Local processing.</summary>
    public const string MultiformatOptionsProtocol = "paperless-ocr-options/3";
    /// <summary>Resolved options wrapper carrying the explicit Azure execution-policy binding.</summary>
    public const string CloudOptionsProtocol = "paperless-ocr-options/4";

    /// <summary>Recognizes only supported resolved-options wrapper revisions without applying defaults.</summary>
    /// <param name="value">Resolved-options wrapper whose protocol revision is inspected.</param>
    /// <returns>True only for a supported resolved-options wrapper revision.</returns>
    public static bool IsGeneralOptions(JsonElement value) => value.ValueKind == JsonValueKind.Object &&
        value.TryGetProperty("protocol", out var protocol) && protocol.ValueKind == JsonValueKind.String &&
        protocol.GetString() is GeneralOptionsProtocol or DocumentOptionsProtocol or MultiformatOptionsProtocol or CloudOptionsProtocol;

    /// <summary>Translates resolved Django settings into a pinned service snapshot. The caller
    /// owns archive intent; profile and engine identity are supplied by the existing ACL runtime.</summary>
    /// <param name="supplied">Serialized resolved Django options or an already pinned snapshot.</param>
    /// <returns>The historical normalized options value.</returns>
    public OcrOptionsSnapshot ResolveSnapshot(string supplied)
    {
        using var parsed = JsonDocument.Parse(JsonCanonicalization.Canonicalize(supplied));
        if (!IsGeneralOptions(parsed.RootElement)) return contracts.ReadSnapshot(supplied);
        var root = parsed.RootElement;
        var cloud = root.GetProperty("protocol").GetString() == CloudOptionsProtocol;
        var multiformat = cloud || root.GetProperty("protocol").GetString() == MultiformatOptionsProtocol;
        var documentInput = multiformat || root.GetProperty("protocol").GetString() == DocumentOptionsProtocol;
        var hasProvider = root.TryGetProperty("remote_ocr_engine", out var suppliedEngine);
        if (hasProvider && (!multiformat || (cloud
                ? suppliedEngine.ValueKind != JsonValueKind.String || suppliedEngine.GetString() != "azureai"
                : suppliedEngine.ValueKind != JsonValueKind.Null)))
            throw new ContractException("GENERAL_OPTIONS");
        if (root.EnumerateObject().Count() != (cloud ? 5 : multiformat ? 4 : 3) + (hasProvider ? 1 : 0) || !root.TryGetProperty("effective_options", out var rawOptions) ||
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
            if (hasProvider && policy.ProviderId != "azure-document-intelligence")
                throw new ContractException("CLOUD_POLICY_BINDING");
        }
        var snapshot = JsonSerializer.Serialize(new
        {
            digest_algorithm = "sha256-jcs/1",
            profile = new
            {
                id = documentInput ? OcrEventContracts.DocumentProfileId : OcrEventContracts.GeneralProfileId,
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
    /// <param name="context">Django-owned request, event, correlation, generation and target identity.</param>
    /// <param name="resolvedSnapshot">Immutable resolved-options snapshot; defaults must not be recomputed.</param>
    /// <param name="inputArtifact">Validated staged-input descriptor from the request.</param>
    /// <param name="stagedInput">Original staged bytes checked against the held descriptor.</param>
    /// <param name="deadlineSeconds">Finite execution budget retained with the request.</param>
    /// <returns>The canonical DocumentReceived envelope retaining the supplied Django identity and resolved options.</returns>
    public string Prepare(OcrRequestContext context, string resolvedSnapshot,
        JsonElement inputArtifact, ReadOnlySpan<byte> stagedInput, int deadlineSeconds)
    {
        ArgumentNullException.ThrowIfNull(context);
        var snapshot = ResolveSnapshot(resolvedSnapshot);
        using var options = JsonDocument.Parse(snapshot.CanonicalJson);
        var general = OcrEventContracts.IsGeneralSnapshot(options.RootElement);
        var schema = OcrEventContracts.SchemaForSnapshot(options.RootElement);
        contracts.VerifyArtifact(inputArtifact, stagedInput, schema);
        if (general) contracts.ValidateInputContent(inputArtifact, stagedInput, schema);
        var intake = context.DocumentId.StartsWith("intake:", StringComparison.Ordinal);
        var raw = JsonSerializer.Serialize(new
        {
            event_type = "DocumentReceived",
            event_version = OcrEventContracts.EventVersion(schema),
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
