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

public sealed class OcrConnectorAuthenticationTests
{
    private const string Authority = "https://keycloak.invalid/realms/ocr-svc6";

    private static Dictionary<string, string?> Settings() => new()
    {
        ["Acl:G5:Enabled"] = "true", ["Acl:G5:Authority"] = Authority,
        ["Acl:G5:Audience"] = "paperless-acl", ["Acl:G5:ClientId"] = "paperless-django-ocr",
        ["Acl:G5:DispatchScope"] = "ocr.dispatch", ["Acl:G5:ClockSkewSeconds"] = "0",
        ["Acl:G5:MetadataTimeoutSeconds"] = "2", ["Acl:G5:RefreshIntervalSeconds"] = "1",
        ["Acl:G5:AutomaticRefreshIntervalSeconds"] = "3600"
    };

    [Fact]
    public void Default_off_registers_no_authentication()
    {
        var services = new ServiceCollection();
        Assert.False(services.AddOcrConnectorAuthentication(new ConfigurationBuilder().Build()));
        Assert.DoesNotContain(services, descriptor => descriptor.ServiceType == typeof(IAuthenticationService));
    }

    [Theory]
    [InlineData("Authority", "http://keycloak.invalid/realms/ocr-svc6")]
    [InlineData("Authority", "https://user:password@keycloak.invalid/realms/ocr-svc6")]
    [InlineData("Audience", "ocr-service")]
    [InlineData("ClientId", "ocr-svc6-acl")]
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
        settings["Acl:G5:" + field] = value;
        builder.Configuration.AddInMemoryCollection(settings);
        builder.Services.AddOcrConnectorAuthentication(builder.Configuration);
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
        Assert.True(builder.Services.AddOcrConnectorAuthentication(builder.Configuration));
        builder.Services.Configure<JwtBearerOptions>(OcrConnectorAuthentication.Scheme, jwt =>
        {
            var metadata = new OpenIdConnectConfiguration { Issuer = Authority };
            metadata.SigningKeys.Add(key);
            jwt.ConfigurationManager = new StaticConfigurationManager<OpenIdConnectConfiguration>(metadata);
        });
        await using var app = builder.Build();
        app.UseAuthentication();
        app.UseAuthorization();
        var calls = 0;
        app.MapPost("/probe", () => { calls++; return "accepted"; }).RequireAuthorization(OcrConnectorAuthentication.Policy);
        await app.StartAsync();
        using var client = new HttpClient { BaseAddress = new Uri(app.Urls.Single()), Timeout = TimeSpan.FromSeconds(10) };
        var now = DateTime.UtcNow;
        var token = new JsonWebTokenHandler().CreateToken(new SecurityTokenDescriptor
        {
            Issuer = variant == "issuer" ? "https://other.invalid" : Authority,
            Audience = variant == "audience" ? "ocr-service" : "paperless-acl",
            IssuedAt = now.AddMinutes(-2), NotBefore = now.AddMinutes(-2),
            Expires = variant == "expiry" ? now.AddMinutes(-1) : now.AddMinutes(1),
            Subject = new ClaimsIdentity(new[]
            {
                new Claim("azp", variant == "client" ? "ocr-svc6-acl" : "paperless-django-ocr"),
                new Claim("scope", variant switch { "scope" => "ocr.status.read", "scope-prefix" => "ocr.dispatch.extra", _ => "ocr.dispatch" })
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
