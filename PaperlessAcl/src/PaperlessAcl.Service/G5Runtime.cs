using Microsoft.Extensions.Options;
using PaperlessAcl.Contracts;
using PaperlessAcl.Ocr.Infrastructure.G5;
using PaperlessAcl.Ocr.Mapping;
using OcrService.Infrastructure.Trust;
using StackExchange.Redis;

namespace PaperlessAcl.Service;

public sealed class G5RuntimeOptions
{
    public string CatalogRoot { get; set; } = "";
    public string EngineDigest { get; set; } = "";
    public string MultiformatEngineDigest { get; set; } = "";
    public string[] CloudPolicyDigests { get; set; } = [];
    public string ArtifactRoot { get; set; } = "";
    public string BrokerHost { get; set; } = "";
    public int BrokerPort { get; set; }
    public string BrokerUser { get; set; } = "";
    public string BrokerPasswordFile { get; set; } = "";
    public string CertificateAuthorityFile { get; set; } = "";
    public string RequestStream { get; set; } = "";
    public string OutcomeStream { get; set; } = "";
    public string OutcomeGroup { get; set; } = "";
    public string Consumer { get; set; } = "";
    public string SigningKeyFile { get; set; } = "";
    public string KeyId { get; set; } = "";
    public string RegistryFile { get; set; } = "";
    public string RegistryDigest { get; set; } = "";
    public string Environment { get; set; } = "";
    public int ReclaimMilliseconds { get; set; }
    public int OperationTimeoutMilliseconds { get; set; }
    public int ConfirmationSeconds { get; set; }
    public int MaximumHandles { get; set; }
    public int MaximumTextBytes { get; set; }
    public int MaximumPdfBytes { get; set; }
    public int MaximumInputBytes { get; set; } = 20 * 1024 * 1024;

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

public static class G5Runtime
{
    public static void AddG5Runtime(this IServiceCollection services, IConfiguration configuration)
    {
        services.AddOptions<G5RuntimeOptions>().BindConfiguration("Acl:G5:Runtime")
            .Validate(o => o.IsValid(), "Explicit G5 runtime configuration required.").ValidateOnStart();
        services.AddSingleton(sp =>
        {
            var o = sp.GetRequiredService<IOptions<G5RuntimeOptions>>().Value;
            return new G5Contracts(o.CatalogRoot, o.EngineDigest, string.IsNullOrEmpty(o.MultiformatEngineDigest) ? null : o.MultiformatEngineDigest,
                o.CloudPolicyDigests.Select(digest => new CloudExecutionBinding(new("azure-document-intelligence", 1, digest), digest)));
        });
        services.AddSingleton<G5FileArtifacts>();
        services.AddSingleton<IG5ConnectorArtifacts>(sp => sp.GetRequiredService<G5FileArtifacts>());
        services.AddSingleton<IG5MaterializationArtifacts>(sp => sp.GetRequiredService<G5FileArtifacts>());
        services.AddSingleton<G5ResultMaterializer>();
        services.AddSingleton<IG5ConnectorTransport, G5StreamsTransport>();
        services.AddSingleton(sp =>
        {
            var o = sp.GetRequiredService<IOptions<G5RuntimeOptions>>().Value;
            return new G5Connector(sp.GetRequiredService<G5Contracts>(), sp.GetRequiredService<IG5ConnectorTransport>(),
                sp.GetRequiredService<IG5ConnectorArtifacts>(), TimeSpan.FromSeconds(o.ConfirmationSeconds), o.MaximumHandles);
        });
    }
}
