using System.Net;
using System.Net.Http.Headers;
using System.Security.Claims;
using System.Security.Cryptography;
using Microsoft.AspNetCore.Authentication;
using Microsoft.AspNetCore.Authentication.JwtBearer;
using Microsoft.AspNetCore.Builder;
using Microsoft.AspNetCore.Hosting;
using Microsoft.Extensions.Configuration;
using Microsoft.Extensions.DependencyInjection;
using Microsoft.Extensions.Logging;
using Microsoft.IdentityModel.JsonWebTokens;
using Microsoft.IdentityModel.Protocols;
using Microsoft.IdentityModel.Protocols.OpenIdConnect;
using Microsoft.IdentityModel.Tokens;
using PaperlessAcl.Service;

namespace PaperlessAcl.Tests;

public sealed class SearchConnectorAuthenticationTests
{
    private const string Authority = "https://keycloak.invalid/realms/ocr-svc6";

    private static Dictionary<string, string?> Settings() => new()
    {
        ["Acl:SearchInbound:Enabled"] = "true", ["Acl:SearchInbound:Authority"] = Authority,
        ["Acl:SearchInbound:Audience"] = "paperless-search-acl", ["Acl:SearchInbound:ClientId"] = "paperless-django-search",
        ["Acl:SearchInbound:DispatchScope"] = "search.request", ["Acl:SearchInbound:ClockSkewSeconds"] = "0",
        ["Acl:SearchInbound:MetadataTimeoutSeconds"] = "2", ["Acl:SearchInbound:RefreshIntervalSeconds"] = "1",
        ["Acl:SearchInbound:AutomaticRefreshIntervalSeconds"] = "3600"
    };

    [Fact]
    public void Default_off_registers_no_authentication()
    {
        var services = new ServiceCollection();
        Assert.False(services.AddSearchConnectorAuthentication(new ConfigurationBuilder().Build()));
        Assert.DoesNotContain(services, descriptor => descriptor.ServiceType == typeof(IAuthenticationService));
    }

    [Fact]
    public async Task Search_and_ocr_policies_can_coexist_without_accepting_each_others_tokens()
    {
        using var rsa = RSA.Create(2048);
        var key = new RsaSecurityKey(rsa) { KeyId = "test-key" };
        var builder = WebApplication.CreateBuilder();
        builder.Logging.ClearProviders();
        builder.WebHost.UseUrls("http://127.0.0.1:0");
        var settings = Settings();
        settings["Acl:G5:Enabled"] = "true";
        settings["Acl:G5:Authority"] = Authority;
        settings["Acl:G5:Audience"] = "paperless-acl";
        settings["Acl:G5:ClientId"] = "paperless-django-ocr";
        settings["Acl:G5:DispatchScope"] = "ocr.dispatch";
        settings["Acl:G5:ClockSkewSeconds"] = "0";
        settings["Acl:G5:MetadataTimeoutSeconds"] = "2";
        settings["Acl:G5:RefreshIntervalSeconds"] = "1";
        settings["Acl:G5:AutomaticRefreshIntervalSeconds"] = "3600";
        builder.Configuration.AddInMemoryCollection(settings);
        builder.Services.AddOcrConnectorAuthentication(builder.Configuration);
        builder.Services.AddSearchConnectorAuthentication(builder.Configuration);
        foreach (var scheme in new[] { OcrConnectorAuthentication.Scheme, SearchConnectorAuthentication.Scheme })
        {
            builder.Services.Configure<JwtBearerOptions>(scheme, jwt =>
            {
                var metadata = new OpenIdConnectConfiguration { Issuer = Authority };
                metadata.SigningKeys.Add(key);
                jwt.ConfigurationManager = new StaticConfigurationManager<OpenIdConnectConfiguration>(metadata);
            });
        }
        await using var app = builder.Build();
        app.UseAuthentication();
        app.UseAuthorization();
        app.MapPost("/search", () => "accepted").RequireAuthorization(SearchConnectorAuthentication.Policy);
        app.MapPost("/ocr", () => "accepted").RequireAuthorization(OcrConnectorAuthentication.Policy);
        await app.StartAsync();
        using var client = new HttpClient { BaseAddress = new Uri(app.Urls.Single()) };
        string Token(string audience, string clientId, string scope) => new JsonWebTokenHandler().CreateToken(new SecurityTokenDescriptor
        {
            Issuer = Authority, Audience = audience, Expires = DateTime.UtcNow.AddMinutes(1),
            Subject = new ClaimsIdentity([new Claim("azp", clientId), new Claim("scope", scope)]),
            SigningCredentials = new SigningCredentials(key, SecurityAlgorithms.RsaSha256)
        });
        async Task<HttpStatusCode> Send(string path, string token)
        {
            using var request = new HttpRequestMessage(HttpMethod.Post, path);
            request.Headers.Authorization = new AuthenticationHeaderValue("Bearer", token);
            using var response = await client.SendAsync(request);
            return response.StatusCode;
        }
        var search = Token("paperless-search-acl", "paperless-django-search", "search.request");
        var ocr = Token("paperless-acl", "paperless-django-ocr", "ocr.dispatch");
        Assert.Equal(HttpStatusCode.OK, await Send("/search", search));
        Assert.Equal(HttpStatusCode.OK, await Send("/ocr", ocr));
        Assert.Equal(HttpStatusCode.Unauthorized, await Send("/search", ocr));
        Assert.Equal(HttpStatusCode.Unauthorized, await Send("/ocr", search));
    }

