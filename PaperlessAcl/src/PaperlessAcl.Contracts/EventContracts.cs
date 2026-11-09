using System.Security.Cryptography;
using System.Text;
using System.Text.Json;
using System.Text.Json.Nodes;
using System.Text.Json.Serialization;
using System.Text.RegularExpressions;

namespace PaperlessAcl.Contracts;

public static class OcrProtocol
{
    public const string Request = "DocumentReceived";
    public const string Completed = "OcrCompleted";
    public const string Failed = "OcrFailed";
    public const string SyntheticProfile = "transport-synthetic";
    public const string TestPurpose = "transport_test";
    public const int MaximumEventBytes = 65536;
    public static string SchemaId(string type) => type switch
    {
        Request => "urn:sd6:ocr:document-received:v1",
        Completed => "urn:sd6:ocr:ocr-completed:v1",
        Failed => "urn:sd6:ocr:ocr-failed:v1",
        _ => throw new ContractException("EVENT_TYPE")
    };
}

public sealed class ContractException(string code) : Exception(code)
{
    public string Code { get; } = code;
}

public enum OcrOperation { Reprocess }
public enum OcrPurpose { TransportTest, Compare, Authoritative }

public sealed record OcrEvent(
    string EventType, int EventVersion, string SchemaId, string EventId,
    string RequestId, string CorrelationId, string Producer, OcrPurpose Purpose,
    OcrOperation Operation, JsonElement Target, long AttemptGeneration,
    JsonElement Checksum, string OptionsDigest, JsonElement Profile,
    JsonElement Payload,
    [property: JsonIgnore(Condition = JsonIgnoreCondition.WhenWritingNull)]
    string? CausationId = null);

/// <summary>
/// Executes only the reviewed schema keyword subset used by the local catalog.
/// Unsupported keywords fail closed. This is not a general JSON Schema engine.
/// </summary>
public sealed class EventContracts
{
    public static readonly JsonSerializerOptions Json = new()
    {
        PropertyNamingPolicy = JsonNamingPolicy.SnakeCaseLower,
        UnmappedMemberHandling = JsonUnmappedMemberHandling.Disallow,
        RespectRequiredConstructorParameters = true,
        Converters =
        {
            new JsonStringEnumConverter<OcrOperation>(JsonNamingPolicy.SnakeCaseLower, allowIntegerValues: false),
            new JsonStringEnumConverter<OcrPurpose>(JsonNamingPolicy.SnakeCaseLower, allowIntegerValues: false)
        }
    };
    private readonly Dictionary<string, JsonElement> schemas = new(StringComparer.Ordinal);
    private static readonly HashSet<string> Keywords = new(StringComparer.Ordinal)
    {
        "$schema", "$id", "$defs", "$ref", "$comment", "title", "description",
        "type", "properties", "required", "additionalProperties", "const", "enum",
        "pattern", "minLength", "maxLength", "minimum", "maximum", "exclusiveMinimum",
        "oneOf", "items", "minItems", "maxItems"
    };

    public EventContracts(string directory)
    {
        foreach (var path in Directory.EnumerateFiles(directory, "*.schema.json"))
        {
            using var document = JsonDocument.Parse(File.ReadAllText(path));
            var root = document.RootElement.Clone();
            CheckKeywords(root);
            schemas.Add(root.GetProperty("$id").GetString()!, root);
        }
    }

    private static void CheckKeywords(JsonElement schema)
    {
        foreach (var property in schema.EnumerateObject())
        {
            if (!Keywords.Contains(property.Name)) throw new ContractException("SCHEMA_KEYWORD");
            if (property.Name is "properties" or "$defs")
                foreach (var child in property.Value.EnumerateObject()) CheckKeywords(child.Value);
            if (property.Name == "items") CheckKeywords(property.Value);
            if (property.Name == "oneOf")
                foreach (var child in property.Value.EnumerateArray()) CheckKeywords(child);
        }
    }

