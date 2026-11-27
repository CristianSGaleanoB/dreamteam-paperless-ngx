using OcrEventContracts = PaperlessAcl.Contracts.G5Contracts;
using System.Text;
using System.Text.Json;
using System.Text.Json.Nodes;
using PaperlessAcl.Contracts;
using PaperlessAcl.Ocr.Mapping;

namespace PaperlessAcl.Tests;

public sealed class OcrRequestMapperTests
{
    private static readonly string Catalog = Path.Combine(AppContext.BaseDirectory, "canonical-contracts");
    private static readonly byte[] Input = Encoding.UTF8.GetBytes("%PDF-synthetic-contract-fixture");
    private readonly OcrEventContracts contracts;
    private readonly JsonObject request;
    private readonly OcrRequestMapper preparation;

    public OcrRequestMapperTests()
    {
        using var vectors = JsonDocument.Parse(File.ReadAllText(Path.Combine(Catalog, "vectors", "g5.v2.json")));
        contracts = new OcrEventContracts(Catalog, vectors.RootElement.GetProperty("engine_digest").GetString()!);
        request = vectors.RootElement.GetProperty("cases").EnumerateArray()
            .Where(value => value.GetProperty("operation").GetString() == "read" && value.GetProperty("valid").GetBoolean())
            .Select(value => JsonNode.Parse(value.GetProperty("raw").GetString()!)!.AsObject())
            .First(value => value["event_type"]!.GetValue<string>() == "DocumentReceived");
        preparation = new OcrRequestMapper(contracts);
    }

    private OcrRequestContext Context => new(
        request["event_id"]!.GetValue<string>(), request["request_id"]!.GetValue<string>(),
        request["correlation_id"]!.GetValue<string>(), request["target"]!["document_id"]!.GetValue<string>(),
        request["attempt_generation"]!.GetValue<long>(), request["purpose"]!.GetValue<string>());

    private void UseGeneralProfile()
    {
        using var vector = JsonDocument.Parse(File.ReadAllText(Path.Combine(Catalog, "vectors", "g5.v3.json")));
        request["snapshot"] = JsonNode.Parse(vector.RootElement.GetProperty("request").GetProperty("snapshot").GetRawText());
    }

    [Fact]
    public void CloudWrapperRequiresTrustedPolicyAndPreservesLocalWrapperMeaning()
    {
        var vector = JsonNode.Parse(File.ReadAllText(Path.Combine(Catalog, "vectors/g5.v6.json")))!;
        var pin = vector["policy_manifest_digest"]!.GetValue<string>();
        var registered = new OcrEventContracts(Catalog, vector["engine_digest"]!.GetValue<string>(),
            vector["multiformat_engine_digest"]!.GetValue<string>(), [new(new("azure-document-intelligence", 1, pin), pin)]);
        var snapshot = vector["request"]!["snapshot"]!;
        var options = snapshot["effective_options"]!.DeepClone();
        options["languages"] = "eng";
        var wrapper = new JsonObject { ["protocol"] = OcrRequestMapper.CloudOptionsProtocol,
            ["effective_options"] = options, ["archive_intent"] = true,
            ["document_options"] = snapshot["document_options"]!.DeepClone(),
            ["execution_policy"] = snapshot["execution_policy"]!.DeepClone() };
        wrapper["remote_ocr_engine"] = "azureai";
        Assert.Throws<ContractException>(() => preparation.ResolveSnapshot(wrapper.ToJsonString()));
        var cloud = new OcrRequestMapper(registered).ResolveSnapshot(wrapper.ToJsonString());
        using var parsed = JsonDocument.Parse(cloud.CanonicalJson);
        Assert.Equal(OcrEventContracts.CloudSchemaId, OcrEventContracts.SchemaForSnapshot(parsed.RootElement));
        Assert.Equal(pin, parsed.RootElement.GetProperty("engine_manifest").GetProperty("digest").GetString());
        Assert.Equal("azure-document-intelligence", parsed.RootElement.GetProperty("execution_policy").GetProperty("provider_id").GetString());
        Assert.False(parsed.RootElement.TryGetProperty("remote_ocr_engine", out _));
        wrapper["remote_ocr_engine"] = "unknown";
        Assert.Throws<ContractException>(() => new OcrRequestMapper(registered).ResolveSnapshot(wrapper.ToJsonString()));
        wrapper["remote_ocr_engine"] = "azureai";
        wrapper["remote_ocr_api_key"] = "synthetic-secret";
        Assert.Throws<ContractException>(() => new OcrRequestMapper(registered).ResolveSnapshot(wrapper.ToJsonString()));
        wrapper.Remove("remote_ocr_api_key");
        wrapper["protocol"] = OcrRequestMapper.MultiformatOptionsProtocol;
        wrapper.Remove("execution_policy");
        Assert.Throws<ContractException>(() => new OcrRequestMapper(registered).ResolveSnapshot(wrapper.ToJsonString()));
        wrapper["remote_ocr_engine"] = null;
        using var local = JsonDocument.Parse(new OcrRequestMapper(registered).ResolveSnapshot(wrapper.ToJsonString()).CanonicalJson);
        Assert.Equal(OcrEventContracts.MultiformatSchemaId, OcrEventContracts.SchemaForSnapshot(local.RootElement));
    }

