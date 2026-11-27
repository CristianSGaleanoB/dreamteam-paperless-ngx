using System.Text.Json;
using PaperlessAcl.Ocr.Infrastructure.Events;

namespace PaperlessAcl.Service.Endpoints;

/// <summary>Protected HTTPS JSON entry for compare-only dispatch/receive/confirm operations.</summary>
public static class OcrConnectorEndpoints
{
    /// <summary>Maps the active compare connector only when its authenticated runtime is enabled.</summary>
    /// <param name="app">Existing host whose separately gated OCR routes are mapped.</param>
    /// <param name="enabled">Explicit capability gate for this endpoint group.</param>
    public static void MapOcrConnector(this WebApplication app, bool enabled)
    {
        if (!enabled) return;
        app.MapPost("/api/ocr/g5", ExecuteAsync).RequireAuthorization(OcrConnectorAuthentication.Policy);
    }

    /// <summary>Requires HTTPS JSON, bounds the request body and delegates one machine-authenticated connector operation.</summary>
    /// <param name="context">Authenticated HTTP request context and bounded response destination.</param>
    /// <param name="connector">Active signed-event/receipt connector.</param>
    /// <param name="ct">Cooperative cancellation for this operation and its delegated I/O.</param>
    /// <returns>A task yielding the bounded HTTP status or JSON response described by this endpoint.</returns>
    private static async Task<IResult> ExecuteAsync(HttpContext context, OcrEventConnector connector, CancellationToken ct)
    {
        if (!context.Request.IsHttps) return Results.BadRequest(new { error = "CONNECTOR_HTTPS_REQUIRED" });
        if (!context.Request.HasJsonContentType()) return Results.StatusCode(StatusCodes.Status415UnsupportedMediaType);
        context.Features.Get<Microsoft.AspNetCore.Http.Features.IHttpMaxRequestBodySizeFeature>()!
            .MaxRequestBodySize = 131072;
        OcrConnectorRequest? request;
        try { request = await JsonSerializer.DeserializeAsync<OcrConnectorRequest>(context.Request.Body, OcrConnectorJson.Options, ct); }
        catch (JsonException) { return Results.BadRequest(new { error = "CONNECTOR_REQUEST" }); }
        if (request is null) return Results.BadRequest(new { error = "CONNECTOR_REQUEST" });
        var result = await connector.ExecuteAsync(request, context.User.FindFirst("azp")!.Value, ct);
        return Results.Json(result, OcrConnectorJson.Options);
    }
}