    public OcrEvent Read(string raw)
    {
        if (Encoding.UTF8.GetByteCount(raw) > OcrProtocol.MaximumEventBytes)
            throw new ContractException("EVENT_TOO_LARGE");
        try
        {
            using var document = JsonDocument.Parse(raw);
            RejectDuplicateKeys(document.RootElement);
            var type = document.RootElement.GetProperty("event_type").GetString()!;
            var id = OcrProtocol.SchemaId(type);
            if (!Validate(schemas[id], document.RootElement, schemas[id]))
                throw new ContractException("SCHEMA_INVALID");
            // JSON Schema integers include 1.0 and 1e0. Normalize validated envelope
            // integers before the strict Int32/Int64 transport DTO deserializer.
            var normalized = JsonNode.Parse(raw)!.AsObject();
            normalized["event_version"] = (int)document.RootElement.GetProperty("event_version").GetDecimal();
            normalized["attempt_generation"] = (long)document.RootElement.GetProperty("attempt_generation").GetDecimal();
            return normalized.Deserialize<OcrEvent>(Json)!;
        }
        catch (Exception ex) when (ex is JsonException or KeyNotFoundException
            or InvalidOperationException or FormatException or OverflowException)
        {
            throw new ContractException("MALFORMED_EVENT");
        }
    }

    private static void RejectDuplicateKeys(JsonElement value)
    {
        if (value.ValueKind == JsonValueKind.Object)
        {
            var names = new HashSet<string>(StringComparer.Ordinal);
            foreach (var property in value.EnumerateObject())
            {
                if (!names.Add(property.Name)) throw new ContractException("DUPLICATE_JSON_KEY");
                RejectDuplicateKeys(property.Value);
            }
        }
        if (value.ValueKind == JsonValueKind.Array)
            foreach (var child in value.EnumerateArray()) RejectDuplicateKeys(child);
    }

    public string Write(OcrEvent value)
    {
        var raw = JsonSerializer.Serialize(value, Json);
        Read(raw);
        return raw;
    }

    // Additive schema-only entry point for versioned contracts. Existing v1 dispatch
    // and its synthetic fingerprint remain unchanged.
    public void ValidateSchema(string schemaId, JsonElement value)
    {
        var reference = JsonSerializer.SerializeToElement(new Dictionary<string, string> { ["$ref"] = schemaId });
        if (!Validate(reference, value, schemas[schemaId.Split('#')[0]]))
            throw new ContractException("SCHEMA_INVALID");
    }

    private static bool Equal(JsonElement a, JsonElement b) =>
        JsonNode.DeepEquals(JsonNode.Parse(a.GetRawText()), JsonNode.Parse(b.GetRawText()));