    [Theory]
    [InlineData(false)]
    [InlineData(true)]
    public void GeneralDjangoSettingsAreTranslatedByAclThroughExistingOperationIdentity(bool intake)
    {
        using var vector = JsonDocument.Parse(File.ReadAllText(Path.Combine(Catalog, "vectors/g5.v3.json")));
        var supplied = JsonNode.Parse(vector.RootElement.GetProperty("request").GetProperty("snapshot")
            .GetProperty("effective_options").GetRawText())!;
        supplied["languages"] = "eng+spa";
        var transport = new JsonObject
        {
            ["protocol"] = OcrRequestMapper.GeneralOptionsProtocol,
            ["effective_options"] = supplied, ["archive_intent"] = false
        };
        var context = Context with { Purpose = "authoritative", DocumentId = intake ? "intake:" + Guid.NewGuid() : "98237" };
        var bytes = Convert.FromBase64String(vector.RootElement.GetProperty("input_content_base64").GetString()!);
        var artifact = vector.RootElement.GetProperty("request").GetProperty("payload").GetProperty("input");
        var raw = preparation.Prepare(context, transport.ToJsonString(), artifact, bytes, 120);
        using var parsed = JsonDocument.Parse(raw);
        var value = parsed.RootElement;
        Assert.Equal(OcrEventContracts.GeneralSchemaId, value.GetProperty("schema_id").GetString());
        Assert.Equal(4, value.GetProperty("event_version").GetInt32());
        Assert.Equal(intake ? "ingest" : "reprocess", value.GetProperty("operation").GetString());
        Assert.Equal(context.CorrelationId, value.GetProperty("correlation_id").GetString());
        var snapshot = value.GetProperty("snapshot");
        Assert.Equal(contracts.GeneralProfileDigest, snapshot.GetProperty("profile").GetProperty("semantic_digest").GetString());
        Assert.Equal(contracts.EngineDigest, snapshot.GetProperty("engine_manifest").GetProperty("digest").GetString());
        Assert.Equal(new[] { "eng", "spa" }, snapshot.GetProperty("effective_options").GetProperty("languages")
            .EnumerateArray().Select(language => language.GetString()).ToArray());
        Assert.False(snapshot.GetProperty("required_outputs").GetProperty("archive_intent").GetBoolean());
    }

    [Fact]
    public void GeneralDjangoSettingsCannotSupplyAnEnginePinOrArbitraryEngineArguments()
    {
        UseGeneralProfile();
        var supplied = request["snapshot"]!["effective_options"]!.DeepClone();
        supplied["languages"] = "eng+spa";
        supplied["user_args"] = new JsonObject { ["unsafe"] = true };
        var transport = new JsonObject { ["protocol"] = OcrRequestMapper.GeneralOptionsProtocol,
            ["effective_options"] = supplied, ["archive_intent"] = true };
        Assert.Throws<ContractException>(() => preparation.ResolveSnapshot(transport.ToJsonString()));
        supplied["user_args"] = null;
        transport["engine_manifest"] = new JsonObject { ["digest"] = new string('b', 64) };
        Assert.Throws<ContractException>(() => preparation.ResolveSnapshot(transport.ToJsonString()));
    }

