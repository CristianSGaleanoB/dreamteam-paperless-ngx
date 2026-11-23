using Microsoft.AspNetCore.Builder;
using Microsoft.AspNetCore.Hosting;
using Microsoft.AspNetCore.Routing;
using Microsoft.Extensions.Configuration;
using Microsoft.Extensions.DependencyInjection;
using Microsoft.Extensions.Options;
using PaperlessAcl.Ocr.Interfaces;
using PaperlessAcl.Service;
using PaperlessAcl.Service.Endpoints;

namespace PaperlessAcl.Tests;

public sealed class HistoricalHostingTests
{
    [Theory]
    [InlineData("Production")]
    [InlineData("Testing")]
    public async Task Explicit_exclusion_avoids_historical_validation_dependencies_and_routes(string environment)
    {
        var builder = WebApplication.CreateBuilder(new WebApplicationOptions { EnvironmentName = environment });
        builder.Configuration.AddInMemoryCollection(new Dictionary<string, string?>
        {
            ["Acl:Historical:Enabled"] = "false",
            ["Acl:Transport"] = "invalid-unused-backend"
        });
        var historical = builder.Services.AddHistoricalOcr(builder.Configuration, builder.Environment);
        Assert.Null(historical);
        Assert.DoesNotContain(builder.Services, service => service.ServiceType == typeof(IOcrAclAdapter));
        await using var app = builder.Build();
        app.MapOcrEndpoints(historical is not null);
        var routes = ((IEndpointRouteBuilder)app).DataSources.SelectMany(source => source.Endpoints)
            .OfType<RouteEndpoint>().Select(route => route.RoutePattern.RawText).ToArray();
        Assert.DoesNotContain("/api/ocr/process", routes);
        Assert.DoesNotContain("/api/ocr/jobs/{jobId:guid}", routes);
        Assert.Contains("/health/live", routes);
        Assert.Contains("/health/ready", routes);
    }

    [Fact]
    public void Historical_default_still_rejects_mock_transport_in_production()
    {
        var builder = WebApplication.CreateBuilder(new WebApplicationOptions { EnvironmentName = "Production" });
        Assert.Throws<OptionsValidationException>(() =>
            builder.Services.AddHistoricalOcr(builder.Configuration, builder.Environment));
    }

    [Fact]
    public async Task Historical_development_default_preserves_adapters_and_routes()
    {
        var builder = WebApplication.CreateBuilder(new WebApplicationOptions { EnvironmentName = "Development" });
        var historical = builder.Services.AddHistoricalOcr(builder.Configuration, builder.Environment);
        Assert.NotNull(historical);
        await using var app = builder.Build();
        Assert.NotNull(app.Services.GetRequiredService<IOcrAclAdapter>());
        app.MapOcrEndpoints(historical is not null);
        var routes = ((IEndpointRouteBuilder)app).DataSources.SelectMany(source => source.Endpoints)
            .OfType<RouteEndpoint>().Select(route => route.RoutePattern.RawText).ToArray();
        Assert.Contains("/api/ocr/process", routes);
        Assert.Contains("/api/ocr/jobs/{jobId:guid}", routes);
    }
}
