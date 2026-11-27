using Amazon;
using Amazon.S3;
using Microsoft.Extensions.Options;
using PaperlessAcl.Abstractions;
using PaperlessAcl.Ocr.Adapters;
using PaperlessAcl.Ocr.Infrastructure;
using PaperlessAcl.Ocr.Interfaces;
using StackExchange.Redis;

namespace PaperlessAcl.Service;

/// <summary>Separately composes retained v1 mock/Streams/job-store/claim-check adapters when historical hosting is enabled.</summary>
public static class HistoricalOcrHosting
{
    /// <summary>Validates historical options and registers their explicit backends; returning null excludes historical processing/status routes.</summary>
    /// <param name="services">Existing dependency-injection collection to extend within the selected capability.</param>
    /// <param name="configuration">Host configuration read without changing deployment settings.</param>
    /// <param name="environment">Expected trust environment.</param>
    /// <returns>Validated historical options, or null when historical hosting is explicitly disabled.</returns>
    public static AclOptions? AddHistoricalOcr(this IServiceCollection services, IConfiguration configuration, IHostEnvironment environment)
    {
        if (!configuration.GetValue("Acl:Historical:Enabled", true)) return null;
        var options = configuration.GetSection(AclOptions.SectionName).Get<AclOptions>() ?? new AclOptions();
        AclConfigurationValidator.Validate(options, environment.EnvironmentName);
        services.AddSingleton<IOptions<AclOptions>>(Options.Create(options));
        IConnectionMultiplexer? redis = null;
        if (options.Transport == AclBackends.StreamsTransport || options.JobStore == AclBackends.RedisStore)
        {
            redis = ConnectionMultiplexer.Connect(options.Redis.ConnectionString);
            services.AddSingleton(redis);
        }

        IAmazonS3? s3 = null;
        if (options.ClaimCheck == AclBackends.S3ClaimCheck)
        {
            s3 = options.S3.Region is null
                ? new AmazonS3Client()
                : new AmazonS3Client(RegionEndpoint.GetBySystemName(options.S3.Region));
            services.AddSingleton(s3);
        }

        services.AddSingleton<IJobStore>(_ => options.JobStore == AclBackends.RedisStore
            ? new RedisJobStore(redis!)
            : new InMemoryJobStore());

        services.AddSingleton<IClaimCheckStore>(_ => options.ClaimCheck == AclBackends.S3ClaimCheck
            ? new S3ClaimCheckStore(s3!, options.S3.Bucket)
            : new InMemoryClaimCheckStore());

        services.AddSingleton<IOcrServiceClient>(sp => options.Transport == AclBackends.StreamsTransport
            ? new StreamsOcrServiceClient(redis!)
            : new MockOcrServiceClient(sp.GetRequiredService<IClaimCheckStore>()));

        services.AddSingleton<IOcrStatusClient, JobStoreOcrStatusClient>();
        services.AddSingleton<IOcrAclAdapter>(sp => new OcrAclAdapter(
            sp.GetRequiredService<IOcrServiceClient>(),
            sp.GetRequiredService<IJobStore>(),
            sp.GetRequiredService<IClaimCheckStore>(),
            sp.GetRequiredService<IOptions<AclOptions>>().Value.MaxRetries,
            TimeSpan.FromSeconds(sp.GetRequiredService<IOptions<AclOptions>>().Value.TimeoutSeconds),
            sp.GetRequiredService<ILogger<OcrAclAdapter>>()));

        return options;
    }
}
