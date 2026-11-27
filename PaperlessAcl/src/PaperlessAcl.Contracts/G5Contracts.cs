using System.Security.Cryptography;
using System.Text;
using System.Text.Json;

namespace PaperlessAcl.Contracts;

public sealed record G5Snapshot(string CanonicalJson)
{
    public string OptionsDigest => Convert.ToHexStringLower(SHA256.HashData(Encoding.UTF8.GetBytes(CanonicalJson)));
}

/// <summary>Offline schema/binding checks. No routing, engine, journal or canonical writes.</summary>
public sealed class G5Contracts
{
    public const string SchemaId = "urn:sd6:ocr:g5:v2";
    public const string IntakeSchemaId = "urn:sd6:ocr:g4:v1";
    public const string GeneralSchemaId = "urn:sd6:ocr:g5:v3";
    public const string GeneralProfileId = "general-pdf";
    public const string DocumentSchemaId = "urn:sd6:ocr:g5:v4";
    public const string DocumentProfileId = "general-document";
    public const string MultiformatSchemaId = "urn:sd6:ocr:g5:v5";
    public const string CloudSchemaId = "urn:sd6:ocr:g5:v6";
    private readonly EventContracts schemas;
    private readonly string engineDigest;
    public string ProfileDigest { get; }
    public string IntakeProfileDigest { get; }
    public string GeneralProfileDigest { get; }
    public string DocumentProfileDigest { get; }
    public IReadOnlySet<string> DocumentInputMediaTypes { get; }
    public string MultiformatProfileDigest { get; }
    public IReadOnlySet<string> MultiformatInputMediaTypes { get; }
    public string EngineDigest => engineDigest;
    public string MultiformatEngineDigest { get; }
    public string CloudProfileDigest { get; }
    public IReadOnlySet<string> CloudInputMediaTypes { get; }
    private readonly Dictionary<string, CloudExecutionBinding> cloudPolicies = new(StringComparer.Ordinal);
    private readonly bool localPoliciesEnabled;
    public Func<string, CloudExecutionBinding?>? TrustedCloudPolicy { private get; set; }

    /// <summary>Validates cloud intent without local pins; old local intent remains disabled in this instance.</summary>
    public static G5Contracts ForCloud(string directory, IEnumerable<CloudExecutionBinding> cloudBindings)
    {
        ArgumentNullException.ThrowIfNull(cloudBindings);
        return new(directory, null, null, cloudBindings, false);
    }

    public G5Contracts(string directory, string expectedEngineDigest, string? expectedMultiformatEngineDigest = null)
        : this(directory, expectedEngineDigest, expectedMultiformatEngineDigest, null, true) { }

    public G5Contracts(string directory, string expectedEngineDigest, string? expectedMultiformatEngineDigest,
        IEnumerable<CloudExecutionBinding>? cloudBindings)
        : this(directory, expectedEngineDigest, expectedMultiformatEngineDigest, cloudBindings, true) { }

