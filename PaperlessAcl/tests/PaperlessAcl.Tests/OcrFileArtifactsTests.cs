using OcrEventContracts = PaperlessAcl.Contracts.G5Contracts;
using System.Security.Cryptography;
using System.Text.Json;
using System.Text.Json.Nodes;
using Microsoft.Extensions.Options;
using PaperlessAcl.Contracts;
using PaperlessAcl.Ocr.Infrastructure.Events;
using PaperlessAcl.Ocr.Mapping;
using PaperlessAcl.Service;

namespace PaperlessAcl.Tests;

public sealed class OcrFileArtifactsTests : IDisposable
{
    private readonly string root = Directory.CreateTempSubdirectory("g5-artifact-tests-").FullName;
    private readonly string requestId = Guid.NewGuid().ToString();
    private readonly string artifactId = Guid.NewGuid().ToString();
    private static readonly byte[] Content = "%PDF-1.7 synthetic reader fixture"u8.ToArray();
    private string Blob => Path.Combine(root, "ocr", requestId, "processing_input", artifactId);
    private string Control => Path.Combine(root, "ocr-control", requestId);

    private OcrIntent Intent() => new(new OcrRequestContext(Guid.NewGuid().ToString(), requestId,
        Guid.NewGuid().ToString(), "1", 1, "compare"), "{}", JsonSerializer.SerializeToElement(new
        {
            artifact_id = artifactId, role = "processing_input", media_type = "application/pdf",
            byte_length = Content.Length, digest = Convert.ToHexStringLower(SHA256.HashData(Content))
        }), 120, DateTimeOffset.UtcNow.AddMinutes(2));

    public OcrFileArtifactsTests()
    {
        Directory.CreateDirectory(Path.GetDirectoryName(Blob)!);
        Directory.CreateDirectory(Path.Combine(Control, "holds"));
        File.WriteAllBytes(Blob, Content);
        File.WriteAllText(Path.Combine(Control, "holds", "acl-obligation.json"),
            "{\"role\":\"acl_obligation\",\"released\":false}");
    }

    private OcrFileArtifacts Reader() => new(Options.Create(new OcrConnectorOptions { ArtifactRoot = root }),
        new OcrEventContracts(Path.Combine(AppContext.BaseDirectory, "canonical-contracts"), new string('a', 64)));

    private OcrIntent GeneralIntent(byte[] content)
    {
        using var vector = JsonDocument.Parse(File.ReadAllText(Path.Combine(AppContext.BaseDirectory, "canonical-contracts/vectors/g5.v3.json")));
        return Intent() with
        {
            Snapshot = vector.RootElement.GetProperty("request").GetProperty("snapshot").GetRawText(),
            Input = JsonSerializer.SerializeToElement(new
            {
                artifact_id = artifactId, role = "processing_input", media_type = "application/pdf",
                byte_length = content.Length, digest = Convert.ToHexStringLower(SHA256.HashData(content))
            })
        };
    }

    private OcrFileArtifacts GeneralReader(int maximum) => new(Options.Create(new OcrConnectorOptions
        { ArtifactRoot = root, MaximumInputBytes = maximum }),
        new OcrEventContracts(Path.Combine(AppContext.BaseDirectory, "canonical-contracts"), new string('a', 64)));

    [Fact]
    public async Task DocumentJpegUsesItsVersionedDescriptorAndRetainsHeldInputIntegrity()
    {
        using var vector = JsonDocument.Parse(File.ReadAllText(Path.Combine(AppContext.BaseDirectory, "canonical-contracts/vectors/g5.v4.json")));
        var bytes = Convert.FromBase64String(vector.RootElement.GetProperty("input_content_base64").GetString()!);
        File.WriteAllBytes(Blob, bytes);
        var input = JsonNode.Parse(vector.RootElement.GetProperty("request").GetProperty("payload").GetProperty("input").GetRawText())!;
        input["artifact_id"] = artifactId;
        var intent = Intent() with
        {
            Snapshot = vector.RootElement.GetProperty("request").GetProperty("snapshot").GetRawText(),
            Input = JsonSerializer.SerializeToElement(input)
        };
        Assert.Equal(bytes, await GeneralReader(bytes.Length).ReadInputAsync(intent, default));
        bytes[10] ^= 1;
        File.WriteAllBytes(Blob, bytes);
        Assert.Equal("ARTIFACT_INTEGRITY", (await Assert.ThrowsAsync<ContractException>(() =>
            GeneralReader(bytes.Length).ReadInputAsync(intent, default))).Code);
    }

