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
    private readonly EventContracts schemas;
    private readonly string engineDigest;
    public string ProfileDigest { get; }
    public string IntakeProfileDigest { get; }
    public string GeneralProfileDigest { get; }
    public string EngineDigest => engineDigest;

    public G5Contracts(string directory, string expectedEngineDigest)
    {
        schemas = new EventContracts(directory);
        schemas.ValidateSchema("urn:sd6:ocr:definitions:v1#/$defs/sha256_digest",
            JsonSerializer.SerializeToElement(expectedEngineDigest));
        engineDigest = expectedEngineDigest;
        ProfileDigest = JsonCanonicalization.Digest(File.ReadAllText(
            Path.Combine(directory, "profiles", "raster-pdf-force-eng.v1.json")));
        IntakeProfileDigest = JsonCanonicalization.Digest(File.ReadAllText(
            Path.Combine(directory, "profiles", "raster-pdf-force-eng-ingest.v1.json")));
        GeneralProfileDigest = JsonCanonicalization.Digest(File.ReadAllText(
            Path.Combine(directory, "profiles", "general-pdf.v1.json")));
    }

    public static bool IsGeneralSnapshot(JsonElement snapshot) => snapshot.ValueKind == JsonValueKind.Object &&
        snapshot.TryGetProperty("profile", out var profile) && profile.ValueKind == JsonValueKind.Object &&
        profile.TryGetProperty("id", out var id) && id.ValueKind == JsonValueKind.String && id.GetString() == GeneralProfileId;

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
        var schema = general ? GeneralSchemaId : intake ? IntakeSchemaId : SchemaId;
        schemas.ValidateSchema(schema + "#/$defs/snapshot", original.RootElement);
        schemas.ValidateSchema(schema + "#/$defs/snapshot", document.RootElement);
        var value = document.RootElement;
        if (value.GetProperty("profile").GetProperty("semantic_digest").GetString() !=
            (general ? GeneralProfileDigest : intake ? IntakeProfileDigest : ProfileDigest))
            throw new ContractException("PROFILE_BINDING");
        if (value.GetProperty("engine_manifest").GetProperty("digest").GetString() != engineDigest)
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
                IntakeSchemaId => IntakeSchemaId, GeneralSchemaId => GeneralSchemaId, _ => SchemaId
            } : SchemaId;
        if (schema == GeneralSchemaId && Encoding.UTF8.GetByteCount(raw) > OcrProtocol.MaximumEventBytes)
            throw new ContractException("EVENT_TOO_LARGE");
        schemas.ValidateSchema(schema, original.RootElement);
        schemas.ValidateSchema(schema, document.RootElement);
        var value = document.RootElement;
        var snapshot = ReadSnapshot(value.GetProperty("snapshot").GetRawText());
        if (value.GetProperty("options_digest").GetString() != snapshot.OptionsDigest)
            throw new ContractException("OPTIONS_BINDING");
        var target = value.GetProperty("target");
        var intake = schema == IntakeSchemaId || schema == GeneralSchemaId && value.GetProperty("operation").GetString() == "ingest";
        if (target.GetProperty("document_version").GetString() !=
            (intake ? "1" : $"row:{target.GetProperty("document_id").GetString()}:index:root") ||
            (schema == GeneralSchemaId && intake != target.GetProperty("document_id").GetString()!.StartsWith("intake:", StringComparison.Ordinal)))
            throw new ContractException("TARGET_BINDING");
        if (value.GetProperty("event_type").GetString() == "DocumentReceived" &&
            value.GetProperty("payload").GetProperty("input").GetProperty("digest").GetString() !=
                value.GetProperty("checksum").GetProperty("digest").GetString())
            throw new ContractException("INPUT_BINDING");
        if (schema == GeneralSchemaId && value.GetProperty("event_type").GetString() == "OcrCompleted" &&
            value.GetProperty("payload").GetProperty("archive").GetProperty("present").GetBoolean() !=
            value.GetProperty("snapshot").GetProperty("required_outputs").GetProperty("archive_intent").GetBoolean())
            throw new ContractException("OUTPUT_INTENT");
        return canonical;
    }

    private static void Pair(JsonElement request, JsonElement outcome)
    {
        if (request.GetProperty("event_type").GetString() != "DocumentReceived" ||
            outcome.GetProperty("event_type").GetString() == "DocumentReceived")
            throw new ContractException("OUTCOME_TYPE");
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
        if (schemaId is not (SchemaId or IntakeSchemaId or GeneralSchemaId)) throw new ContractException("SCHEMA_INVALID");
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