    private G5Contracts(string directory, string? expectedEngineDigest, string? expectedMultiformatEngineDigest,
        IEnumerable<CloudExecutionBinding>? cloudBindings, bool localPoliciesEnabled)
    {
        this.localPoliciesEnabled = localPoliciesEnabled;
        schemas = new EventContracts(directory);
        if (localPoliciesEnabled) schemas.ValidateSchema("urn:sd6:ocr:definitions:v1#/$defs/sha256_digest",
            JsonSerializer.SerializeToElement(expectedEngineDigest));
        engineDigest = expectedEngineDigest ?? "";
        MultiformatEngineDigest = expectedMultiformatEngineDigest ?? "";
        if (MultiformatEngineDigest.Length > 0) schemas.ValidateSchema("urn:sd6:ocr:definitions:v1#/$defs/sha256_digest",
            JsonSerializer.SerializeToElement(MultiformatEngineDigest));
        ProfileDigest = JsonCanonicalization.Digest(File.ReadAllText(
            Path.Combine(directory, "profiles", "raster-pdf-force-eng.v1.json")));
        IntakeProfileDigest = JsonCanonicalization.Digest(File.ReadAllText(
            Path.Combine(directory, "profiles", "raster-pdf-force-eng-ingest.v1.json")));
        GeneralProfileDigest = JsonCanonicalization.Digest(File.ReadAllText(
            Path.Combine(directory, "profiles", "general-pdf.v1.json")));
        var documentProfilePath = Path.Combine(directory, "profiles", "general-document.v1.json");
        var documentProfile = File.Exists(documentProfilePath) ? File.ReadAllText(documentProfilePath) : null;
        DocumentProfileDigest = documentProfile is null ? "" : JsonCanonicalization.Digest(documentProfile);
        using var parsedProfile = documentProfile is null ? null : JsonDocument.Parse(documentProfile);
        DocumentInputMediaTypes = parsedProfile is null ? new HashSet<string>(StringComparer.Ordinal) :
            parsedProfile.RootElement.GetProperty("input").GetProperty("media_types").EnumerateArray()
                .Select(media => media.GetString()!).ToHashSet(StringComparer.Ordinal);
        var multiformatPath = Path.Combine(directory, "profiles", "general-document.v2.json");
        var multiformat = File.Exists(multiformatPath) ? File.ReadAllText(multiformatPath) : null;
        MultiformatProfileDigest = multiformat is null ? "" : JsonCanonicalization.Digest(multiformat);
        using var parsedMultiformat = multiformat is null ? null : JsonDocument.Parse(multiformat);
        MultiformatInputMediaTypes = parsedMultiformat is null ? new HashSet<string>(StringComparer.Ordinal) :
            parsedMultiformat.RootElement.GetProperty("input").GetProperty("media_types").EnumerateArray()
                .Select(media => media.GetString()!).ToHashSet(StringComparer.Ordinal);
        var cloudPath = Path.Combine(directory, "profiles", "general-document.v3.json");
        var cloud = File.Exists(cloudPath) ? File.ReadAllText(cloudPath) : null;
        CloudProfileDigest = cloud is null ? "" : JsonCanonicalization.Digest(cloud);
        using var parsedCloud = cloud is null ? null : JsonDocument.Parse(cloud);
        CloudInputMediaTypes = parsedCloud is null ? new HashSet<string>(StringComparer.Ordinal) :
            parsedCloud.RootElement.GetProperty("input").GetProperty("media_types").EnumerateArray()
                .Select(media => media.GetString()!).ToHashSet(StringComparer.Ordinal);
        foreach (var binding in cloudBindings ?? [])
        {
            if (binding is null || binding.Policy is null || CloudProfileDigest.Length == 0)
                throw new ContractException("CLOUD_POLICY_REGISTRY");
            schemas.ValidateSchema(CloudSchemaId + "#/$defs/execution_policy", JsonSerializer.SerializeToElement(binding.Policy));
            schemas.ValidateSchema("urn:sd6:ocr:definitions:v1#/$defs/sha256_digest", JsonSerializer.SerializeToElement(binding.EngineManifestDigest));
            if (!cloudPolicies.TryAdd(binding.Policy.ManifestDigest, binding)) throw new ContractException("CLOUD_POLICY_REGISTRY");
        }
        if (!localPoliciesEnabled && cloudPolicies.Count == 0) throw new ContractException("CLOUD_POLICY_REGISTRY");
    }

    public static bool IsGeneralSnapshot(JsonElement snapshot) => snapshot.ValueKind == JsonValueKind.Object &&
        snapshot.TryGetProperty("profile", out var profile) && profile.ValueKind == JsonValueKind.Object &&
        profile.TryGetProperty("id", out var id) && id.ValueKind == JsonValueKind.String && id.GetString() is GeneralProfileId or DocumentProfileId;

    public static bool IsGeneralSchema(string? schemaId) => schemaId is GeneralSchemaId or DocumentSchemaId or MultiformatSchemaId or CloudSchemaId;

    public static string SchemaForSnapshot(JsonElement snapshot)
    {
        if (snapshot.ValueKind != JsonValueKind.Object || !snapshot.TryGetProperty("profile", out var value) ||
            value.ValueKind != JsonValueKind.Object || !value.TryGetProperty("id", out var id) || id.ValueKind != JsonValueKind.String)
            return SchemaId;
        var profile = id.GetString();
        return profile switch
        {
            DocumentProfileId => value.TryGetProperty("revision", out var revision) && revision.TryGetInt32(out var number)
                ? number switch { 2 => MultiformatSchemaId, 3 => CloudSchemaId, _ => DocumentSchemaId } : DocumentSchemaId,
            GeneralProfileId => GeneralSchemaId,
            "raster-pdf-force-eng-ingest" => IntakeSchemaId,
            _ => SchemaId
        };
    }

    public static int EventVersion(string schemaId) => schemaId switch
    {
        CloudSchemaId => 7, MultiformatSchemaId => 6, DocumentSchemaId => 5, GeneralSchemaId => 4, IntakeSchemaId => 3, _ => 2
    };

