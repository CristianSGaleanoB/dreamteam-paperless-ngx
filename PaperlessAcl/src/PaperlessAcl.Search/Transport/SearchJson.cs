using System.Text;
using System.Text.Json;

namespace PaperlessAcl.Search.Transport;

internal static partial class SearchJson
{
    internal static string Serialize(SearchCandidatesRequest request) => Write(writer =>
    {
        writer.WriteString("mode", Mode(request.Mode));
        if (request.Mode == SearchMode.MoreLike)
            writer.WriteNumber("seedRootDocumentId", request.SeedRootDocumentId!.Value);
        else
            writer.WriteString("queryText", request.QueryText);
        writer.WriteNumber("limit", request.Limit);
        Optional(writer, "cursor", request.Cursor);
        if (request.Sort is { } sort)
        {
            writer.WriteStartObject("sort");
            writer.WriteString("field", SortField(sort.Field));
            writer.WriteString("direction", SortDirection(sort.Direction));
            writer.WriteEndObject();
        }
    });

    internal static string Serialize(SuggestTermsRequest request) => Write(writer =>
    {
        writer.WriteString("prefix", request.Prefix);
        writer.WriteNumber("limit", request.Limit);
        writer.WriteStartObject("viewer");
        if (request.Viewer.UserId is { } userId)
        {
            writer.WriteNumber("userId", userId);
            WriteIds(writer, "groupIds", request.Viewer.GroupIds);
        }
        else
            writer.WriteBoolean("unrestricted", true);
        writer.WriteEndObject();
        Optional(writer, "sessionToken", request.SessionToken);
        Optional(writer, "cursor", request.Cursor);
    });

    internal static string Serialize(SuggestionSupportRequest request) => Write(writer =>
    {
        writer.WriteString("sessionToken", request.SessionToken);
        writer.WriteString("termToken", request.TermToken);
        writer.WriteNumber("limit", request.Limit);
        Optional(writer, "cursor", request.Cursor);
    });

    internal static string Serialize(GetHighlightsRequest request) => Write(writer =>
    {
        writer.WriteString("mode", Mode(request.Mode));
        writer.WriteString("queryText", request.QueryText);
        WriteIds(writer, "rootDocumentIds", request.RootDocumentIds);
    });

    private static string Mode(SearchMode mode) => mode switch
    {
        SearchMode.Text => "TEXT", SearchMode.Title => "TITLE",
        SearchMode.Advanced => "ADVANCED", SearchMode.MoreLike => "MORE_LIKE",
        _ => throw new ArgumentOutOfRangeException(nameof(mode))
    };

    private static string SortField(SearchSortField field) => field switch
    {
        SearchSortField.Relevance => "RELEVANCE",
        SearchSortField.Created => "CREATED",
        SearchSortField.Added => "ADDED",
        SearchSortField.Modified => "MODIFIED",
        SearchSortField.ArchiveSerialNumber => "ARCHIVE_SERIAL_NUMBER",
        SearchSortField.PageCount => "PAGE_COUNT",
        SearchSortField.NumNotes => "NUM_NOTES",
        _ => throw new ArgumentOutOfRangeException(nameof(field))
    };

    private static string SortDirection(SearchSortDirection direction) => direction switch
    {
        SearchSortDirection.Asc => "ASC",
        SearchSortDirection.Desc => "DESC",
        _ => throw new ArgumentOutOfRangeException(nameof(direction))
    };

    private static void Optional(Utf8JsonWriter writer, string name, string? value)
    {
        if (value is not null) writer.WriteString(name, value);
    }

    private static void WriteIds(Utf8JsonWriter writer, string name, IReadOnlyList<long> ids)
    {
        writer.WriteStartArray(name);
        foreach (var id in ids) writer.WriteNumberValue(id);
        writer.WriteEndArray();
    }

    private static string Write(Action<Utf8JsonWriter> write)
    {
        using var stream = new MemoryStream();
        using (var writer = new Utf8JsonWriter(stream))
        {
            writer.WriteStartObject();
            write(writer);
            writer.WriteEndObject();
        }
        return Encoding.UTF8.GetString(stream.ToArray());
    }

    internal static SearchCandidatesResponse ReadCandidates(string json)
    {
        using var document = JsonDocument.Parse(json);
        var root = document.RootElement;
        Object(root, "hits", "hasMore", "nextCursor", "candidateCount");
        var hits = Array(root, "hits", hit =>
        {
            Object(hit, "rootDocumentId", "candidateRank", "score");
            double? score = null;
            if (hit.TryGetProperty("score", out var value))
            {
                if (value.ValueKind != JsonValueKind.Number || !value.TryGetDouble(out var number) || !double.IsFinite(number))
                    throw Invalid("score");
                if (number == 0 && value.GetRawText().Split('e', 'E')[0].Any(c => c is >= '1' and <= '9'))
                    throw Invalid("score underflow");
                score = number;
            }
            return new CandidateHit(Integer(Required(hit, "rootDocumentId"), 1),
                Integer(Required(hit, "candidateRank"), 1), score);
        });
        CandidateCount? count = null;
        if (root.TryGetProperty("candidateCount", out var item))
        {
            Object(item, "value", "relation");
            var relation = Text(Required(item, "relation")) switch
            {
                "EXACT" => CandidateCountRelation.Exact,
                "AT_LEAST" => CandidateCountRelation.AtLeast,
                _ => throw Invalid("relation")
            };
            count = new(Integer(Required(item, "value"), 0), relation);
        }
        var (more, cursor) = Page(root);
        return new(hits, more, cursor, count);
    }

    internal static SuggestTermsResponse ReadSuggestions(string json)
    {
        using var document = JsonDocument.Parse(json);
        var root = document.RootElement;
        Object(root, "sessionToken", "expiresAt", "suggestions", "hasMore", "nextCursor");
        var session = SessionToken(Required(root, "sessionToken"));
        var expires = Timestamp(Required(root, "expiresAt"));
        var suggestions = Array(root, "suggestions", item =>
        {
            Object(item, "term", "termToken", "documentCount");
            return new TermSuggestion(Text(Required(item, "term"), 1), Token(Required(item, "termToken")),
                Integer(Required(item, "documentCount"), 1));
        });
        var (more, cursor) = Page(root);
        return new(session, expires, suggestions, more, cursor);
    }

    internal static SuggestionSupportResponse ReadSupport(string json)
    {
        using var document = JsonDocument.Parse(json);
        var root = document.RootElement;
        Object(root, "rootDocumentIds", "hasMore", "nextCursor");
        var ids = Array(root, "rootDocumentIds", item => Integer(item, 1));
        if (ids.Distinct().Count() != ids.Count) throw Invalid("rootDocumentIds duplicates");
        var (more, cursor) = Page(root);
        return new(ids, more, cursor);
    }

    internal static GetHighlightsResponse ReadHighlights(string json)
    {
        using var document = JsonDocument.Parse(json);
        var root = document.RootElement;
        Object(root, "hits");
        return new(Array(root, "hits", item =>
        {
            Object(item, "rootDocumentId", "highlights");
            var fields = Required(item, "highlights");
            Object(fields, "content", "notes");
            return new HighlightHit(Integer(Required(item, "rootDocumentId"), 1), new(
                fields.TryGetProperty("content", out var content) ? Text(content) : null,
                fields.TryGetProperty("notes", out var notes) ? Text(notes) : null));
        }));
    }
}
