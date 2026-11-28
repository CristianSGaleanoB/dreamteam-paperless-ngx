using OcrEventContracts = PaperlessAcl.Contracts.G5Contracts;
using System.Text.Json;
using Microsoft.Extensions.Options;
using PaperlessAcl.Contracts;
using PaperlessAcl.Ocr.Infrastructure.Events;
using PaperlessAcl.Ocr.Comparison;
using PaperlessAcl.Ocr.Mapping;

namespace PaperlessAcl.Service;

/// <summary>Read-only I4 access under the monolith's durable obligation hold.
/// Receipt-only operation neither releases that obligation nor applies or deletes outputs.</summary>
/// <param name="settings">Active connector shared-volume root and finite artifact access limits.</param>
/// <param name="contracts">Validated event-contract boundary.</param>
public sealed class OcrFileArtifacts(IOptions<OcrConnectorOptions> settings, OcrEventContracts contracts) : IOcrConnectorArtifacts, IComparisonArtifacts, IOcrMaterializationArtifacts
{
    /// <summary>Reads a role-bound held artifact for comparison or receipt materialization.</summary>
    /// <param name="intent">Django-owned stable context, options and held input reference.</param>
    /// <param name="descriptor">Digest-bound artifact descriptor to validate against stored bytes.</param>
    /// <param name="role">Artifact role allowed by this boundary.</param>
    /// <param name="ct">Cooperative cancellation for this operation and its delegated I/O.</param>
    /// <returns>A task yielding the exact bounded artifact, rendition or checkpoint bytes produced or verified by this boundary.</returns>
    public Task<byte[]> ReadAsync(OcrIntent intent, JsonElement descriptor, string role, CancellationToken ct)
        => Read(intent, descriptor, role, ct);

    /// <summary>Reads the original staged processing input under Django's durable obligation.</summary>
    /// <param name="intent">Django-owned stable context, options and held input reference.</param>
    /// <param name="ct">Cooperative cancellation for this operation and its delegated I/O.</param>
    /// <returns>A task yielding the exact bounded artifact, rendition or checkpoint bytes produced or verified by this boundary.</returns>
    public Task<byte[]> ReadInputAsync(OcrIntent intent, CancellationToken ct) => Read(intent, intent.Input, "processing_input", ct);

    /// <summary>Verifies successful artifact-backed text/archive outputs without releasing holds or applying document state.</summary>
    /// <param name="intent">Django-owned stable context, options and held input reference.</param>
    /// <param name="outcome">Retained terminal envelope asserted by the committed receipt.</param>
    /// <param name="ct">Cooperative cancellation for this operation and its delegated I/O.</param>
    public async Task ValidateOutcomeAsync(OcrIntent intent, string outcome, CancellationToken ct)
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

    /// <summary>Requires an open namespace, live ACL obligation, canonical path identity and matching bounded artifact bytes.</summary>
    /// <param name="intent">Django-owned stable context, options and held input reference.</param>
    /// <param name="descriptor">Digest-bound artifact descriptor to validate against stored bytes.</param>
    /// <param name="role">Artifact role allowed by this boundary.</param>
    /// <param name="ct">Cooperative cancellation for this operation and its delegated I/O.</param>
    /// <returns>A task yielding the exact bounded artifact, rendition or checkpoint bytes produced or verified by this boundary.</returns>
    private async Task<byte[]> Read(OcrIntent intent, JsonElement descriptor, string role, CancellationToken ct)
    {
        try
        {
            using var snapshot = JsonDocument.Parse(intent.Snapshot);
            var general = OcrEventContracts.IsGeneralSnapshot(snapshot.RootElement) || OcrRequestMapper.IsGeneralOptions(snapshot.RootElement);
            var schema = OcrEventContracts.SchemaId;
            if (general)
            {
                var resolved = new OcrRequestMapper(contracts).ResolveSnapshot(intent.Snapshot);
                using var canonicalSnapshot = JsonDocument.Parse(resolved.CanonicalJson);
                schema = OcrEventContracts.SchemaForSnapshot(canonicalSnapshot.RootElement);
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

    /// <summary>Requires the canonical lowercase GUID path representation.</summary>
    /// <param name="value">Supplied identifier that must have the canonical lowercase hyphenated GUID spelling.</param>
    /// <returns>The canonical lowercase hyphenated GUID representation, or an exception for invalid identity.</returns>
    private static string CanonicalId(string value) => Guid.TryParseExact(value, "D", out var id) && id.ToString() == value
        ? value : throw new ContractException("ARTIFACT_IDENTITY");
}