    [Fact]
    public async Task GeneralInputLargerThanDemoLimitUsesConfiguredBudgetAndRetainsIntegrity()
    {
        var bytes = GeneralPdfFixture.Create(paddingBytes: 10 * 1024 * 1024);
        File.WriteAllBytes(Blob, bytes);
        var intent = GeneralIntent(bytes);
        Assert.Equal(bytes, await GeneralReader(bytes.Length).ReadInputAsync(intent, default));
        Assert.Equal("ARTIFACT_SIZE", (await Assert.ThrowsAsync<ContractException>(() =>
            GeneralReader(bytes.Length - 1).ReadInputAsync(intent, default))).Code);
        Assert.Equal("ARTIFACT_SIZE", (await Assert.ThrowsAsync<ContractException>(() =>
            GeneralReader(bytes.Length).ReadInputAsync(intent with { Snapshot = "{}" }, default))).Code);
    }

    [Theory]
    [InlineData("hash", "ARTIFACT_INTEGRITY")]
    [InlineData("media", "SCHEMA_INVALID")]
    [InlineData("content", "INPUT_CONTENT")]
    [InlineData("hold", "HOLD_REQUIRED")]
    [InlineData("closed", "NAMESPACE_CLOSED")]
    [InlineData("link", "ARTIFACT_LINK")]
    public async Task GeneralAdmissionPreservesIntegrityNamespaceAndOwnershipChecks(string change, string expected)
    {
        var bytes = change == "content" ? "not a PDF"u8.ToArray() : "%PDF-1.7\n%%EOF\n"u8.ToArray();
        File.WriteAllBytes(Blob, bytes);
        var intent = GeneralIntent(bytes);
        if (change is "hash" or "media")
        {
            var input = JsonNode.Parse(intent.Input.GetRawText())!;
            input[change == "hash" ? "digest" : "media_type"] = change == "hash" ? new string('0', 64) : "image/png";
            intent = intent with { Input = JsonSerializer.SerializeToElement(input) };
        }
        if (change == "hold") File.WriteAllText(Path.Combine(Control, "holds", "acl-obligation.json"),
            "{\"role\":\"acl_obligation\",\"released\":true}");
        if (change == "closed") File.WriteAllText(Path.Combine(Control, "closed"), "");
        if (change == "link")
        {
            File.Move(Blob, Blob + ".original");
            File.CreateSymbolicLink(Blob, Blob + ".original");
        }
        Assert.Equal(expected, (await Assert.ThrowsAsync<ContractException>(() =>
            GeneralReader(1024).ReadInputAsync(intent, default))).Code);
    }

    [Fact]
    public async Task Checked_input_requires_the_live_monolith_obligation()
    {
        Assert.Equal(Content, await Reader().ReadInputAsync(Intent(), default));
        File.WriteAllText(Path.Combine(Control, "holds", "acl-obligation.json"),
            "{\"role\":\"acl_obligation\",\"released\":true}");
        Assert.Equal("HOLD_REQUIRED", (await Assert.ThrowsAsync<ContractException>(() => Reader().ReadInputAsync(Intent(), default))).Code);
    }

    [Theory]
    [InlineData("closed", "NAMESPACE_CLOSED")]
    [InlineData("size", "ARTIFACT_INTEGRITY")]
    [InlineData("digest", "ARTIFACT_INTEGRITY")]
    [InlineData("missing", "ARTIFACT_MISSING")]
    [InlineData("link", "ARTIFACT_LINK")]
    public async Task Unsafe_blob_is_rejected_before_preparation(string change, string expected)
    {
        if (change == "closed") File.WriteAllText(Path.Combine(Control, "closed"), "");
        if (change == "size") File.WriteAllText(Blob, "short");
        if (change == "digest") File.WriteAllBytes(Blob, Enumerable.Repeat((byte)'x', Content.Length).ToArray());
        if (change == "missing") File.Delete(Blob);
        if (change == "link")
        {
            File.Move(Blob, Blob + ".original");
            File.CreateSymbolicLink(Blob, Blob + ".original");
        }
        Assert.Equal(expected, (await Assert.ThrowsAsync<ContractException>(() => Reader().ReadInputAsync(Intent(), default))).Code);
    }

    public void Dispose() => Directory.Delete(root, recursive: true);
}
