using System.Text.Json;
using PaperlessAcl.Ocr.Infrastructure.G5;

namespace PaperlessAcl.Service.Endpoints;

public static class G5Endpoints
{
    public static void MapG5Connector(this WebApplication app, bool enabled)
    {
        if (!enabled) return;
        app.MapPost("/api/ocr/g5", ExecuteAsync).RequireAuthorization(G5ConnectorAuthentication.Policy);
    }

    private static async Task<IResult> ExecuteAsync(HttpContext context, G5Connector connector, CancellationToken ct)
    {
        if (!context.Request.IsHttps) return Results.BadRequest(new { error = "CONNECTOR_HTTPS_REQUIRED" });
        if (!context.Request.HasJsonContentType()) return Results.StatusCode(StatusCodes.Status415UnsupportedMediaType);
        context.Features.Get<Microsoft.AspNetCore.Http.Features.IHttpMaxRequestBodySizeFeature>()!
            .MaxRequestBodySize = 131072;
        G5ConnectorRequest? request;
        try { request = await JsonSerializer.DeserializeAsync<G5ConnectorRequest>(context.Request.Body, G5ConnectorJson.Options, ct); }
        catch (JsonException) { return Results.BadRequest(new { error = "CONNECTOR_REQUEST" }); }
        if (request is null) return Results.BadRequest(new { error = "CONNECTOR_REQUEST" });
        var result = await connector.ExecuteAsync(request, context.User.FindFirst("azp")!.Value, ct);
        return Results.Json(result, G5ConnectorJson.Options);
    }
}
