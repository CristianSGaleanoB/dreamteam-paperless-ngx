using System.Text.Json;
using Microsoft.Extensions.Options;
using PaperlessAcl.Contracts;
using PaperlessAcl.Ocr.Infrastructure.G5;
using PaperlessAcl.Ocr.Comparison;
using PaperlessAcl.Ocr.Mapping;

namespace PaperlessAcl.Service;

/// <summary>Read-only I4 access under the monolith's durable obligation hold.
/// Receipt-only operation neither releases that obligation nor applies or deletes outputs.</summary>
public sealed class G5FileArtifacts(IOptions<G5RuntimeOptions> settings, G5Contracts contracts) : IG5ConnectorArtifacts, IComparisonArtifacts, IG5MaterializationArtifacts
{
    public Task<byte[]> ReadAsync(G5Intent intent, JsonElement descriptor, string role, CancellationToken ct)
        => Read(intent, descriptor, role, ct);

    public Task<byte[]> ReadInputAsync(G5Intent intent, CancellationToken ct) => Read(intent, intent.Input, "processing_input", ct);

    public async Task ValidateOutcomeAsync(G5Intent intent, string outcome, CancellationToken ct)
    {
        using var parsed = JsonDocument.Parse(outcome);
        var e = parsed.RootElement;
        if (e.GetProperty("event_type").GetString() == "OcrFailed") return;
        var payload = e.GetProperty("payload");
        var text = payload.GetProperty("text");
        if (text.GetProperty("representation").GetString() == "artifact")
            await Read(intent, text.GetProperty("artifact"), "text", ct);
        if (payload.GetProperty("archive").GetProperty("present").GetBoolean())
            await Read(intent, payload.GetProperty("archive").GetProperty("artifact"), "working_archive", ct);
    }

    private async Task<byte[]> Read(G5Intent intent, JsonElement descriptor, string role, CancellationToken ct)
    {
        try
        {
            using var snapshot = JsonDocument.Parse(intent.Snapshot);
            var general = G5Contracts.IsGeneralSnapshot(snapshot.RootElement) || G5RequestPreparation.IsGeneralOptions(snapshot.RootElement);
            var schema = G5Contracts.SchemaId;
            if (general)
            {
                var resolved = new G5RequestPreparation(contracts).ResolveSnapshot(intent.Snapshot);
                using var canonicalSnapshot = JsonDocument.Parse(resolved.CanonicalJson);
                schema = G5Contracts.SchemaForSnapshot(canonicalSnapshot.RootElement);
            }
            var request = CanonicalId(intent.Context.RequestId);
            var id = CanonicalId(descriptor.GetProperty("artifact_id").GetString()!);
            if (descriptor.GetProperty("role").GetString() != role) throw new ContractException("ARTIFACT_ROLE");
            var root = settings.Value.ArtifactRoot;
            var control = Path.Combine(root, "ocr-control", request);
            if (File.Exists(Path.Combine(control, "closed"))) throw new ContractException("NAMESPACE_CLOSED");
            var held = false;
            foreach (var hold in Directory.EnumerateFiles(Path.Combine(control, "holds"), "*.json"))
            {
                using var value = JsonDocument.Parse(await File.ReadAllBytesAsync(hold, ct));
                if (value.RootElement.GetProperty("role").GetString() == "acl_obligation" &&
                    !value.RootElement.GetProperty("released").GetBoolean()) held = true;
            }
            if (!held) throw new ContractException("HOLD_REQUIRED");
            var path = Path.Combine(root, "ocr", request, role, id);
            for (var current = new FileInfo(path) as FileSystemInfo; current.FullName != Path.GetFullPath(root);)
            {
                if (current.LinkTarget is not null) throw new ContractException("ARTIFACT_LINK");
                current = new DirectoryInfo(Path.GetDirectoryName(current.FullName)!);
            }
            var length = descriptor.GetProperty("byte_length").GetInt64();
            var maximum = role switch { "text" => settings.Value.MaximumTextBytes,
                "working_archive" => settings.Value.MaximumPdfBytes,
                _ => general ? settings.Value.MaximumInputBytes : 10485760 };
            if (length < 0 || length > maximum) throw new ContractException("ARTIFACT_SIZE");
            await using var stream = new FileStream(path, FileMode.Open, FileAccess.Read, FileShare.Read, 4096, true);
            if (stream.Length != length) throw new ContractException("ARTIFACT_INTEGRITY");
            var bytes = new byte[(int)length];
            await stream.ReadExactlyAsync(bytes, ct);
            contracts.VerifyArtifact(descriptor, bytes, schema);
            if (general && role == "processing_input") contracts.ValidateInputContent(descriptor, bytes, schema);
            return bytes;
        }
        catch (Exception error) when (error is FileNotFoundException or DirectoryNotFoundException)
        { throw new ContractException("ARTIFACT_MISSING"); }
        catch (Exception error) when (error is JsonException or InvalidOperationException or KeyNotFoundException or FormatException)
        { throw new ContractException("ARTIFACT_SHAPE"); }
    }

    private static string CanonicalId(string value) => Guid.TryParseExact(value, "D", out var id) && id.ToString() == value
        ? value : throw new ContractException("ARTIFACT_IDENTITY");
}