    public G5Snapshot ReadSnapshot(string raw)
    {
        var canonical = JsonCanonicalization.Canonicalize(raw);
        using var original = JsonDocument.Parse(raw);
        using var document = JsonDocument.Parse(canonical);
        var root = document.RootElement;
        var intake = root.ValueKind == JsonValueKind.Object && root.TryGetProperty("profile", out var profile) &&
            profile.ValueKind == JsonValueKind.Object && profile.TryGetProperty("id", out var id) &&
            id.ValueKind == JsonValueKind.String && id.GetString() == "raster-pdf-force-eng-ingest";
        var general = IsGeneralSnapshot(root);
        var schema = SchemaForSnapshot(root);
        schemas.ValidateSchema(schema + "#/$defs/snapshot", original.RootElement);
        schemas.ValidateSchema(schema + "#/$defs/snapshot", document.RootElement);
        var value = document.RootElement;
        if (schema != CloudSchemaId && !localPoliciesEnabled) throw new ContractException("LOCAL_POLICY_DISABLED");
        if (value.GetProperty("profile").GetProperty("semantic_digest").GetString() !=
            (schema == CloudSchemaId ? CloudProfileDigest : schema == MultiformatSchemaId ? MultiformatProfileDigest : schema == DocumentSchemaId ? DocumentProfileDigest : general ? GeneralProfileDigest : intake ? IntakeProfileDigest : ProfileDigest))
            throw new ContractException("PROFILE_BINDING");
        if (schema == CloudSchemaId)
        {
            if (cloudPolicies.Count == 0 && TrustedCloudPolicy is null) throw new ContractException("CLOUD_POLICY_DISABLED");
            var policy = value.GetProperty("execution_policy").Deserialize<CloudExecutionPolicy>() ?? throw new ContractException("CLOUD_POLICY_BINDING");
            cloudPolicies.TryGetValue(policy.ManifestDigest, out var binding);
            binding ??= TrustedCloudPolicy?.Invoke(policy.ManifestDigest);
            if (binding is null || binding.Policy != policy ||
                binding.EngineManifestDigest != value.GetProperty("engine_manifest").GetProperty("digest").GetString())
                throw new ContractException("CLOUD_POLICY_BINDING");
        }
        else if (value.GetProperty("engine_manifest").GetProperty("digest").GetString() != (schema == MultiformatSchemaId ? MultiformatEngineDigest : engineDigest))
            throw new ContractException("ENGINE_BINDING");
        if (general)
        {
            var languages = value.GetProperty("effective_options").GetProperty("languages").EnumerateArray()
                .Select(language => language.GetString()!).ToArray();
            if (languages.Distinct(StringComparer.Ordinal).Count() != languages.Length || string.Join('+', languages).Length > 128)
                throw new ContractException("LANGUAGE_OPTIONS");
        }
        return new G5Snapshot(canonical);
    }