    [Theory]
    [InlineData("Authority", "http://keycloak.invalid/realms/ocr-svc6")]
    [InlineData("Authority", "https://user:password@keycloak.invalid/realms/ocr-svc6")]
    [InlineData("Audience", "ocr-service")]
    [InlineData("ClientId", "paperless-acl-search")]
    [InlineData("DispatchScope", "ocr.status.read")]
    [InlineData("ClockSkewSeconds", "-1")]
    [InlineData("MetadataTimeoutSeconds", "0")]
    [InlineData("RefreshIntervalSeconds", "0")]
    [InlineData("AutomaticRefreshIntervalSeconds", "0")]
    public async Task Invalid_enabled_policy_fails_startup(string field, string value)
    {
        var builder = WebApplication.CreateBuilder();
        builder.Logging.ClearProviders();
        builder.WebHost.UseUrls("http://127.0.0.1:0");
        var settings = Settings();
        settings["Acl:SearchInbound:" + field] = value;
        builder.Configuration.AddInMemoryCollection(settings);
        builder.Services.AddSearchConnectorAuthentication(builder.Configuration);
        await using var app = builder.Build();
        await Assert.ThrowsAsync<Microsoft.Extensions.Options.OptionsValidationException>(() => app.StartAsync());
    }

    [Theory]
    [InlineData("valid", HttpStatusCode.OK)]
    [InlineData("missing", HttpStatusCode.Unauthorized)]
    [InlineData("malformed", HttpStatusCode.Unauthorized)]
    [InlineData("issuer", HttpStatusCode.Unauthorized)]
    [InlineData("audience", HttpStatusCode.Unauthorized)]
    [InlineData("signature", HttpStatusCode.Unauthorized)]
    [InlineData("algorithm", HttpStatusCode.Unauthorized)]
    [InlineData("expiry", HttpStatusCode.Unauthorized)]
    [InlineData("scope", HttpStatusCode.Forbidden)]
    [InlineData("scope-prefix", HttpStatusCode.Forbidden)]
    [InlineData("client", HttpStatusCode.Forbidden)]
    public async Task Middleware_checks_identity_and_processing_permission_before_handler(string variant, HttpStatusCode expected)
    {
        using var rsa = RSA.Create(2048);
        using var otherRsa = RSA.Create(2048);
        var key = new RsaSecurityKey(rsa) { KeyId = "synthetic-test-key" };
        var builder = WebApplication.CreateBuilder();
        builder.Logging.ClearProviders();
        builder.WebHost.UseUrls("http://127.0.0.1:0");
        builder.Configuration.AddInMemoryCollection(Settings());
        Assert.True(builder.Services.AddSearchConnectorAuthentication(builder.Configuration));
        builder.Services.Configure<JwtBearerOptions>(SearchConnectorAuthentication.Scheme, jwt =>
        {
            var metadata = new OpenIdConnectConfiguration { Issuer = Authority };
            metadata.SigningKeys.Add(key);
            jwt.ConfigurationManager = new StaticConfigurationManager<OpenIdConnectConfiguration>(metadata);
        });
        await using var app = builder.Build();
        app.UseAuthentication();
        app.UseAuthorization();
        var calls = 0;
        app.MapPost("/probe", () => { calls++; return "accepted"; }).RequireAuthorization(SearchConnectorAuthentication.Policy);
        await app.StartAsync();
        using var client = new HttpClient { BaseAddress = new Uri(app.Urls.Single()), Timeout = TimeSpan.FromSeconds(10) };
        var now = DateTime.UtcNow;
        var token = new JsonWebTokenHandler().CreateToken(new SecurityTokenDescriptor
        {
            Issuer = variant == "issuer" ? "https://other.invalid" : Authority,
            Audience = variant == "audience" ? "ocr-service" : "paperless-search-acl",
            IssuedAt = now.AddMinutes(-2), NotBefore = now.AddMinutes(-2),
            Expires = variant == "expiry" ? now.AddMinutes(-1) : now.AddMinutes(1),
            Subject = new ClaimsIdentity(new[]
            {
                new Claim("azp", variant == "client" ? "paperless-acl-search" : "paperless-django-search"),
                new Claim("scope", variant switch { "scope" => "ocr.status.read", "scope-prefix" => "search.request.extra", _ => "search.request" })
            }),
            SigningCredentials = new SigningCredentials(variant == "signature" ? new RsaSecurityKey(otherRsa) { KeyId = key.KeyId } : key,
                variant == "algorithm" ? SecurityAlgorithms.RsaSha512 : SecurityAlgorithms.RsaSha256)
        });
        using var request = new HttpRequestMessage(HttpMethod.Post, "/probe");
        if (variant != "missing") request.Headers.Authorization = new AuthenticationHeaderValue("Bearer", variant == "malformed" ? "malformed" : token);
        request.Headers.Add("X-User-Id", "synthetic-admin");
        using var response = await client.SendAsync(request);
        Assert.Equal(expected, response.StatusCode);
        Assert.Equal(expected == HttpStatusCode.OK ? 1 : 0, calls);
        Assert.DoesNotContain("error_description", string.Join(" ", response.Headers.WwwAuthenticate));
        await app.StopAsync();
    }
}
