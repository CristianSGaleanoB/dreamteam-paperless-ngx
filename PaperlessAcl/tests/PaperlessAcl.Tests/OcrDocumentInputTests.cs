using OcrEventContracts = PaperlessAcl.Contracts.G5Contracts;
using System.Security.Cryptography;
using System.Text.Json;
using System.Text.Json.Nodes;
using PaperlessAcl.Contracts;
using PaperlessAcl.Ocr.Mapping;

namespace PaperlessAcl.Tests;

public sealed class OcrDocumentInputTests
{
    private static readonly string Catalog = Path.Combine(AppContext.BaseDirectory, "canonical-contracts");

    private static (OcrEventContracts Contracts, JsonObject Request, byte[] Input) Fixture()
    {
        using var vector = JsonDocument.Parse(File.ReadAllText(Path.Combine(Catalog, "vectors/g5.v4.json")));
        return (new(Catalog, vector.RootElement.GetProperty("engine_digest").GetString()!),
            JsonNode.Parse(vector.RootElement.GetProperty("request").GetRawText())!.AsObject(),
            Convert.FromBase64String(vector.RootElement.GetProperty("input_content_base64").GetString()!));
    }

    [Fact]
    public void JpegRequestPreservesOriginalMediaIdentityAndCanonicalVector()
    {
        var (contracts, request, input) = Fixture();
        using var parsed = JsonDocument.Parse(request.ToJsonString());
        var root = parsed.RootElement;
        var context = new OcrRequestContext(root.GetProperty("event_id").GetString()!, root.GetProperty("request_id").GetString()!,
            root.GetProperty("correlation_id").GetString()!, root.GetProperty("target").GetProperty("document_id").GetString()!,
            root.GetProperty("attempt_generation").GetInt64(), root.GetProperty("purpose").GetString()!);
        var actual = new OcrRequestMapper(contracts).Prepare(context, root.GetProperty("snapshot").GetRawText(),
            root.GetProperty("payload").GetProperty("input"), input, root.GetProperty("payload").GetProperty("deadline_seconds").GetInt32());
        Assert.Equal(contracts.Read(request.ToJsonString()), actual);
        Assert.Equal(Convert.ToHexStringLower(SHA256.HashData(input)), request["checksum"]!["digest"]!.GetValue<string>());
    }

    [Theory]
    [InlineData(false)]
    [InlineData(true)]
    public void DocumentOptionsProtocolUsesCsharpProfileTranslationForBothExistingOperations(bool intake)
    {
        var (contracts, request, input) = Fixture();
        var options = request["snapshot"]!["effective_options"]!.DeepClone();
        options["languages"] = "eng";
        var supplied = new JsonObject
        {
            ["protocol"] = "paperless-ocr-options/2",
            ["effective_options"] = options,
            ["archive_intent"] = true
        };
        using var parsed = JsonDocument.Parse(request.ToJsonString());
        var root = parsed.RootElement;
        var context = new OcrRequestContext(root.GetProperty("event_id").GetString()!, root.GetProperty("request_id").GetString()!,
            root.GetProperty("correlation_id").GetString()!, intake ? "intake:" + Guid.NewGuid() : "98237", 1, "authoritative");
        var actual = new OcrRequestMapper(contracts).Prepare(context, supplied.ToJsonString(),
            root.GetProperty("payload").GetProperty("input"), input, 120);
        using var prepared = JsonDocument.Parse(actual);
        Assert.Equal(OcrEventContracts.DocumentSchemaId, prepared.RootElement.GetProperty("schema_id").GetString());
        Assert.Equal(5, prepared.RootElement.GetProperty("event_version").GetInt32());
        Assert.Equal(intake ? "ingest" : "reprocess", prepared.RootElement.GetProperty("operation").GetString());
        Assert.Equal("image/jpeg", prepared.RootElement.GetProperty("payload").GetProperty("input").GetProperty("media_type").GetString());
    }

    [Fact]
    public void UnknownOptionsProtocolIsAControlledContractRejection()
    {
        var (contracts, _, _) = Fixture();
        Assert.Throws<ContractException>(() => new OcrRequestMapper(contracts).ResolveSnapshot(
            "{\"protocol\":\"paperless-ocr-options/unknown\",\"effective_options\":{},\"archive_intent\":true}"));
    }

    [Theory]
    [InlineData("media")]
    [InlineData("profile")]
    [InlineData("checksum")]
    public void NewRequestsStillRejectUnsupportedOrUnboundInput(string change)
    {
        var (contracts, request, _) = Fixture();
        switch (change)
        {
            case "media": request["payload"]!["input"]!["media_type"] = "image/png"; break;
            case "profile": request["snapshot"]!["profile"]!["id"] = "general-pdf"; break;
            case "checksum": request["checksum"]!["digest"] = new string('b', 64); break;
        }
        Assert.Throws<ContractException>(() => contracts.Read(request.ToJsonString()));
    }

    [Fact]
    public void ExistingGeneralPdfVectorRemainsInterpretableAndCannotAdmitJpeg()
    {
        var (contracts, _, _) = Fixture();
        using var vector = JsonDocument.Parse(File.ReadAllText(Path.Combine(Catalog, "vectors/g5.v3.json")));
        var request = JsonNode.Parse(vector.RootElement.GetProperty("request").GetRawText())!;
        Assert.NotEmpty(contracts.Read(request.ToJsonString()));
        request["payload"]!["input"]!["media_type"] = "image/jpeg";
        Assert.Throws<ContractException>(() => contracts.Read(request.ToJsonString()));
    }
}
