using System.Net;
using System.Security.Claims;
using System.Text;
using Microsoft.AspNetCore.Authorization;
using Microsoft.Extensions.Configuration;
using Microsoft.Extensions.DependencyInjection;
using PaperlessAcl.Service;

namespace PaperlessAcl.Tests;

public sealed class AzureConfigurationClientTests
{
    private static IConfiguration Configuration() => new ConfigurationBuilder().AddInMemoryCollection(new Dictionary<string,string?> {
        ["Acl:AzureAdministration:ServiceOrigin"] = "https://ocr.test",
        ["Acl:G5:Authority"] = "https://keycloak.test/realms/ocr-svc6"
    }).Build();

    [Theory]
    [InlineData("paperless-django-ocr", "ocr.config.manage", true)]
    [InlineData("paperless-django-ocr", "ocr.dispatch", false)]
    [InlineData("ocr-svc6-acl", "ocr.config.manage", false)]
    [InlineData("paperless-django-ocr", "ocr.config.manage.extra", false)]
    public async Task AdministrativePermissionIsSeparateFromDispatch(string client, string scope, bool allowed)
    {
        var services = new ServiceCollection(); services.AddLogging();
        AzureConfigurationClient.Register(services, Configuration());
        await using var provider = services.BuildServiceProvider();
        var principal = new ClaimsPrincipal(new ClaimsIdentity([new("azp", client), new("scope", scope)], "synthetic-validated-identity"));
        var result = await provider.GetRequiredService<IAuthorizationService>().AuthorizeAsync(principal, null, "AzureConfigure");
        Assert.Equal(allowed, result.Succeeded);
    }

    [Fact]
    public async Task ForwardingUsesTheSameConfigurationBearerAndCorrelationOverHttps()
    {
        var correlation = Guid.NewGuid().ToString();
        var handler = new FixtureHandler(async request => {
            Assert.Equal("https://ocr.test/admin/azure", request.RequestUri!.AbsoluteUri);
            Assert.Equal("Bearer synthetic-token", request.Headers.Authorization!.ToString());
            Assert.Equal(correlation, Assert.Single(request.Headers.GetValues("X-Correlation-ID")));
            Assert.Equal("{\"api_key\":\"synthetic-key\"}", await request.Content!.ReadAsStringAsync());
            return new(HttpStatusCode.OK) { Content = new StringContent("{\"revision\":1}") };
        });
        using var http = new HttpClient(handler);
        var client = new AzureConfigurationClient(new FixtureFactory(http), Configuration());
        var result = await client.ForwardAsync(HttpMethod.Put, "{\"api_key\":\"synthetic-key\"}", "Bearer synthetic-token", correlation, default);
        Assert.Equal(200, result.Status);
        Assert.DoesNotContain("synthetic-key", result.Body);
    }

    [Fact]
    public async Task OversizedResponsesFailClosed()
    {
        using var http = new HttpClient(new FixtureHandler(_ => Task.FromResult(new HttpResponseMessage(HttpStatusCode.OK) {
            Content = new StringContent(new string('x', 65537), Encoding.UTF8, "application/json") })));
        var client = new AzureConfigurationClient(new FixtureFactory(http), Configuration());
        await Assert.ThrowsAsync<InvalidDataException>(() => client.ForwardAsync(HttpMethod.Get, null,
            "Bearer synthetic-token", Guid.NewGuid().ToString(), default));
    }

    private sealed class FixtureFactory(HttpClient http) : IHttpClientFactory
    { public HttpClient CreateClient(string name) => http; }
    private sealed class FixtureHandler(Func<HttpRequestMessage,Task<HttpResponseMessage>> respond) : HttpMessageHandler
    { protected override Task<HttpResponseMessage> SendAsync(HttpRequestMessage request, CancellationToken ct) => respond(request); }
}
