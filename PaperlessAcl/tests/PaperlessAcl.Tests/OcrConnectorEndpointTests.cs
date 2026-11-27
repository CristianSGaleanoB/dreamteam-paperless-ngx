using Microsoft.AspNetCore.Builder;
using Microsoft.AspNetCore.Routing;
using Microsoft.AspNetCore.Authorization;
using PaperlessAcl.Service.Endpoints;
using PaperlessAcl.Service;

namespace PaperlessAcl.Tests;

public sealed class OcrConnectorEndpointTests
{
    [Theory]
    [InlineData(false)]
    [InlineData(true)]
    public async Task Route_is_default_off_and_requires_machine_policy_when_enabled(bool enabled)
    {
        var builder = WebApplication.CreateBuilder();
        await using var app = builder.Build();
        app.MapOcrConnector(enabled);
        var routes = ((IEndpointRouteBuilder)app).DataSources.SelectMany(source => source.Endpoints).ToArray();
        if (!enabled) Assert.Empty(routes);
        else
        {
            var route = Assert.Single(routes);
            Assert.Equal("/api/ocr/g5", Assert.IsType<RouteEndpoint>(route).RoutePattern.RawText);
            Assert.Equal(OcrConnectorAuthentication.Policy, Assert.Single(route.Metadata.GetOrderedMetadata<IAuthorizeData>()).Policy);
        }
    }
}
