using OcrEventContracts = PaperlessAcl.Contracts.G5Contracts;
using Microsoft.Extensions.Options;
using PaperlessAcl.Contracts;
using PaperlessAcl.Ocr.Infrastructure.Events;
using PaperlessAcl.Ocr.Mapping;
using OcrService.Infrastructure.Trust;
using StackExchange.Redis;

namespace PaperlessAcl.Service;

/// <summary>Explicit active connector policy, signed Streams identities and held-artifact limits.</summary>
public sealed class OcrConnectorOptions
{
    /// <summary>Root of the canonical processing-contract catalog.</summary>
    public string CatalogRoot { get; set; } = "";
    /// <summary>Accepted measured Local PDF engine manifest identity.</summary>
    public string EngineDigest { get; set; } = "";
    /// <summary>Optional accepted measured Local multiformat manifest identity.</summary>
    public string MultiformatEngineDigest { get; set; } = "";
    /// <summary>Explicit trusted Azure policy-manifest allowlist for request mapping.</summary>
    public string[] CloudPolicyDigests { get; set; } = [];
    /// <summary>Existing shared artifact root; the active ACL reads under Django's obligation hold.</summary>
    public string ArtifactRoot { get; set; } = "";
    /// <summary>Expected broker DNS/TLS identity.</summary>
    public string BrokerHost { get; set; } = "";
    /// <summary>Configured TLS broker port.</summary>
    public int BrokerPort { get; set; }
    /// <summary>Restricted ACL broker-role identity.</summary>
    public string BrokerUser { get; set; } = "";
    /// <summary>Path to the private broker credential file; never credential content.</summary>
    public string BrokerPasswordFile { get; set; } = "";
    /// <summary>Path to the broker custom root trust anchor.</summary>
    public string CertificateAuthorityFile { get; set; } = "";
    /// <summary>Exact signed processing-request publication stream.</summary>
    public string RequestStream { get; set; } = "";
    /// <summary>Exact processing-outcome consumption stream.</summary>
    public string OutcomeStream { get; set; } = "";
    /// <summary>Consumer group owning pending outcome entries.</summary>
    public string OutcomeGroup { get; set; } = "";
    /// <summary>ACL outcome consumer identity.</summary>
    public string Consumer { get; set; } = "";
    /// <summary>Restricted private request-signing key path.</summary>
    public string SigningKeyFile { get; set; } = "";
    /// <summary>Approved non-secret request-signing key identifier.</summary>
    public string KeyId { get; set; } = "";
    /// <summary>Pinned event-origin verification registry path.</summary>
    public string RegistryFile { get; set; } = "";
    /// <summary>Expected SHA-256 identity of the local verification registry.</summary>
    public string RegistryDigest { get; set; } = "";
    /// <summary>Expected event-trust environment.</summary>
    public string Environment { get; set; } = "";
    /// <summary>Minimum idle time before pending outcomes can be reclaimed.</summary>
    public int ReclaimMilliseconds { get; set; }
    /// <summary>Bounded transport operation timeout in milliseconds.</summary>
    public int OperationTimeoutMilliseconds { get; set; }
    /// <summary>Maximum lifetime of an ephemeral receipt-confirmation handle.</summary>
    public int ConfirmationSeconds { get; set; }
    /// <summary>Bound on combined confirmation handles and deferred observations.</summary>
    public int MaximumHandles { get; set; }
    /// <summary>Maximum materialized text artifact size, in bytes.</summary>
    public int MaximumTextBytes { get; set; }
    /// <summary>Maximum materialized archive size, in bytes.</summary>
    public int MaximumPdfBytes { get; set; }
    /// <summary>Maximum General input artifact size, in bytes.</summary>
    public int MaximumInputBytes { get; set; } = 20 * 1024 * 1024;

