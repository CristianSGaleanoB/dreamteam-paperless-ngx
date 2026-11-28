using System.Text;

namespace PaperlessAcl.Search;

internal static class SearchRequestValidation
{
    internal static void Limit(int limit)
    {
        if (limit is < 1 or > 1000) throw new ArgumentOutOfRangeException(nameof(limit));
    }

    internal static void Text(string? value, string name)
    {
        ArgumentNullException.ThrowIfNull(value, name);
        // OpenAPI lengths count Unicode code points, not UTF-16 code units.
        if (value.EnumerateRunes().Count() > 4096)
            throw new ArgumentException("Maximum length is 4096 Unicode code points.", name);
    }

    internal static void Token(string? value, string name)
    {
        Text(value, name);
        if (value!.Length == 0) throw new ArgumentException("Token cannot be empty.", name);
    }

    internal static void SessionToken(string? value, string name)
    {
        ArgumentNullException.ThrowIfNull(value, name);
        if (value.Length == 0 || value.EnumerateRunes().Count() > 32768)
            throw new ArgumentException("Session token length must be between 1 and 32768 Unicode code points.", name);
    }

    internal static void OptionalToken(string? value, string name)
    {
        if (value is not null) Token(value, name);
    }
}