    public string Read(string raw)
    {
        var canonical = JsonCanonicalization.Canonicalize(raw);
        using var original = JsonDocument.Parse(raw);
        using var document = JsonDocument.Parse(canonical);
        var root = document.RootElement;
        var schema = root.ValueKind == JsonValueKind.Object && root.TryGetProperty("schema_id", out var id) &&
            id.ValueKind == JsonValueKind.String ? id.GetString() switch
            {
                IntakeSchemaId => IntakeSchemaId, GeneralSchemaId => GeneralSchemaId, DocumentSchemaId => DocumentSchemaId, MultiformatSchemaId => MultiformatSchemaId, CloudSchemaId => CloudSchemaId, _ => SchemaId
            } : SchemaId;
        if (IsGeneralSchema(schema) && Encoding.UTF8.GetByteCount(raw) > OcrProtocol.MaximumEventBytes)
            throw new ContractException("EVENT_TOO_LARGE");
        schemas.ValidateSchema(schema, original.RootElement);
        schemas.ValidateSchema(schema, document.RootElement);
        var value = document.RootElement;
        var snapshot = ReadSnapshot(value.GetProperty("snapshot").GetRawText());
        if (value.GetProperty("options_digest").GetString() != snapshot.OptionsDigest)
            throw new ContractException("OPTIONS_BINDING");
        var target = value.GetProperty("target");
        var intake = schema == IntakeSchemaId || IsGeneralSchema(schema) && value.GetProperty("operation").GetString() == "ingest";
        if (target.GetProperty("document_version").GetString() !=
            (intake ? "1" : $"row:{target.GetProperty("document_id").GetString()}:index:root") ||
            (IsGeneralSchema(schema) && intake != target.GetProperty("document_id").GetString()!.StartsWith("intake:", StringComparison.Ordinal)))
            throw new ContractException("TARGET_BINDING");
        if (value.GetProperty("event_type").GetString() == "DocumentReceived" &&
            value.GetProperty("payload").GetProperty("input").GetProperty("digest").GetString() !=
                value.GetProperty("checksum").GetProperty("digest").GetString())
            throw new ContractException("INPUT_BINDING");
        if (IsGeneralSchema(schema) && value.GetProperty("event_type").GetString() == "OcrCompleted" &&
            value.GetProperty("payload").GetProperty("archive").GetProperty("present").GetBoolean() !=
            (schema is MultiformatSchemaId or CloudSchemaId ? DocumentExtraction.RequiresArchive(value.GetProperty("snapshot"),
                DocumentExtraction.Read(value.GetProperty("payload").GetProperty("extraction"),
                    value.GetProperty("payload").GetProperty("archive").GetProperty("present").GetBoolean())) :
                value.GetProperty("snapshot").GetProperty("required_outputs").GetProperty("archive_intent").GetBoolean()))
            throw new ContractException("OUTPUT_INTENT");
        if (schema is DocumentSchemaId or MultiformatSchemaId or CloudSchemaId && value.GetProperty("event_type").GetString() == "DocumentReceived")
            RequireInputMedia(value.GetProperty("payload").GetProperty("input"), schema);
        if (schema is MultiformatSchemaId or CloudSchemaId && value.GetProperty("event_type").GetString() == "DocumentReceived")
        {
            var media = value.GetProperty("payload").GetProperty("input").GetProperty("media_type").GetString()!;
            var policy = value.GetProperty("snapshot").GetProperty("document_options").GetProperty("archive_policy").GetString();
            var textInput = media is "text/plain" or "text/csv" or "application/csv" or "text/markdown";
            var raster = media == "application/pdf" || media.StartsWith("image/", StringComparison.Ordinal);
            var intent = value.GetProperty("snapshot").GetProperty("required_outputs").GetProperty("archive_intent").GetBoolean();
            if (textInput && (policy != "text-only" || intent) || !textInput && !raster && (policy != "required" || !intent) ||
                raster && (policy is not ("auto" or "always" or "never") || intent != (policy != "never")))
                throw new ContractException("EXTRACTION_ARCHIVE_POLICY");
        }
        if (schema is MultiformatSchemaId or CloudSchemaId && value.GetProperty("event_type").GetString() == "OcrCompleted")
        {
            var payload = value.GetProperty("payload");
            var extraction = DocumentExtraction.Read(payload.GetProperty("extraction"), payload.GetProperty("archive").GetProperty("present").GetBoolean());
            if (!(schema == CloudSchemaId ? CloudInputMediaTypes : MultiformatInputMediaTypes).Contains(extraction.SourceMediaType))
                throw new ContractException("EXTRACTION_BINDING");
        }
        return canonical;
    }

    private void RequireInputMedia(JsonElement descriptor, string schemaId)
    {
        if (schemaId is DocumentSchemaId or MultiformatSchemaId or CloudSchemaId &&
            !(schemaId == CloudSchemaId ? CloudInputMediaTypes : schemaId == MultiformatSchemaId ? MultiformatInputMediaTypes : DocumentInputMediaTypes)
                .Contains(descriptor.GetProperty("media_type").GetString()!))
            throw new ContractException("UNSUPPORTED_PROFILE");
    }

    public void ValidateInputContent(JsonElement descriptor, ReadOnlySpan<byte> content, string schemaId)
    {
        RequireInputMedia(descriptor, schemaId);
        if (schemaId is MultiformatSchemaId or CloudSchemaId) MultiformatInputValidation.Validate(descriptor.GetProperty("media_type").GetString()!, content);
        else InputMediaValidation.Validate(descriptor.GetProperty("media_type").GetString()!, content);
    }

