using System.Text;
using Amazon;
using Amazon.S3;
using PaperlessAcl.Ocr.Infrastructure;

namespace PaperlessAcl.Tests.Integration;

public sealed class S3ClaimCheckStoreTests
{
    private static (S3ClaimCheckStore Store, string Prefix) CreateStore()
    {
        var bucket = Environment.GetEnvironmentVariable("PAPERLESS_ACL_TEST_S3_BUCKET")!;
        var region = Environment.GetEnvironmentVariable("AWS_REGION") ?? "us-east-1";
        var s3 = new AmazonS3Client(RegionEndpoint.GetBySystemName(region));
        return (new S3ClaimCheckStore(s3, bucket), $"test/{Guid.NewGuid():N}/");
    }

    [RequiresS3Fact]
    public async Task Roundtrip_PutGetDelete()
    {
        var (store, prefix) = CreateStore();
        var key = prefix + "input/doc.pdf";
        using var input = new MemoryStream(Encoding.UTF8.GetBytes("test-bytes"));

        await store.PutAsync(key, input, "application/pdf");
        await using var fetched = await store.GetAsync(key);

        Assert.NotNull(fetched);
        using var buffer = new MemoryStream();
        await fetched.CopyToAsync(buffer);
        Assert.Equal("test-bytes", Encoding.UTF8.GetString(buffer.ToArray()));

        await store.DeleteAsync(key);
        Assert.Null(await store.GetAsync(key));
    }

    [RequiresS3Fact]
    public async Task Get_MissingKey_ReturnsNull()
    {
        var (store, prefix) = CreateStore();

        Assert.Null(await store.GetAsync(prefix + "no-existe.pdf"));
    }
}
