using Microsoft.Extensions.Options;
using PaperlessAcl.Ocr.Adapters;
using PaperlessAcl.Ocr.Infrastructure;
using PaperlessAcl.Service;
using PaperlessAcl.Service.Endpoints;

var builder = WebApplication.CreateBuilder(args);

// Historical v1 adapters have a separate gate. Active G5 routes use Django-owned stable
// intent/receipt identity and the signed event connector rather than the old request/wait path.
var options = builder.Services.AddHistoricalOcr(builder.Configuration, builder.Environment);
var processingEnabled = builder.Services.AddOcrConnectorAuthentication(builder.Configuration);
var searchAuthenticationEnabled = builder.Services.AddSearchConnectorAuthentication(builder.Configuration);
var searchGatewayEnabled = builder.Services.AddSearchGateway(builder.Configuration, searchAuthenticationEnabled);
if (processingEnabled) builder.Services.AddOcrConnector(builder.Configuration);
var azureAdministration = processingEnabled && builder.Configuration.GetValue<bool>("Acl:AzureAdministration:Enabled");
if (azureAdministration) AzureConfigurationClient.Register(builder.Services, builder.Configuration);
var comparisonEnabled = builder.Services.AddOcrComparison(builder.Configuration, processingEnabled);
var reprocessEnabled = builder.Services.AddOcrReprocessing(builder.Configuration, processingEnabled);
var intakeEnabled = builder.Services.AddG4Intake(builder.Configuration, processingEnabled);

// Validate enabled capabilities before serving machine-authenticated connector operations.
// Django retains document authorization, durable receipt authority and canonical continuation.
var app = builder.Build();
app.Services.GetService<IStartupValidator>()?.Validate();
if (processingEnabled)
{
  _ = app.Services.GetRequiredService<PaperlessAcl.Ocr.Infrastructure.Events.OcrEventConnector>();
}
// Correlation scope and request summary wrap everything below, authentication failures included.
app.UseCorrelationLogging();
if (processingEnabled || searchAuthenticationEnabled)
{
  app.UseAuthentication();
  app.UseAuthorization();
}
// These routes map intent, exchange events and materialize committed receipts. They do not
// execute OCR or write canonical document rows; OCR Service receives work only through events.
app.MapOcrConnector(processingEnabled);
app.MapOcrComparison(comparisonEnabled);
app.MapOcrReprocessing(reprocessEnabled);
app.MapG4Intake(intakeEnabled);
if (azureAdministration) AzureConfigurationClient.Map(app);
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
