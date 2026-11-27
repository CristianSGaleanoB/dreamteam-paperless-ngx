using OcrEventContracts = PaperlessAcl.Contracts.G5Contracts;
using System.Text.Json;
using System.Text.Json.Nodes;
using PaperlessAcl.Contracts;
using PaperlessAcl.Ocr.Mapping;

namespace PaperlessAcl.Tests;

public sealed class OcrMultiformatTests
{
    private static readonly string Catalog = Path.Combine(AppContext.BaseDirectory, "canonical-contracts");

    [Theory]
    [InlineData(null)]
    [InlineData("dddddddddddddddddddddddddddddddddddddddddddddddddddddddddddddddd")]
    public void RevisionTwoRequiresItsOwnEnginePinWhileOldRequestsRemainValid(string? multiformatPin)
    {
        using var vector = JsonDocument.Parse(File.ReadAllText(Path.Combine(Catalog, "vectors/g5.v5.json")));
        var contracts = new OcrEventContracts(Catalog, vector.RootElement.GetProperty("engine_digest").GetString()!, multiformatPin);
        Assert.Throws<ContractException>(() => contracts.Read(vector.RootElement.GetProperty("request").GetRawText()));
        using var old = JsonDocument.Parse(File.ReadAllText(Path.Combine(Catalog, "vectors/g5.v4.json")));
        Assert.NotEmpty(contracts.Read(old.RootElement.GetProperty("request").GetRawText()));
    }

    [Fact]
    public void RevisionTwoBindsExtractionAndDoesNotChangeRevisionOne()
    {
        using var vector = JsonDocument.Parse(File.ReadAllText(Path.Combine(Catalog, "vectors/g5.v5.json")));
        var contracts = new OcrEventContracts(Catalog, vector.RootElement.GetProperty("engine_digest").GetString()!, vector.RootElement.GetProperty("multiformat_engine_digest").GetString());
        var request = vector.RootElement.GetProperty("request").GetRawText();
        var outcome = vector.RootElement.GetProperty("completed").GetRawText();
        Assert.NotEmpty(contracts.Read(request));
        Assert.Equal("new", contracts.ValidateOutcome(request, outcome, 1,
            vector.RootElement.GetProperty("request").GetProperty("checksum").GetProperty("digest").GetString()!));
        using var old = JsonDocument.Parse(File.ReadAllText(Path.Combine(Catalog, "vectors/g5.v4.json")));
        Assert.NotEmpty(contracts.Read(old.RootElement.GetProperty("request").GetRawText()));
    }

    [Theory]
    [InlineData("source_media_type")]
    [InlineData("canonical_page_count")]
    [InlineData("date")]
    public void InvalidExtractionCannotBecomeAValidOutcome(string field)
    {
        using var vector = JsonDocument.Parse(File.ReadAllText(Path.Combine(Catalog, "vectors/g5.v5.json")));
        var contracts = new OcrEventContracts(Catalog, vector.RootElement.GetProperty("engine_digest").GetString()!, vector.RootElement.GetProperty("multiformat_engine_digest").GetString());
        var outcome = JsonNode.Parse(vector.RootElement.GetProperty("completed").GetRawText())!;
        outcome["payload"]!["extraction"]![field] = field switch
        {
            "source_media_type" => JsonValue.Create("image/png"),
            "canonical_page_count" => JsonValue.Create(4),
            _ => JsonValue.Create("invalid-date")
        };
        Assert.Throws<ContractException>(() => contracts.ValidateOutcome(
            vector.RootElement.GetProperty("request").GetRawText(), outcome.ToJsonString(), 1,
            vector.RootElement.GetProperty("request").GetProperty("checksum").GetProperty("digest").GetString()!));
    }

    [Fact]
    public void ThirdOptionsWrapperBindsResolvedExtractionSettings()
    {
        using var vector = JsonDocument.Parse(File.ReadAllText(Path.Combine(Catalog, "vectors/g5.v5.json")));
        var contracts = new OcrEventContracts(Catalog, vector.RootElement.GetProperty("engine_digest").GetString()!, vector.RootElement.GetProperty("multiformat_engine_digest").GetString());
        var snapshot = vector.RootElement.GetProperty("request").GetProperty("snapshot");
        var options = JsonNode.Parse(snapshot.GetProperty("effective_options").GetRawText())!;
        options["languages"] = "eng";
        var wrapper = new JsonObject
        {
            ["protocol"] = "paperless-ocr-options/3", ["effective_options"] = options,
            ["archive_intent"] = true,
            ["document_options"] = JsonNode.Parse(snapshot.GetProperty("document_options").GetRawText())
        };
        var result = new OcrRequestMapper(contracts).ResolveSnapshot(wrapper.ToJsonString());
        using var actual = JsonDocument.Parse(result.CanonicalJson);
        Assert.Equal(2, actual.RootElement.GetProperty("profile").GetProperty("revision").GetInt32());
        Assert.Equal("UTC", actual.RootElement.GetProperty("document_options").GetProperty("time_zone").GetString());
    }
}