    private static void Pair(JsonElement request, JsonElement outcome)
    {
        if (request.GetProperty("event_type").GetString() != "DocumentReceived" ||
            outcome.GetProperty("event_type").GetString() == "DocumentReceived")
            throw new ContractException("OUTCOME_TYPE");
        if (request.GetProperty("schema_id").GetString() is MultiformatSchemaId or CloudSchemaId &&
            outcome.GetProperty("event_type").GetString() == "OcrCompleted" &&
            request.GetProperty("payload").GetProperty("input").GetProperty("media_type").GetString() !=
                outcome.GetProperty("payload").GetProperty("extraction").GetProperty("source_media_type").GetString())
            throw new ContractException("EXTRACTION_BINDING");
        foreach (var name in new[] { "schema_id", "event_version", "request_id", "correlation_id", "purpose", "operation", "target",
            "attempt_generation", "checksum", "snapshot", "options_digest" })
            if (JsonCanonicalization.Canonicalize(request.GetProperty(name).GetRawText()) !=
                JsonCanonicalization.Canonicalize(outcome.GetProperty(name).GetRawText()))
                throw new ContractException("RESULT_BINDING");
        if (outcome.GetProperty("causation_id").GetString() != request.GetProperty("event_id").GetString() ||
            outcome.GetProperty("event_id").GetString() == request.GetProperty("event_id").GetString())
            throw new ContractException("CAUSATION_BINDING");
        if (outcome.GetProperty("event_type").GetString() == "OcrCompleted" &&
            outcome.GetProperty("payload").GetProperty("archive").GetProperty("present").GetBoolean() &&
            outcome.GetProperty("payload").GetProperty("archive").GetProperty("artifact").GetProperty("artifact_id").GetString() ==
                request.GetProperty("payload").GetProperty("input").GetProperty("artifact_id").GetString())
            throw new ContractException("ARTIFACT_REUSE");
    }

    public string ValidateOutcome(string request, string outcome, long currentGeneration,
        string currentInputDigest, string? priorOutcome = null)
    {
        using var requestDoc = JsonDocument.Parse(Read(request));
        var outcomeCanonical = Read(outcome);
        using var outcomeDoc = JsonDocument.Parse(outcomeCanonical);
        var requestValue = requestDoc.RootElement;
        Pair(requestValue, outcomeDoc.RootElement);
        if (currentGeneration != requestValue.GetProperty("attempt_generation").GetInt64())
            throw new ContractException("STALE_GENERATION");
        if (currentInputDigest != requestValue.GetProperty("checksum").GetProperty("digest").GetString())
            throw new ContractException("STALE_INPUT");
        if (priorOutcome is null) return "new";
        var priorCanonical = Read(priorOutcome);
        using var priorDoc = JsonDocument.Parse(priorCanonical);
        Pair(requestValue, priorDoc.RootElement);
        if (outcomeCanonical != priorCanonical) throw new ContractException("CONFLICTING_OUTCOME");
        return "duplicate";
    }

    public void VerifyArtifact(JsonElement artifact, ReadOnlySpan<byte> content) => VerifyArtifact(artifact, content, SchemaId);

    public void VerifyArtifact(JsonElement artifact, ReadOnlySpan<byte> content, string schemaId)
    {
        if (schemaId is not (SchemaId or IntakeSchemaId or GeneralSchemaId or DocumentSchemaId or MultiformatSchemaId or CloudSchemaId)) throw new ContractException("SCHEMA_INVALID");
        var canonical = JsonCanonicalization.Canonicalize(artifact.GetRawText());
        schemas.ValidateSchema(schemaId + "#/$defs/artifact", artifact);
        using var document = JsonDocument.Parse(canonical);
        var value = document.RootElement;
        if (!value.TryGetProperty("role", out var role)) throw new ContractException("ARTIFACT_ROLE");
        var definition = role.GetString() switch
        {
            "processing_input" => "input_artifact", "working_archive" => "archive_artifact",
            "text" => "text_artifact", _ => throw new ContractException("ARTIFACT_ROLE")
        };
        schemas.ValidateSchema(schemaId + "#/$defs/" + definition, artifact);
        if (role.GetString() == "processing_input") RequireInputMedia(artifact, schemaId);
        if (content.Length != value.GetProperty("byte_length").GetInt64() ||
            Convert.ToHexStringLower(SHA256.HashData(content)) != value.GetProperty("digest").GetString())
            throw new ContractException("ARTIFACT_INTEGRITY");
        if (role.GetString() == "text")
        {
            try
            {
                if (new UTF8Encoding(false, true).GetString(content).Contains('\0'))
                    throw new ContractException("TEXT_NUL");
            }
            catch (DecoderFallbackException) { throw new ContractException("TEXT_ENCODING"); }
        }
    }

    /// <summary>Rejects non-PDF and truncated content at admission. Full structural, encryption
    /// and page-budget checks remain in the existing qpdf engine boundary before processing.</summary>
    public static void ValidatePdfInput(ReadOnlySpan<byte> content)
    {
        if (content.Length < 8 || !content.StartsWith("%PDF-"u8) ||
            content[Math.Max(0, content.Length - 1024)..].IndexOf("%%EOF"u8) < 0)
            throw new ContractException("INPUT_CONTENT");
    }
}
