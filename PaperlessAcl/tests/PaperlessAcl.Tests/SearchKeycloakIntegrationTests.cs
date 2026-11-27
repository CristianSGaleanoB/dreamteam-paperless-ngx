using System.Net;
using System.Net.Http.Headers;
using System.Net.Http.Json;
using Microsoft.AspNetCore.Builder;
using Microsoft.AspNetCore.Hosting;
using Microsoft.AspNetCore.Http;
using Microsoft.Extensions.Configuration;
using Microsoft.Extensions.DependencyInjection;
using Microsoft.Extensions.Logging;
using PaperlessAcl.Service;

namespace PaperlessAcl.Tests;

public sealed class SearchKeycloakFactAttribute : FactAttribute
{
    public SearchKeycloakFactAttribute()
    {
        if (string.IsNullOrWhiteSpace(Environment.GetEnvironmentVariable("US049_AUTHORITY")))
            Skip = "Set US049_AUTHORITY and the private test configuration to run the live IAM test.";
    }
}

public sealed class SearchKeycloakIntegrationTests
{
    [SearchKeycloakFact]
    public async Task Existing_keycloak_authenticates_search_boundaries_and_isolates_ocr()
    {
        string Required(string name) => Environment.GetEnvironmentVariable(name)
            ?? throw new InvalidOperationException($"Missing {name} for the live IAM test.");
        var authority = Required("US049_AUTHORITY");
        using var keycloak = new HttpClient { Timeout = TimeSpan.FromSeconds(15) };
        async Task<string> Token(string client, string secretPath, string scope)
        {
            var secret = (await File.ReadAllTextAsync(secretPath)).Trim();
            using var body = new FormUrlEncodedContent(new Dictionary<string, string>
            {
                ["grant_type"] = "client_credentials", ["client_id"] = client,
                ["client_secret"] = secret, ["scope"] = scope
            });
            using var response = await keycloak.PostAsync(authority + "/protocol/openid-connect/token", body);
            response.EnsureSuccessStatusCode();
            var token = await response.Content.ReadFromJsonAsync<TokenResponse>();
            return token?.AccessToken ?? throw new InvalidOperationException("Token response is invalid.");
        }
        var django = await Token("paperless-django-search", Required("US049_DJANGO_SECRET_FILE"), "search.request");
        var acl = await Token("paperless-acl-search", Required("US049_ACL_SECRET_FILE"), "search.query");
        var ocr = await Token("paperless-django-ocr", Required("US049_OCR_SECRET_FILE"), "ocr.dispatch");

        var builder = WebApplication.CreateBuilder();
        builder.Logging.ClearProviders();
        builder.WebHost.UseUrls("http://127.0.0.1:0");
        builder.Configuration.AddInMemoryCollection(new Dictionary<string, string?>
        {
            ["Acl:SearchInbound:Enabled"] = "true", ["Acl:SearchInbound:Authority"] = authority,
            ["Acl:SearchInbound:Audience"] = "paperless-search-acl", ["Acl:SearchInbound:ClientId"] = "paperless-django-search",
            ["Acl:SearchInbound:DispatchScope"] = "search.request", ["Acl:SearchInbound:ClockSkewSeconds"] = "0",
            ["Acl:SearchInbound:MetadataTimeoutSeconds"] = "5", ["Acl:SearchInbound:RefreshIntervalSeconds"] = "1",
            ["Acl:SearchInbound:AutomaticRefreshIntervalSeconds"] = "3600"
        });
        builder.Services.AddSearchConnectorAuthentication(builder.Configuration);
        await using var app = builder.Build();
        app.UseAuthentication();
        app.UseAuthorization();
        app.MapPost("/probe", () => Results.Ok()).RequireAuthorization(SearchConnectorAuthentication.Policy);
        await app.StartAsync();
        using var client = new HttpClient { BaseAddress = new Uri(app.Urls.Single()) };
        async Task<HttpStatusCode> Post(HttpClient target, string path, string? bearer)
        {
            using var request = new HttpRequestMessage(HttpMethod.Post, path);
            if (bearer is not null) request.Headers.Authorization = new AuthenticationHeaderValue("Bearer", bearer);
            request.Content = JsonContent.Create(new { });
            using var response = await target.SendAsync(request);
            return response.StatusCode;
        }
        Assert.Equal(HttpStatusCode.OK, await Post(client, "/probe", django));
        Assert.Equal(HttpStatusCode.Unauthorized, await Post(client, "/probe", null));
        Assert.Equal(HttpStatusCode.Unauthorized, await Post(client, "/probe", ocr));
        Assert.Equal(HttpStatusCode.Unauthorized, await Post(client, "/probe", acl));

        using var search = new HttpClient { BaseAddress = new Uri(Required("US049_SEARCH_URL")) };
        // An empty payload must reach request validation only after service authentication succeeds.
        Assert.Equal(HttpStatusCode.BadRequest, await Post(search, "/api/v1/search/candidates", acl));
        Assert.Equal(HttpStatusCode.Unauthorized, await Post(search, "/api/v1/search/candidates", null));
        Assert.Equal(HttpStatusCode.Unauthorized, await Post(search, "/api/v1/search/candidates", django));
        Assert.Equal(HttpStatusCode.Unauthorized, await Post(search, "/api/v1/search/candidates", ocr));
    }

    private sealed record TokenResponse([property: System.Text.Json.Serialization.JsonPropertyName("access_token")] string AccessToken);
}
