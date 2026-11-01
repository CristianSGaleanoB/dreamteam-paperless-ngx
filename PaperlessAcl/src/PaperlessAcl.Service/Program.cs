using Amazon;
using Amazon.S3;
using Microsoft.Extensions.Options;
using PaperlessAcl.Abstractions;
using PaperlessAcl.Ocr.Adapters;
using PaperlessAcl.Ocr.Infrastructure;
using PaperlessAcl.Ocr.Interfaces;
using PaperlessAcl.Service;
using PaperlessAcl.Service.Endpoints;
using StackExchange.Redis;

var builder = WebApplication.CreateBuilder(args);

builder.Services.Configure<AclOptions>(builder.Configuration.GetSection("Acl"));
var options = builder.Configuration.GetSection("Acl").Get<AclOptions>() ?? new AclOptions();

IConnectionMultiplexer? redis = null;
if (options.Transport == "Streams" || options.JobStore == "Redis")
{
    redis = ConnectionMultiplexer.Connect(options.Redis.ConnectionString);
    builder.Services.AddSingleton(redis);
}

IAmazonS3? s3 = null;
if (options.ClaimCheck == "S3")
{
    s3 = options.S3.Region is null
        ? new AmazonS3Client()
        : new AmazonS3Client(RegionEndpoint.GetBySystemName(options.S3.Region));
    builder.Services.AddSingleton(s3);
}

builder.Services.AddSingleton<IJobStore>(_ => options.JobStore == "Redis"
    ? new RedisJobStore(redis!)
    : new InMemoryJobStore());

builder.Services.AddSingleton<IClaimCheckStore>(_ => options.ClaimCheck == "S3"
    ? new S3ClaimCheckStore(s3!, options.S3.Bucket)
    : new InMemoryClaimCheckStore());

builder.Services.AddSingleton<IOcrServiceClient>(sp => options.Transport == "Streams"
    ? new StreamsOcrServiceClient(redis!)
    : new MockOcrServiceClient(sp.GetRequiredService<IClaimCheckStore>()));

builder.Services.AddSingleton<IOcrStatusClient, JobStoreOcrStatusClient>();
builder.Services.AddSingleton<IOcrAclAdapter>(sp => new OcrAclAdapter(
    sp.GetRequiredService<IOcrServiceClient>(),
    sp.GetRequiredService<IJobStore>(),
    sp.GetRequiredService<IClaimCheckStore>(),
    sp.GetRequiredService<IOptions<AclOptions>>().Value.MaxRetries,
    TimeSpan.FromSeconds(sp.GetRequiredService<IOptions<AclOptions>>().Value.TimeoutSeconds),
    sp.GetRequiredService<ILogger<OcrAclAdapter>>()));

var app = builder.Build();

app.Logger.LogInformation(
    "ACL started: Transport={Transport} JobStore={JobStore} ClaimCheck={ClaimCheck}",
    options.Transport, options.JobStore, options.ClaimCheck);

if (options.ClaimCheck == "S3")
{
    var store = (S3ClaimCheckStore)app.Services.GetRequiredService<IClaimCheckStore>();
    await store.EnsureBucketExistsAsync(options.S3.Region ?? "us-east-1");
}

app.MapOcrEndpoints();

app.Run();
