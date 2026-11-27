using Microsoft.Extensions.Options;
using PaperlessAcl.Ocr.Adapters;
using PaperlessAcl.Ocr.Infrastructure;
using PaperlessAcl.Service;
using PaperlessAcl.Service.Endpoints;

var builder = WebApplication.CreateBuilder(args);

var options = builder.Services.AddHistoricalOcr(builder.Configuration, builder.Environment);
var g5Enabled = builder.Services.AddG5ConnectorAuthentication(builder.Configuration);
var searchAuthenticationEnabled = builder.Services.AddSearchConnectorAuthentication(builder.Configuration);
var searchGatewayEnabled = builder.Services.AddSearchGateway(builder.Configuration, searchAuthenticationEnabled);
if (g5Enabled) builder.Services.AddG5Runtime(builder.Configuration);
var comparisonEnabled = builder.Services.AddG5Comparison(builder.Configuration, g5Enabled);
var reprocessEnabled = builder.Services.AddG5Reprocess(builder.Configuration, g5Enabled);
var intakeEnabled = builder.Services.AddG4Intake(builder.Configuration, g5Enabled);

var app = builder.Build();
app.Services.GetService<IStartupValidator>()?.Validate();
if (g5Enabled)
{
    _ = app.Services.GetRequiredService<PaperlessAcl.Ocr.Infrastructure.G5.G5Connector>();
}
if (g5Enabled || searchAuthenticationEnabled)
{
    app.UseAuthentication();
    app.UseAuthorization();
}
app.MapG5Connector(g5Enabled);
app.MapG5Comparison(comparisonEnabled);
app.MapG5Reprocess(reprocessEnabled);
app.MapG4Intake(intakeEnabled);
app.MapSearchGateway(searchGatewayEnabled);

if (options is not null)
    app.Logger.LogInformation(
        "ACL started: Transport={Transport} JobStore={JobStore} ClaimCheck={ClaimCheck}",
        options.Transport, options.JobStore, options.ClaimCheck);
else
    app.Logger.LogInformation("ACL started with historical adapters and routes excluded.");

if (options?.ClaimCheck == AclBackends.S3ClaimCheck)
{
    var store = (S3ClaimCheckStore)app.Services.GetRequiredService<IClaimCheckStore>();
    await store.EnsureBucketExistsAsync(options.S3.Region ?? "us-east-1");
}

app.MapOcrEndpoints(options is not null);

app.Run();
