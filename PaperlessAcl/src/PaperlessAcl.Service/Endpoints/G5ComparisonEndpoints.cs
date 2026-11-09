using System.Text.Json;
using PaperlessAcl.Contracts;
using PaperlessAcl.Ocr.Comparison;
using PaperlessAcl.Ocr.Infrastructure.G5;

namespace PaperlessAcl.Service.Endpoints;

public static class G5ComparisonEndpoints
{
    public static void MapG5Comparison(this WebApplication app, bool enabled)
    {
        if (!enabled) return;
        app.MapPost("/api/ocr/g5/comparison", ExecuteAsync).RequireAuthorization(G5ConnectorAuthentication.Policy);
    }

    private static async Task<IResult> ExecuteAsync(HttpContext context, G5Comparison comparison, CancellationToken ct)
    {
        if (!context.Request.IsHttps) return Results.BadRequest(new { error = "CONNECTOR_HTTPS_REQUIRED" });
        if (!context.Request.HasJsonContentType()) return Results.StatusCode(StatusCodes.Status415UnsupportedMediaType);
        var limit = context.Features.Get<Microsoft.AspNetCore.Http.Features.IHttpMaxRequestBodySizeFeature>();
        if (limit is not null) limit.MaxRequestBodySize = 131072;
        try
        {
            var request = await JsonSerializer.DeserializeAsync<G5ComparisonRequest>(context.Request.Body, G5ConnectorJson.Options, ct);
            if (request is null || request.Intent?.Context is null || request.Receipt is null || request.Reference is null ||
                request.Outcome is null || request.Reference.EngineManifestDigest is null)
                return Results.BadRequest(new { error = "COMPARISON_REQUEST" });
            return Results.Json(await comparison.CompareAsync(request, ct), G5ConnectorJson.Options);
        }
        catch (ContractException error) { return Results.BadRequest(new { error = error.Code }); }
        catch (Exception error) when (error is JsonException or KeyNotFoundException or InvalidOperationException or ArgumentException)
        { return Results.BadRequest(new { error = "COMPARISON_REQUEST" }); }
    }
}
