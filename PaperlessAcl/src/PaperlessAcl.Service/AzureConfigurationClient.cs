using System.Net.Http.Headers;
using System.Text.Json;
using System.Text.RegularExpressions;
using PaperlessAcl.Contracts;

namespace PaperlessAcl.Service;

/// <summary>Authenticated bounded control-plane transport. Credentials never enter processing contracts.</summary>
public sealed class AzureConfigurationClient(IHttpClientFactory clients, IConfiguration configuration)
{
    private string Origin => (configuration["Acl:AzureAdministration:ServiceOrigin"] ?? throw new InvalidOperationException()).TrimEnd('/');
    public async Task<(int Status, string Body)> ForwardAsync(HttpMethod method, string? body, string bearer, string correlation, CancellationToken ct)
    {
        using var request = new HttpRequestMessage(method, Origin + "/admin/azure");
        request.Headers.Authorization = AuthenticationHeaderValue.Parse(bearer);
        request.Headers.Add("X-Correlation-ID", correlation);
        if (body is not null) request.Content = new StringContent(body, System.Text.Encoding.UTF8, "application/json");
        using var response = await clients.CreateClient("azure-configuration").SendAsync(request, HttpCompletionOption.ResponseHeadersRead, ct);
        return ((int)response.StatusCode, await ReadBoundedAsync(response.Content, ct));
    }
    public async Task<string> PoliciesAsync(CancellationToken ct)
    {
        var authority = configuration["Acl:G5:Authority"] ?? throw new InvalidOperationException();
        var secret = await File.ReadAllTextAsync(configuration["Acl:AzureAdministration:PolicySecretFile"] ?? throw new InvalidOperationException(), ct);
        using var tokenRequest = new HttpRequestMessage(HttpMethod.Post, authority + "/protocol/openid-connect/token")
        {
            Content = new FormUrlEncodedContent(new Dictionary<string,string> { ["grant_type"] = "client_credentials",
                ["client_id"] = "ocr-svc6-acl", ["client_secret"] = secret.Trim(), ["scope"] = "ocr.policy.read" })
        };
        var correlation = Guid.NewGuid().ToString();
        tokenRequest.Headers.Add("X-Correlation-ID", correlation);
        var http = clients.CreateClient("azure-configuration");
        using var tokenResponse = await http.SendAsync(tokenRequest, HttpCompletionOption.ResponseHeadersRead, ct);
        if (!tokenResponse.IsSuccessStatusCode) throw new HttpRequestException("Policy authentication unavailable.");
        using var token = JsonDocument.Parse(await ReadBoundedAsync(tokenResponse.Content, ct));
        using var request = new HttpRequestMessage(HttpMethod.Get, Origin + "/admin/azure/policies");
        request.Headers.Authorization = new("Bearer", token.RootElement.GetProperty("access_token").GetString());
        request.Headers.Add("X-Correlation-ID", correlation);
        using var response = await http.SendAsync(request, HttpCompletionOption.ResponseHeadersRead, ct);
        if (!response.IsSuccessStatusCode) throw new HttpRequestException("Policy registry unavailable.");
        return await ReadBoundedAsync(response.Content, ct);
    }
    public CloudExecutionBinding? FindBinding(string digest)
    {
        using var status = JsonDocument.Parse(PoliciesAsync(CancellationToken.None).GetAwaiter().GetResult());
        var digests = status.RootElement.GetProperty("policy_digests").EnumerateArray().Select(d => d.GetString()).ToArray();
        if (digests.Any(d => d is null || !Regex.IsMatch(d, @"\A[a-f0-9]{64}\z"))) throw new InvalidDataException("Invalid trusted policy registry.");
        return digests.Contains(digest, StringComparer.Ordinal) ? new(new("azure-document-intelligence", 1, digest), digest) : null;
    }
    private static async Task<string> ReadBoundedAsync(HttpContent content, CancellationToken ct)
    {
        await using var stream = await content.ReadAsStreamAsync(ct);
        var buffer = new byte[65537];
        var count = await stream.ReadAtLeastAsync(buffer, buffer.Length, false, ct);
        if (count > 65536) throw new InvalidDataException("Configuration response exceeds limit.");
        return System.Text.Encoding.UTF8.GetString(buffer, 0, count);
    }
    public static void Register(IServiceCollection services, IConfiguration configuration)
    {
        var origin = configuration["Acl:AzureAdministration:ServiceOrigin"];
        if (!Uri.TryCreate(origin, UriKind.Absolute, out var uri) || uri.Scheme != "https" || uri.UserInfo.Length != 0 ||
            uri.Query.Length != 0 || uri.Fragment.Length != 0 || uri.AbsolutePath != "/") throw new InvalidOperationException("Azure administration requires a trusted HTTPS service origin.");
        services.AddHttpClient("azure-configuration", http => http.Timeout = TimeSpan.FromSeconds(30))
            .ConfigurePrimaryHttpMessageHandler(() => new SocketsHttpHandler { AllowAutoRedirect = false, UseProxy = false, UseCookies = false });
        services.AddSingleton<AzureConfigurationClient>();
        services.AddAuthorizationBuilder().AddPolicy("AzureConfigure", policy => policy.AddAuthenticationSchemes(OcrConnectorAuthentication.Scheme)
            .RequireAuthenticatedUser().RequireAssertion(context => context.User.FindAll("azp").Select(c => c.Value).SequenceEqual(["paperless-django-ocr"]) &&
                context.User.FindAll("scope").SelectMany(c => c.Value.Split(' ', StringSplitOptions.RemoveEmptyEntries)).Contains("ocr.config.manage", StringComparer.Ordinal)));
    }
    public static void Map(WebApplication app)
    {
        app.MapMethods("/api/ocr/configuration", ["GET", "PUT"], async Task<IResult> (HttpContext context, AzureConfigurationClient client, CancellationToken ct) =>
        {
            if (!context.Request.IsHttps || !Guid.TryParse(context.Request.Headers["X-Correlation-ID"], out _)) return Results.BadRequest();
            context.Response.Headers.CacheControl = "no-store";
            try
            {
                string? body = null;
                if (context.Request.Method == "PUT")
                {
                    var buffer = new byte[8193];
                    var count = await context.Request.Body.ReadAtLeastAsync(buffer, buffer.Length, false, ct);
                    if (count > 8192) return Results.BadRequest();
                    body = System.Text.Encoding.UTF8.GetString(buffer, 0, count);
                }
                var response = await client.ForwardAsync(new(context.Request.Method), body, context.Request.Headers.Authorization.ToString(), context.Request.Headers["X-Correlation-ID"].ToString(), ct);
                if (response.Status != 200) return Results.Json(new { error = response.Status == 409 ? "OCR_CONFIGURATION_CONFLICT" : "OCR_CONFIGURATION_REJECTED" }, statusCode: response.Status is 400 or 409 ? response.Status : 503);
                return Results.Content(response.Body, "application/json", statusCode: 200);
            }
            catch (Exception error) when (error is HttpRequestException or IOException or JsonException or InvalidOperationException or OperationCanceledException)
            { return Results.Json(new { error = "OCR_CONFIGURATION_UNAVAILABLE" }, statusCode: 503); }
        }).RequireAuthorization("AzureConfigure");
        app.MapGet("/api/ocr/configuration/policy", async Task<IResult> (HttpContext context, AzureConfigurationClient client, CancellationToken ct) =>
        {
            context.Response.Headers.CacheControl = "no-store";
            if (!context.Request.IsHttps || !Guid.TryParse(context.Request.Headers["X-Correlation-ID"], out _)) return Results.BadRequest();
            try { return Results.Content(await client.PoliciesAsync(ct), "application/json"); }
            catch (Exception error) when (error is HttpRequestException or IOException or JsonException or InvalidOperationException or OperationCanceledException)
            { return Results.StatusCode(503); }
        }).RequireAuthorization(OcrConnectorAuthentication.Policy);
    }
}