    private bool Validate(JsonElement schema, JsonElement value, JsonElement root)
    {
        if (schema.TryGetProperty("$ref", out var reference))
        {
            var parts = reference.GetString()!.Split('#', 2);
            var target = parts[0].Length == 0 ? root : schemas[parts[0]];
            var resolved = target;
            if (parts.Length == 2)
                foreach (var segment in parts[1].Split('/').Skip(1))
                    resolved = resolved.GetProperty(segment.Replace("~1", "/").Replace("~0", "~"));
            if (!Validate(resolved, value, target)) return false;
        }
        if (schema.TryGetProperty("oneOf", out var union) &&
            union.EnumerateArray().Count(s => Validate(s, value, root)) != 1) return false;
        if (schema.TryGetProperty("const", out var constant) && !Equal(value, constant)) return false;
        if (schema.TryGetProperty("enum", out var options) &&
            !options.EnumerateArray().Any(v => Equal(value, v))) return false;
        if (schema.TryGetProperty("type", out var type))
        {
            var allowed = type.ValueKind == JsonValueKind.Array
                ? type.EnumerateArray().Select(v => v.GetString()!) : [type.GetString()!];
            if (!allowed.Any(t => IsType(t, value))) return false;
        }
        if (value.ValueKind == JsonValueKind.Object)
        {
            if (schema.TryGetProperty("required", out var required) &&
                required.EnumerateArray().Any(k => !value.TryGetProperty(k.GetString()!, out _))) return false;
            if (schema.TryGetProperty("properties", out var properties))
                foreach (var field in value.EnumerateObject())
                {
                    if (properties.TryGetProperty(field.Name, out var child))
                    { if (!Validate(child, field.Value, root)) return false; }
                    else if (schema.TryGetProperty("additionalProperties", out var extra) &&
                        extra.ValueKind == JsonValueKind.False) return false;
                }
        }
        if (value.ValueKind == JsonValueKind.String)
        {
            var text = value.GetString()!;
            var length = text.EnumerateRunes().Count();
            if (schema.TryGetProperty("minLength", out var min) && length < min.GetInt32()) return false;
            if (schema.TryGetProperty("maxLength", out var max) && length > max.GetInt32()) return false;
            if (schema.TryGetProperty("pattern", out var pattern) &&
                !Regex.IsMatch(text, pattern.GetString()!, RegexOptions.CultureInvariant, TimeSpan.FromMilliseconds(50))) return false;
        }
        if (value.ValueKind == JsonValueKind.Number)
        {
            if (value.TryGetDecimal(out var number) && (number != 0 || value.GetDouble() == 0))
            {
                if (schema.TryGetProperty("minimum", out var min) && number < min.GetDecimal()) return false;
                if (schema.TryGetProperty("maximum", out var max) && number > max.GetDecimal()) return false;
                if (schema.TryGetProperty("exclusiveMinimum", out var exclusive) && number <= exclusive.GetDecimal()) return false;
            }
            else
            {
                // JSON Schema numbers are not restricted to System.Decimal's range.
                var wide = value.GetDouble();
                if (!double.IsFinite(wide)) return false;
                if (schema.TryGetProperty("minimum", out var min) && wide < min.GetDouble()) return false;
                if (schema.TryGetProperty("maximum", out var max) && wide > max.GetDouble()) return false;
                if (schema.TryGetProperty("exclusiveMinimum", out var exclusive) && wide <= exclusive.GetDouble()) return false;
            }
        }
        if (value.ValueKind == JsonValueKind.Array)
        {
            if (schema.TryGetProperty("minItems", out var min) && value.GetArrayLength() < min.GetInt32()) return false;
            if (schema.TryGetProperty("maxItems", out var max) && value.GetArrayLength() > max.GetInt32()) return false;
            if (schema.TryGetProperty("items", out var item) &&
                value.EnumerateArray().Any(v => !Validate(item, v, root))) return false;
        }
        return true;
    }

    private static bool IsType(string type, JsonElement value) => type switch
    {
        "object" => value.ValueKind == JsonValueKind.Object,
        "array" => value.ValueKind == JsonValueKind.Array,
        "string" => value.ValueKind == JsonValueKind.String,
        "null" => value.ValueKind == JsonValueKind.Null,
        "boolean" => value.ValueKind is JsonValueKind.True or JsonValueKind.False,
        "number" => value.ValueKind == JsonValueKind.Number,
        "integer" => IsInteger(value),
        _ => throw new ContractException("SCHEMA_TYPE")
    };

    private static bool IsInteger(JsonElement value)
    {
        if (value.ValueKind != JsonValueKind.Number) return false;
        var parts = value.GetRawText().ToLowerInvariant().Split('e');
        var point = parts[0].IndexOf('.');
        var fractionDigits = point < 0 ? 0 : parts[0].Length - point - 1;
        var digits = parts[0].Replace(".", "").TrimStart('-');
        if (digits.All(digit => digit == '0')) return true;
        var trailingZeros = digits.Length - digits.TrimEnd('0').Length;
        if (parts.Length > 1 && !int.TryParse(parts[1], System.Globalization.NumberStyles.Integer,
            System.Globalization.CultureInfo.InvariantCulture, out _)) return false;
        var exponent = parts.Length == 1 ? 0 : int.Parse(parts[1], System.Globalization.CultureInfo.InvariantCulture);
        return (long)exponent >= (long)fractionDigits - trailingZeros;
    }

