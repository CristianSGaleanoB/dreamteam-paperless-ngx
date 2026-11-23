using System.Globalization;
using System.Security.Cryptography;
using System.Text;
using System.Text.Json;

namespace PaperlessAcl.Contracts;

/// <summary>RFC 8785 serializer; independent of the historical synthetic fingerprint.</summary>
public static class JsonCanonicalization
{
    public static string Canonicalize(string raw)
    {
        try
        {
            if (new UTF8Encoding(false, true).GetByteCount(raw) > OcrProtocol.MaximumEventBytes)
                throw new ContractException("EVENT_TOO_LARGE");
            using var document = JsonDocument.Parse(raw);
            return Render(document.RootElement);
        }
        catch (Exception error) when (error is JsonException or InvalidOperationException
            or EncoderFallbackException or OverflowException or FormatException)
        { throw new ContractException("JCS_VALUE"); }
    }

    public static string Digest(string raw) => Convert.ToHexStringLower(
        SHA256.HashData(Encoding.UTF8.GetBytes(Canonicalize(raw))));

    public static string Number(double value)
    {
        if (!double.IsFinite(value)) throw new ContractException("JCS_NUMBER");
        if (value == 0) return "0";
        var sign = value < 0 ? "-" : "";
        value = Math.Abs(value);
        // .NET shortest-roundtrip conversion and ECMAScript presentation rules.
        var parts = value.ToString("R", CultureInfo.InvariantCulture).Split('E');
        var point = parts[0].IndexOf('.');
        if (point < 0) point = parts[0].Length;
        var digits = parts[0].Replace(".", "");
        var leading = digits.Length - digits.TrimStart('0').Length;
        point += (parts.Length == 1 ? 0 : int.Parse(parts[1], CultureInfo.InvariantCulture)) - leading;
        digits = digits.TrimStart('0').TrimEnd('0');
        string rendered;
        if (value >= 1e-6 && value < 1e21)
        {
            rendered = point <= 0 ? "0." + new string('0', -point) + digits
                : point >= digits.Length ? digits + new string('0', point - digits.Length)
                : digits[..point] + "." + digits[point..];
        }
        else
        {
            var power = point - 1;
            rendered = digits[..1] + (digits.Length == 1 ? "" : "." + digits[1..])
                + "e" + (power >= 0 ? "+" : "") + power.ToString(CultureInfo.InvariantCulture);
        }
        return sign + rendered;
    }

    private static string String(string value)
    {
        var output = new StringBuilder("\"");
        for (var i = 0; i < value.Length; i++)
        {
            var character = value[i];
            switch (character)
            {
                case '"': output.Append("\\\""); break;
                case '\\': output.Append("\\\\"); break;
                case '\b': output.Append("\\b"); break;
                case '\t': output.Append("\\t"); break;
                case '\n': output.Append("\\n"); break;
                case '\f': output.Append("\\f"); break;
                case '\r': output.Append("\\r"); break;
                default:
                    if (character < 32)
                        output.Append("\\u").Append(((int)character).ToString("x4", CultureInfo.InvariantCulture));
                    else if (char.IsHighSurrogate(character))
                    {
                        if (i + 1 >= value.Length || !char.IsLowSurrogate(value[i + 1]))
                            throw new ContractException("JCS_UNICODE");
                        output.Append(character).Append(value[++i]);
                    }
                    else if (char.IsLowSurrogate(character)) throw new ContractException("JCS_UNICODE");
                    else output.Append(character);
                    break;
            }
        }
        return output.Append('"').ToString();
    }

    private static string Render(JsonElement value)
    {
        switch (value.ValueKind)
        {
            case JsonValueKind.Object:
                var names = new HashSet<string>(StringComparer.Ordinal);
                var fields = value.EnumerateObject().ToArray();
                foreach (var field in fields)
                    if (!names.Add(field.Name)) throw new ContractException("DUPLICATE_JSON_KEY");
                return "{" + string.Join(",", fields.OrderBy(field => field.Name, StringComparer.Ordinal)
                    .Select(field => String(field.Name) + ":" + Render(field.Value))) + "}";
            case JsonValueKind.Array:
                return "[" + string.Join(",", value.EnumerateArray().Select(Render)) + "]";
            case JsonValueKind.String: return String(value.GetString()!);
            case JsonValueKind.Number: return Number(value.GetDouble());
            case JsonValueKind.True: return "true";
            case JsonValueKind.False: return "false";
            case JsonValueKind.Null: return "null";
            default: throw new ContractException("JCS_TYPE");
        }
    }
}
