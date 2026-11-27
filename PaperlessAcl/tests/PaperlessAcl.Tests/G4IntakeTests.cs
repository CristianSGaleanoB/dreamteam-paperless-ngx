using OcrEventContracts = PaperlessAcl.Contracts.G5Contracts;
using System.Text;
using System.Text.Json;
using System.Text.Json.Nodes;
using PaperlessAcl.Contracts;
using PaperlessAcl.Ocr.Mapping;

namespace PaperlessAcl.Tests;

public sealed class G4IntakeTests
{
    private static readonly string Catalog = Path.Combine(AppContext.BaseDirectory, "canonical-contracts");

    [Fact]
    public void PreparesProvisionalIdentityWithoutInventingCanonicalDocument()
    {
        var (contracts, body) = Prepare();
        using var parsed = JsonDocument.Parse(body);
        Assert.Equal("ingest", parsed.RootElement.GetProperty("operation").GetString());
        Assert.Equal("urn:sd6:ocr:g4:v1", parsed.RootElement.GetProperty("schema_id").GetString());
        Assert.Equal("1", parsed.RootElement.GetProperty("target").GetProperty("document_version").GetString());
        Assert.StartsWith("intake:", parsed.RootElement.GetProperty("target").GetProperty("document_id").GetString());
        Assert.Equal(body, contracts.Read(body));
    }

    [Theory]
    [InlineData("operation", "version")]
    [InlineData("purpose", "compare")]
    [InlineData("schema_id", "urn:sd6:ocr:g5:v2")]
    [InlineData("document_id", "42")]
    [InlineData("document_id", "intake:invalid")]
    [InlineData("document_version", "2")]
    [InlineData("profile", "raster-pdf-force-eng")]
    [InlineData("options_digest", "aaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaa")]
    public void RejectsUnapprovedOperationOrIdentityAndCrossProfileSubstitution(string field, string value)
    {
        var (contracts, body) = Prepare();
        var request = JsonNode.Parse(body)!;
        if (field is "document_id" or "document_version") request["target"]![field] = value;
        else if (field == "profile") request["snapshot"]!["profile"]!["id"] = value;
        else request[field] = value;
        Assert.Throws<ContractException>(() => contracts.Read(request.ToJsonString()));
    }

    [Theory]
    [InlineData("{}")]
    [InlineData("[]")]
    [InlineData("null")]
    public void MalformedEnvelopeAndSnapshotKeepContractFailureSemantics(string raw)
    {
        var (contracts, _) = Prepare();
        Assert.Throws<ContractException>(() => contracts.Read(raw));
        Assert.Throws<ContractException>(() => contracts.ReadSnapshot(raw));
    }

    private static (OcrEventContracts Contracts, string Body) Prepare()
    {
        using var vectors = JsonDocument.Parse(File.ReadAllText(Path.Combine(Catalog, "vectors", "g5.v2.json")));
        var request = vectors.RootElement.GetProperty("cases").EnumerateArray()
            .Where(v => v.GetProperty("operation").GetString() == "read" && v.GetProperty("valid").GetBoolean())
            .Select(v => JsonNode.Parse(v.GetProperty("raw").GetString()!)!)
            .First(v => v["event_type"]!.GetValue<string>() == "DocumentReceived");
        var contracts = new OcrEventContracts(Catalog, vectors.RootElement.GetProperty("engine_digest").GetString()!);
        var snapshot = request["snapshot"]!.DeepClone();
        snapshot["profile"]!["id"] = "raster-pdf-force-eng-ingest";
        snapshot["profile"]!["semantic_digest"] = JsonCanonicalization.Digest(File.ReadAllText(
            Path.Combine(Catalog, "profiles", "raster-pdf-force-eng-ingest.v1.json")));
        var context = new OcrRequestContext(Guid.NewGuid().ToString(), Guid.NewGuid().ToString(),
            Guid.NewGuid().ToString(), "intake:" + Guid.NewGuid(), 1, "authoritative");
        var bytes = Encoding.UTF8.GetBytes("%PDF-synthetic-contract-fixture");
        var body = new OcrRequestMapper(contracts).Prepare(context, snapshot.ToJsonString(),
            JsonSerializer.SerializeToElement(request["payload"]!["input"]), bytes, 120);
        return (contracts, body);
    }
}
