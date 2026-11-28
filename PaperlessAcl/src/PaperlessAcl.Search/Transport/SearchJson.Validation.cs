using System.Globalization;
using System.Numerics;
using System.Text;
using System.Text.Json;
using System.Text.RegularExpressions;

namespace PaperlessAcl.Search.Transport;

internal static partial class SearchJson
{
    private static JsonException Invalid(string field) => new($"Invalid Search contract field: {field}.");

    private static void Object(JsonElement value, params string[] allowed)
    {
        if (value.ValueKind != JsonValueKind.Object) throw Invalid("object");
        var seen = new HashSet<string>(StringComparer.Ordinal);
        foreach (var property in value.EnumerateObject())
            if (!allowed.Contains(property.Name, StringComparer.Ordinal) || !seen.Add(property.Name))
                throw Invalid("unknown or duplicate property");
    }

    private static JsonElement Required(JsonElement value, string name) =>
        value.TryGetProperty(name, out var result) ? result : throw Invalid(name);

    private static IReadOnlyList<T> Array<T>(JsonElement value, string name, Func<JsonElement, T> map)
    {
        var items = Required(value, name);
        if (items.ValueKind != JsonValueKind.Array) throw Invalid(name);
        return System.Array.AsReadOnly(items.EnumerateArray().Select(map).ToArray());
    }

    private static string Text(JsonElement value, int minimum = 0, int maximum = int.MaxValue)
    {
        if (value.ValueKind != JsonValueKind.String) throw Invalid("string");
        string text;
        try { text = value.GetString()!; }
        catch (InvalidOperationException) { throw Invalid("Unicode string"); }
        var length = text.EnumerateRunes().Count();
        if (length < minimum || length > maximum) throw Invalid("string length");
        return text;
    }

    private static string SessionToken(JsonElement value) => Text(value, 1, 32768);

    private static string Token(JsonElement value) => Text(value, 1, 4096);

    private static (bool HasMore, string? NextCursor) Page(JsonElement value)
    {
        var more = Required(value, "hasMore");
        if (more.ValueKind is not (JsonValueKind.True or JsonValueKind.False)) throw Invalid("hasMore");
        var cursor = Required(value, "nextCursor");
        if (more.GetBoolean()) return (true, Token(cursor));
        if (cursor.ValueKind != JsonValueKind.Null) throw Invalid("nextCursor");
        return (false, null);
    }

    // JSON Schema integers include integral decimal/exponent forms. Never use double
    // or decimal rounding to decide whether an ID is integral or within Int64 range.
    private static long Integer(JsonElement value, long minimum)
    {
        if (value.ValueKind != JsonValueKind.Number) throw Invalid("integer");
        var raw = value.GetRawText();
        var parts = raw.Split('e', 'E');
        var mantissa = parts[0];
        var exponent = parts.Length == 1 ? BigInteger.Zero : BigInteger.Parse(parts[1], CultureInfo.InvariantCulture);
        var point = mantissa.IndexOf('.');
        if (point >= 0) exponent -= mantissa.Length - point - 1;
        var digits = mantissa.Replace(".", "").TrimStart('-').TrimStart('0');
        if (digits.Length == 0) return minimum == 0 ? 0 : throw Invalid("positive integer");
        if (raw[0] == '-') throw Invalid("nonnegative integer");
        var trimmed = digits.TrimEnd('0');
        exponent += digits.Length - trimmed.Length;
        if (exponent < 0 || exponent > 19 || trimmed.Length + exponent > 19) throw Invalid("Int64 integer");
        var normalized = trimmed + new string('0', (int)exponent);
        if (!long.TryParse(normalized, NumberStyles.None, CultureInfo.InvariantCulture, out var result) || result < minimum)
            throw Invalid("Int64 integer");
        return result;
    }

    private static DateTimeOffset Timestamp(JsonElement value)
    {
        var text = Text(value);
        if (!Rfc3339().IsMatch(text)) throw Invalid("expiresAt date-time");
        // DateTimeOffset has 100ns precision. Reject excess precision rather than truncate.
        var fraction = Regex.Match(text, @"\.(\d+)", RegexOptions.CultureInvariant);
        if (fraction.Success && fraction.Groups[1].Length > 7) throw Invalid("expiresAt precision");
        if (!DateTimeOffset.TryParse(text.ToUpperInvariant(), CultureInfo.InvariantCulture,
                DateTimeStyles.None, out var timestamp)) throw Invalid("expiresAt date-time");
        return timestamp;
    }

    [GeneratedRegex(@"\A[0-9]{4}-[0-9]{2}-[0-9]{2}[Tt][0-9]{2}:[0-9]{2}:[0-9]{2}(?:\.[0-9]+)?(?:[Zz]|[+-][0-9]{2}:[0-9]{2})\z", RegexOptions.CultureInvariant)]
    private static partial Regex Rfc3339();
}
