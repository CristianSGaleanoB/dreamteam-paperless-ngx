using OcrEventContracts = PaperlessAcl.Contracts.G5Contracts;
using System.Security.Cryptography;
using System.Text;
using System.Text.Json;
using System.Text.Json.Nodes;
using PaperlessAcl.Contracts;

var directory = args[0];
using var ocrVectors = JsonDocument.Parse(File.ReadAllText(Path.Combine(directory, "vectors/g5.v2.json")));
var contracts = new OcrEventContracts(directory, ocrVectors.RootElement.GetProperty("engine_digest").GetString()!);
using var jcs = JsonDocument.Parse(File.ReadAllText(Path.Combine(directory, "vectors/jcs.v1.json")));
var results = new List<Dictionary<string, object>>();
var checks = 0;
foreach (var value in jcs.RootElement.GetProperty("cases").EnumerateArray())
{
    var result = new Dictionary<string, object> { ["id"] = value.GetProperty("id").GetString()!, ["accepted"] = false };
    try
    {
        var canonical = value.TryGetProperty("binary64", out var bits)
            ? JsonCanonicalization.Number(BitConverter.Int64BitsToDouble(unchecked((long)Convert.ToUInt64(bits.GetString(), 16))))
            : JsonCanonicalization.Canonicalize(value.GetProperty("raw").GetString()!);
        result["canonical"] = canonical;
        result["digest"] = Convert.ToHexStringLower(SHA256.HashData(Encoding.UTF8.GetBytes(canonical)));
        result["accepted"] = true;
        if (canonical != value.GetProperty("canonical").GetString() ||
            (string)result["digest"] != value.GetProperty("digest").GetString())
            throw new InvalidOperationException("JCS vector: " + result["id"]);
    }
    catch (ContractException) { }
    if ((bool)result["accepted"] != value.GetProperty("valid").GetBoolean())
        throw new InvalidOperationException("JCS acceptance: " + result["id"]);
    results.Add(result);
    checks++;
}
foreach (var value in ocrVectors.RootElement.GetProperty("cases").EnumerateArray())
{
    var result = new Dictionary<string, object> { ["id"] = value.GetProperty("id").GetString()!, ["accepted"] = false };
    try
    {
        switch (value.GetProperty("operation").GetString())
        {
            case "read": result["canonical"] = contracts.Read(value.GetProperty("raw").GetString()!); break;
            case "binding":
                result["disposition"] = contracts.ValidateOutcome(value.GetProperty("request").GetString()!,
                    value.GetProperty("outcome").GetString()!, value.GetProperty("current_generation").GetInt64(),
                    value.GetProperty("current_input_digest").GetString()!,
                    value.TryGetProperty("prior_outcome", out var prior) ? prior.GetString() : null);
                break;
            case "artifact":
                contracts.VerifyArtifact(value.GetProperty("artifact"), Convert.FromBase64String(value.GetProperty("content_base64").GetString()!));
                break;
            default: throw new InvalidOperationException("Unknown test operation");
        }
        result["accepted"] = true;
    }
    catch (ContractException)
    { result.Remove("canonical"); result.Remove("disposition"); }
    if ((bool)result["accepted"] != value.GetProperty("valid").GetBoolean())
        throw new InvalidOperationException("G5 acceptance: " + result["id"]);
    results.Add(result);
    checks++;
}
File.WriteAllText("/tmp/i2-dotnet-results.json", JsonSerializer.Serialize(results));

// Existing v1 vectors and roundtrip file; no synthetic processing or digest changes.
using var old = JsonDocument.Parse(File.ReadAllText(Path.Combine(directory, "vectors/events.v1.json")));
var oldContracts = new EventContracts(directory);
var roundtrips = new JsonArray();
var oldChecks = 0;
foreach (var value in old.RootElement.EnumerateArray())
{
    OcrEvent? parsed = null;
    try { parsed = oldContracts.Read(value.GetProperty("instance").GetRawText()); }
    catch (ContractException) { }
    if ((parsed is not null) != value.GetProperty("valid").GetBoolean())
        throw new InvalidOperationException("v1 regression: " + value.GetProperty("id").GetString());
    if (parsed is not null) roundtrips.Add(new JsonObject
    { ["id"] = value.GetProperty("id").GetString(), ["instance"] = JsonNode.Parse(oldContracts.Write(parsed)) });
    oldChecks++;
}
File.WriteAllText("/tmp/f048-roundtrips.json", roundtrips.ToJsonString());
Console.WriteLine($"I2 .NET: {checks} cases passed; F048 v1: {oldChecks} cases passed");