    [Fact]
    public void GeneralPreparationMatchesTheSharedAclAndServiceContractVectorExactly()
    {
        using var vector = JsonDocument.Parse(File.ReadAllText(Path.Combine(Catalog, "vectors", "g5.v3.json")));
        var expected = vector.RootElement.GetProperty("request");
        var context = new OcrRequestContext(expected.GetProperty("event_id").GetString()!,
            expected.GetProperty("request_id").GetString()!, expected.GetProperty("correlation_id").GetString()!,
            expected.GetProperty("target").GetProperty("document_id").GetString()!,
            expected.GetProperty("attempt_generation").GetInt64(), expected.GetProperty("purpose").GetString()!);
        var actual = preparation.Prepare(context, expected.GetProperty("snapshot").GetRawText(),
            expected.GetProperty("payload").GetProperty("input"), Convert.FromBase64String(vector.RootElement.GetProperty("input_content_base64").GetString()!),
            expected.GetProperty("payload").GetProperty("deadline_seconds").GetInt32());
        Assert.Equal(contracts.Read(expected.GetRawText()), actual);
    }

    [Fact]
    public void GeneralPreparationPreservesMultilingualOptionsWithoutSyntheticMembership()
    {
        UseGeneralProfile();
        var bytes = GeneralPdfFixture.Create(pages: 2);
        request["payload"]!["input"]!["byte_length"] = bytes.Length;
        request["payload"]!["input"]!["digest"] = Convert.ToHexStringLower(System.Security.Cryptography.SHA256.HashData(bytes));
        using var value = JsonDocument.Parse(Prepare(Context with { DocumentId = "98237" }, bytes: bytes));
        Assert.Equal(OcrEventContracts.GeneralSchemaId, value.RootElement.GetProperty("schema_id").GetString());
        Assert.Equal("98237", value.RootElement.GetProperty("target").GetProperty("document_id").GetString());
        Assert.Equal(new[] { "eng", "spa" }, value.RootElement.GetProperty("snapshot").GetProperty("effective_options")
            .GetProperty("languages").EnumerateArray().Select(language => language.GetString()).ToArray());
        Assert.Equal(contracts.ReadSnapshot(request["snapshot"]!.ToJsonString()).CanonicalJson,
            JsonCanonicalization.Canonicalize(value.RootElement.GetProperty("snapshot").GetRawText()));
    }

    [Theory]
    [InlineData("not a PDF")]
    [InlineData("%PDF-1.7 truncated")]
    public void GeneralPreparationRejectsUnsupportedContentEvenWithMatchingHash(string content)
    {
        UseGeneralProfile();
        var bytes = Encoding.UTF8.GetBytes(content);
        request["payload"]!["input"]!["byte_length"] = bytes.Length;
        request["payload"]!["input"]!["digest"] = Convert.ToHexStringLower(System.Security.Cryptography.SHA256.HashData(bytes));
        Assert.Equal("INPUT_CONTENT", Assert.Throws<ContractException>(() => Prepare(bytes: bytes)).Code);
    }

    [Fact]
    public void GeneralPreparationStillRejectsIncorrectInputHash()
    {
        UseGeneralProfile();
        var bytes = GeneralPdfFixture.Create();
        request["payload"]!["input"]!["byte_length"] = bytes.Length;
        request["payload"]!["input"]!["digest"] = new string('0', 64);
        Assert.Equal("ARTIFACT_INTEGRITY", Assert.Throws<ContractException>(() => Prepare(bytes: bytes)).Code);
    }

    private string Prepare(OcrRequestContext? context = null, string? snapshot = null,
        byte[]? bytes = null, int? deadline = null)
    {
        using var artifact = JsonDocument.Parse(request["payload"]!["input"]!.ToJsonString());
        return preparation.Prepare(context ?? Context, snapshot ?? request["snapshot"]!.ToJsonString(),
            artifact.RootElement, bytes ?? Input, deadline ?? request["payload"]!["deadline_seconds"]!.GetValue<int>());
    }

    [Fact]
    public void PreparesExactFrozenRequestWithoutChangingInput()
    {
        var original = request.ToJsonString();
        Assert.Equal(contracts.Read(original), Prepare());
        Assert.Equal(original, request.ToJsonString());
    }

