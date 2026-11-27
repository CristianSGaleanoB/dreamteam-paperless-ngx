using Microsoft.Extensions.Options;
using PaperlessAcl.Ocr.Infrastructure.Events;

namespace PaperlessAcl.Service;

/// <summary>Finite active intake/reprocess connector operation and response limits.</summary>
public sealed class OcrReprocessOptions
{
    /// <summary>Whether this separately gated authoritative connector capability is enabled.</summary>
    public bool Enabled { get; set; }
    /// <summary>Finite timeout for one connector operation, in milliseconds.</summary>
    public int OperationTimeoutMilliseconds { get; set; }
    /// <summary>Maximum serialized materialization response size, in bytes.</summary>
    public int MaximumResponseBytes { get; set; }

    /// <summary>Requires the bounded timeout and response envelope supported by authoritative connector operations.</summary>
    /// <returns>True when the documented configuration constraints hold without external service qualification.</returns>
    public bool IsValid() => OperationTimeoutMilliseconds is > 0 and <= 2000 &&
        MaximumResponseBytes is >= 131072 and <= 67108864;
}

/// <summary>Composes separately enabled authoritative intake and existing-document connectors.</summary>
public static class OcrReprocessingServices
{
    /// <summary>Registers named intake limits and reuses the authenticated active connector service.</summary>
    /// <param name="services">Existing dependency-injection collection to extend within the selected capability.</param>
    /// <param name="configuration">Host configuration read without changing deployment settings.</param>
    /// <param name="processingEnabled">Whether the authenticated active connector runtime was already registered.</param>
    /// <returns>True when authenticated intake composition was explicitly enabled and registered.</returns>
    public static bool AddG4Intake(this IServiceCollection services, IConfiguration configuration, bool processingEnabled)
    {
        if (!configuration.GetValue<bool>("Acl:G5:Intake:Enabled")) return false;
        if (!processingEnabled) throw new InvalidOperationException("I8 requires the authenticated G5 runtime.");
        services.AddOptions<OcrReprocessOptions>("intake").BindConfiguration("Acl:G5:Intake")
            .Validate(o => o.IsValid(), "Explicit bounded I8 connector policies required.").ValidateOnStart();
        Microsoft.Extensions.DependencyInjection.Extensions.ServiceCollectionDescriptorExtensions.TryAddSingleton<OcrReprocessingService>(services);
        return true;
    }

    /// <summary>Registers existing-document operation limits only when the authenticated active runtime is enabled.</summary>
    /// <param name="services">Existing dependency-injection collection to extend within the selected capability.</param>
    /// <param name="configuration">Host configuration read without changing deployment settings.</param>
    /// <param name="processingEnabled">Whether the authenticated active connector runtime was already registered.</param>
    /// <returns>True when authenticated existing-document composition was explicitly enabled and registered.</returns>
    public static bool AddOcrReprocessing(this IServiceCollection services, IConfiguration configuration, bool processingEnabled)
    {
        if (!configuration.GetValue<bool>("Acl:G5:Reprocess:Enabled")) return false;
        if (!processingEnabled) throw new InvalidOperationException("I7 requires the authenticated G5 runtime.");
        services.AddOptions<OcrReprocessOptions>().BindConfiguration("Acl:G5:Reprocess")
            .Validate(o => o.IsValid(), "Explicit bounded I7 connector policies required.").ValidateOnStart();
        services.AddSingleton<OcrReprocessingService>();
        return true;
    }
}