    public static string Fingerprint(OcrEvent value) => Digest(JsonSerializer.SerializeToElement(value, Json));
    public static string Digest(JsonElement value)
    {
        using var memory = new MemoryStream();
        using (var writer = new Utf8JsonWriter(memory)) WriteSorted(writer, value);
        return Convert.ToHexStringLower(SHA256.HashData(memory.ToArray()));
    }
    // A deterministic immutable-message fingerprint; NOT general RFC 8785 numeric canonicalization.
    private static void WriteSorted(Utf8JsonWriter writer, JsonElement value)
    {
        if (value.ValueKind == JsonValueKind.Object)
        {
            writer.WriteStartObject();
            foreach (var p in value.EnumerateObject().OrderBy(p => p.Name, StringComparer.Ordinal))
            { writer.WritePropertyName(p.Name); WriteSorted(writer, p.Value); }
            writer.WriteEndObject();
        }
        else if (value.ValueKind == JsonValueKind.Array)
        { writer.WriteStartArray(); foreach (var child in value.EnumerateArray()) WriteSorted(writer, child); writer.WriteEndArray(); }
        else value.WriteTo(writer);
    }

    public static void ValidateBinding(OcrEvent request, OcrEvent outcome)
    {
        if (outcome.EventType == OcrProtocol.Request || outcome.RequestId != request.RequestId ||
            outcome.CausationId != request.EventId || outcome.CorrelationId != request.CorrelationId ||
            outcome.AttemptGeneration != request.AttemptGeneration || outcome.Purpose != request.Purpose ||
            outcome.Operation != request.Operation || outcome.OptionsDigest != request.OptionsDigest ||
            Digest(outcome.Target) != Digest(request.Target) || Digest(outcome.Checksum) != Digest(request.Checksum) ||
            Digest(outcome.Profile) != Digest(request.Profile)) throw new ContractException("RESULT_BINDING");
        if (outcome.EventType == OcrProtocol.Completed)
        {
            if (request.Purpose == OcrPurpose.TransportTest &&
                outcome.Payload.GetProperty("processor_kind").GetString() != "synthetic")
                throw new ContractException("PROCESSOR_KIND");
            if (outcome.Payload.GetProperty("archive").GetProperty("present").GetBoolean() !=
                request.Payload.GetProperty("required_outputs").GetProperty("archive_intent").GetBoolean())
                throw new ContractException("OUTPUT_INTENT");
        }
    }
}

public enum IntegrationBackend { Legacy, TransportTest }

public static class IntegrationPolicy
{
    public static IntegrationBackend Select(string backend = "legacy", bool isolated = false, OcrEvent? request = null) => backend switch
    {
        "legacy" => IntegrationBackend.Legacy,
        "transport-test" when !isolated => throw new ContractException("ISOLATION_REQUIRED"),
        "transport-test" when request is not null && IsSynthetic(request) => IntegrationBackend.TransportTest,
        "transport-test" => IntegrationBackend.Legacy,
        _ => throw new ContractException("UNKNOWN_BACKEND")
    };
    public static bool IsSynthetic(OcrEvent value) => value.EventType == OcrProtocol.Request &&
        value.Purpose == OcrPurpose.TransportTest && value.Operation == OcrOperation.Reprocess &&
        value.Profile.GetProperty("id").GetString() == OcrProtocol.SyntheticProfile &&
        value.Profile.GetProperty("revision").GetDecimal() == 1 &&
        value.Target.GetProperty("document_version").GetString() ==
            $"row:{value.Target.GetProperty("document_id").GetString()}:index:root" &&
        value.Payload.GetProperty("effective_options").GetProperty("mode").GetString() == "force" &&
        value.Payload.GetProperty("effective_options").GetProperty("languages").GetArrayLength() == 1 &&
        value.Payload.GetProperty("effective_options").GetProperty("languages")[0].GetString() == "eng" &&
        value.Payload.GetProperty("effective_options").GetProperty("output_type").GetString() == "pdf" &&
        value.Payload.GetProperty("input").GetProperty("role").GetString() == "processing_input" &&
        value.Payload.GetProperty("input").GetProperty("digest").GetString() ==
            value.Checksum.GetProperty("digest").GetString() &&
        !value.Payload.GetProperty("required_outputs").GetProperty("archive_intent").GetBoolean() &&
        value.OptionsDigest == EventContracts.Digest(JsonSerializer.SerializeToElement(new
        {
            profile = value.Profile,
            effective_options = value.Payload.GetProperty("effective_options"),
            required_outputs = value.Payload.GetProperty("required_outputs")
        }));
}