    /// <summary>Checks explicit paths, trusted digest lists, distinct channels and finite connector/materialization limits.</summary>
    /// <returns>True when the documented configuration constraints hold without external service qualification.</returns>
    public bool IsValid() => CloudPolicyDigests is not null && CloudPolicyDigests.All(digest => digest is not null &&
        System.Text.RegularExpressions.Regex.IsMatch(digest, "\\A[a-f0-9]{64}\\z")) &&
        CloudPolicyDigests.Distinct(StringComparer.Ordinal).Count() == CloudPolicyDigests.Length &&
        Path.IsPathFullyQualified(CatalogRoot) && Path.IsPathFullyQualified(ArtifactRoot) &&
        ArtifactRoot != Path.GetPathRoot(ArtifactRoot) && Directory.Exists(CatalogRoot) && Directory.Exists(ArtifactRoot) &&
        (MultiformatEngineDigest.Length == 0 || System.Text.RegularExpressions.Regex.IsMatch(MultiformatEngineDigest, "\\A[a-f0-9]{64}\\z")) && EngineDigest.Length == 64 && BrokerHost.Length > 0 && BrokerPort is > 0 and <= 65535 && BrokerUser.Length > 0 &&
        File.Exists(BrokerPasswordFile) && File.Exists(CertificateAuthorityFile) && File.Exists(SigningKeyFile) &&
        File.Exists(RegistryFile) && RegistryDigest.Length == 64 && KeyId.Length > 0 && Environment.Length > 0 &&
        RequestStream.Length > 0 && OutcomeStream.Length > 0 && RequestStream != OutcomeStream && OutcomeGroup.Length > 0 &&
        Consumer.Length > 0 && ReclaimMilliseconds >= 10000 && OperationTimeoutMilliseconds is > 0 and <= 2000 &&
        ConfirmationSeconds is > 0 and <= 60 && MaximumHandles is > 0 and <= 1024 &&
        MaximumTextBytes > 0 && MaximumPdfBytes > 0 && MaximumInputBytes > 0;
}

/// <summary>Composes the active event connector, versioned mapping and read-only held-artifact materialization.</summary>
public static class OcrConnectorServices
{
    /// <summary>Registers validated runtime options, known Local/Azure bindings, signed transport and receipt-only connector services.</summary>
    /// <param name="services">Existing dependency-injection collection to extend within the selected capability.</param>
    /// <param name="configuration">Host configuration read without changing deployment settings.</param>
    public static void AddOcrConnector(this IServiceCollection services, IConfiguration configuration)
    {
        services.AddOptions<OcrConnectorOptions>().BindConfiguration("Acl:G5:Runtime")
            .Validate(o => o.IsValid(), "Explicit G5 runtime configuration required.").ValidateOnStart();
        services.AddSingleton(sp =>
        {
            var o = sp.GetRequiredService<IOptions<OcrConnectorOptions>>().Value;
            var contracts = new OcrEventContracts(o.CatalogRoot, o.EngineDigest, string.IsNullOrEmpty(o.MultiformatEngineDigest) ? null : o.MultiformatEngineDigest,
                o.CloudPolicyDigests.Select(digest => new CloudExecutionBinding(new("azure-document-intelligence", 1, digest), digest)));
            if (configuration.GetValue<bool>("Acl:AzureAdministration:Enabled"))
                contracts.TrustedCloudPolicy = sp.GetRequiredService<AzureConfigurationClient>().FindBinding;
            return contracts;
        });
        services.AddSingleton<OcrFileArtifacts>();
        services.AddSingleton<IOcrConnectorArtifacts>(sp => sp.GetRequiredService<OcrFileArtifacts>());
        services.AddSingleton<IOcrMaterializationArtifacts>(sp => sp.GetRequiredService<OcrFileArtifacts>());
        services.AddSingleton<OcrReceiptMaterializer>();
        services.AddSingleton<IOcrEventTransport, OcrStreamsTransport>();
        services.AddSingleton(sp =>
        {
            var o = sp.GetRequiredService<IOptions<OcrConnectorOptions>>().Value;
            return new OcrEventConnector(sp.GetRequiredService<OcrEventContracts>(), sp.GetRequiredService<IOcrEventTransport>(),
                sp.GetRequiredService<IOcrConnectorArtifacts>(), TimeSpan.FromSeconds(o.ConfirmationSeconds), o.MaximumHandles);
        });
    }
}
