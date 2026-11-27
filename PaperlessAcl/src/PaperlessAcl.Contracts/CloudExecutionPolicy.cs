using System.Text.Json.Serialization;

namespace PaperlessAcl.Contracts;

public sealed record CloudExecutionPolicy(
    [property: JsonPropertyName("provider_id")] string ProviderId,
    [property: JsonPropertyName("revision")] int Revision,
    [property: JsonPropertyName("manifest_digest")] string ManifestDigest);

/// <summary>Trusted deployment binding, never populated by accepting an unverified request policy.</summary>
public sealed record CloudExecutionBinding(CloudExecutionPolicy Policy, string EngineManifestDigest);