    [Fact]
    public void RepeatedPreparationPreservesCallerIdentityAndCanonicalBytes()
    {
        var first = Prepare();
        Assert.Equal(first, Prepare());
        using var document = JsonDocument.Parse(first);
        Assert.Equal(Context.RequestId, document.RootElement.GetProperty("request_id").GetString());
        Assert.Equal(Context.CorrelationId, document.RootElement.GetProperty("correlation_id").GetString());
        Assert.Equal(Context.EventId, document.RootElement.GetProperty("event_id").GetString());
    }

    [Theory]
    [InlineData("mode", "\"auto\"")]
    [InlineData("languages", "[\"fra\"]")]
    [InlineData("output_type", "\"pdfa\"")]
    [InlineData("deskew", "true")]
    [InlineData("user_args", "{\"force_ocr\":true}")]
    public void RejectsUnsupportedResolvedOptionsInsteadOfApplyingDefaults(string option, string raw)
    {
        var snapshot = request["snapshot"]!.DeepClone();
        snapshot["effective_options"]![option] = JsonNode.Parse(raw);
        Assert.Throws<ContractException>(() => Prepare(snapshot: snapshot.ToJsonString()));
    }

    [Fact]
    public void RejectsMissingResolvedOptionInsteadOfFillingIt()
    {
        var snapshot = request["snapshot"]!.DeepClone();
        snapshot["effective_options"]!.AsObject().Remove("rotate_threshold");
        Assert.Throws<ContractException>(() => Prepare(snapshot: snapshot.ToJsonString()));
    }

    [Theory]
    [InlineData("profile", "semantic_digest")]
    [InlineData("engine_manifest", "digest")]
    public void RejectsUnboundProfileOrEngine(string section, string field)
    {
        var snapshot = request["snapshot"]!.DeepClone();
        snapshot[section]![field] = new string('b', 64);
        Assert.Throws<ContractException>(() => Prepare(snapshot: snapshot.ToJsonString()));
    }

    [Fact]
    public void RejectsChangedStagedBytes()
    {
        Assert.Throws<ContractException>(() => Prepare(bytes: Encoding.UTF8.GetBytes("different synthetic bytes")));
    }

    [Fact]
    public void RejectsInputLengthMismatch()
    {
        request["payload"]!["input"]!["byte_length"] = Input.Length + 1;
        Assert.Throws<ContractException>(() => Prepare());
    }

    [Theory]
    [InlineData("working_archive")]
    [InlineData("text")]
    public void RejectsOutputArtifactUsedAsInput(string role)
    {
        request["payload"]!["input"]!["role"] = role;
        Assert.Throws<ContractException>(() => Prepare());
    }

    [Fact]
    public void RejectsWrongInputMediaType()
    {
        request["payload"]!["input"]!["media_type"] = "text/plain";
        Assert.Throws<ContractException>(() => Prepare());
    }

    [Fact]
    public void RejectsEmptyInput()
    {
        Assert.Throws<ContractException>(() => Prepare(bytes: []));
    }

    [Theory]
    [InlineData("event")]
    [InlineData("request")]
    [InlineData("correlation")]
    [InlineData("document")]
    [InlineData("purpose")]
    [InlineData("generation")]
    public void RejectsInvalidExplicitIdentity(string field)
    {
        var context = field switch
        {
            "event" => Context with { EventId = "invalid" },
            "request" => Context with { RequestId = "invalid" },
            "correlation" => Context with { CorrelationId = "invalid" },
            "document" => Context with { DocumentId = "" },
            "purpose" => Context with { Purpose = "intake" },
            _ => Context with { AttemptGeneration = 0 }
        };
        Assert.Throws<ContractException>(() => Prepare(context));
    }

    [Theory]
    [InlineData(0)]
    [InlineData(3601)]
    public void RejectsDeadlineOutsideFrozenContract(int seconds)
    {
        Assert.Throws<ContractException>(() => Prepare(deadline: seconds));
    }

    [Theory]
    [InlineData(1)]
    [InlineData(3600)]
    public void AcceptsContractDeadlineBoundaries(int seconds)
    {
        using var value = JsonDocument.Parse(Prepare(deadline: seconds));
        Assert.Equal(seconds, value.RootElement.GetProperty("payload").GetProperty("deadline_seconds").GetInt32());
    }
}
