using System.Net;
using System.Text.Json;

namespace PaperlessAcl.Search.Transport;

internal static partial class SearchJson
{
    internal static SearchError ReadError(string json, HttpStatusCode status, string path, Guid correlationId)
    {
        using var document = JsonDocument.Parse(json);
        var root = document.RootElement;
        Object(root, "code", "message", "retryable", "correlationId", "details");
        var code = Text(Required(root, "code"));
        _ = Text(Required(root, "message"));
        var retry = Required(root, "retryable");
        if (retry.ValueKind is not (JsonValueKind.True or JsonValueKind.False)) throw Invalid("retryable");
        if (!Guid.TryParseExact(Text(Required(root, "correlationId")), "D", out var remoteId))
            throw Invalid("correlationId");
        if (root.TryGetProperty("details", out _))
            _ = Array(root, "details", detail =>
            {
                Object(detail, "field", "message");
                _ = Text(Required(detail, "message"));
                if (detail.TryGetProperty("field", out var field)) _ = Text(field);
                return true;
            });

        var kind = ((int)status, code) switch
        {
            (400, "INVALID_MODE" or "INVALID_QUERY" or "QUERY_TOO_LONG" or "INVALID_DATE" or "INVALID_NUMBER" or "INVALID_CURSOR") => SearchErrorKind.InvalidRequest,
            (401, "UNAUTHENTICATED_SERVICE") => SearchErrorKind.ServiceUnauthenticated,
            (403, "FORBIDDEN_SERVICE") => SearchErrorKind.ServiceForbidden,
            (410, "CURSOR_EXPIRED") => SearchErrorKind.CursorExpired,
            (429, "OVERLOADED") => SearchErrorKind.Overloaded,
            (500, "INTERNAL_ERROR") => SearchErrorKind.ServerFailure,
            (503, "SERVICE_UNAVAILABLE") => SearchErrorKind.Unavailable,
            (504, "TIMEOUT") => SearchErrorKind.RemoteTimeout,
            _ => throw Invalid("status/code combination")
        };
        if (status == HttpStatusCode.BadRequest)
        {
            if (path.Contains("/suggestions", StringComparison.Ordinal) && code is not ("INVALID_QUERY" or "INVALID_CURSOR"))
                throw Invalid("operation error code");
            if (path.EndsWith("/highlights", StringComparison.Ordinal) && code == "INVALID_CURSOR")
                throw Invalid("operation error code");
        }
        if (path.EndsWith("/highlights", StringComparison.Ordinal) && status == HttpStatusCode.Gone)
            throw Invalid("undocumented highlights status");
        // Remote retryability is only advisory, and only for contract-described transient failures.
        var retryable = remoteId == correlationId && retry.GetBoolean()
            && kind is SearchErrorKind.Overloaded or SearchErrorKind.Unavailable or SearchErrorKind.RemoteTimeout;
        return new(kind, correlationId, status, code, remoteId, retryable);
    }
}
