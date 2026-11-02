using Amazon;
using Amazon.S3;
using PaperlessAcl.EchoWorker;
using PaperlessAcl.Ocr.Infrastructure;
using StackExchange.Redis;

var builder = Host.CreateApplicationBuilder(args);

var redisConnection = builder.Configuration["Acl:Redis:ConnectionString"] ?? "localhost:6379";
var bucket = builder.Configuration["Acl:S3:Bucket"]
    ?? throw new InvalidOperationException("Falta Acl:S3:Bucket.");
var region = builder.Configuration["Acl:S3:Region"];
var delayMs = int.TryParse(builder.Configuration["EchoWorker:DelayMs"], out var parsed) ? parsed : 0;

builder.Services.AddSingleton<IConnectionMultiplexer>(_ => ConnectionMultiplexer.Connect(redisConnection));
builder.Services.AddSingleton<IAmazonS3>(_ => region is null
    ? new AmazonS3Client()
    : new AmazonS3Client(RegionEndpoint.GetBySystemName(region)));
builder.Services.AddSingleton<IClaimCheckStore>(sp =>
    new S3ClaimCheckStore(sp.GetRequiredService<IAmazonS3>(), bucket));
builder.Services.AddHostedService(sp => new EchoWorkerService(
    sp.GetRequiredService<IConnectionMultiplexer>(),
    sp.GetRequiredService<IClaimCheckStore>(),
    sp.GetRequiredService<ILogger<EchoWorkerService>>(),
    delayMs));

var host = builder.Build();
host.Run();
