using PaperlessAcl.Abstractions;
using PaperlessAcl.Ocr.Infrastructure;
using StackExchange.Redis;

namespace PaperlessAcl.Tests.Integration;

public sealed class RedisJobStoreTests
{
    private static RedisJobStore CreateStore()
    {
        var connection = ConnectionMultiplexer.Connect(
            Environment.GetEnvironmentVariable("PAPERLESS_ACL_TEST_REDIS")!);
        return new RedisJobStore(connection);
    }

    [RequiresRedisFact]
    public async Task Lifecycle_RegisterUpdateRead()
    {
        var store = CreateStore();
        var jobId = Guid.NewGuid();
        var correlationId = Guid.NewGuid();

        Assert.True(await store.TryRegisterJobAsync(jobId, correlationId));
        Assert.False(await store.TryRegisterJobAsync(jobId, correlationId));
        Assert.False(await store.IsJobAlreadyProcessedAsync(jobId));

        await store.UpdateJobStatusAsync(jobId, JobStatus.Running);
        var record = await store.GetJobAsync(jobId);

        Assert.NotNull(record);
        Assert.Equal(JobStatus.Running, record.Status);
        Assert.Equal(correlationId, record.CorrelationId);

        await store.UpdateJobStatusAsync(jobId, JobStatus.Completed);
        Assert.True(await store.IsJobAlreadyProcessedAsync(jobId));
    }

    [RequiresRedisFact]
    public async Task UnknownJob_IsNotProcessedAndReadsNull()
    {
        var store = CreateStore();
        var jobId = Guid.NewGuid();

        Assert.False(await store.IsJobAlreadyProcessedAsync(jobId));
        Assert.Null(await store.GetJobAsync(jobId));
    }
}
