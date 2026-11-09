using Microsoft.Extensions.Options;
using PaperlessAcl.Ocr.Infrastructure.G5;

namespace PaperlessAcl.Service;

public sealed class G5ReprocessOptions
{
    public bool Enabled { get; set; }
    public int OperationTimeoutMilliseconds { get; set; }
    public int MaximumResponseBytes { get; set; }

    public bool IsValid() => OperationTimeoutMilliseconds is > 0 and <= 2000 &&
        MaximumResponseBytes is >= 131072 and <= 67108864;
}

public static class G5ReprocessRuntime
{
    public static bool AddG4Intake(this IServiceCollection services, IConfiguration configuration, bool g5Enabled)
    {
        if (!configuration.GetValue<bool>("Acl:G5:Intake:Enabled")) return false;
        if (!g5Enabled) throw new InvalidOperationException("I8 requires the authenticated G5 runtime.");
        services.AddOptions<G5ReprocessOptions>("intake").BindConfiguration("Acl:G5:Intake")
            .Validate(o => o.IsValid(), "Explicit bounded I8 connector policies required.").ValidateOnStart();
        Microsoft.Extensions.DependencyInjection.Extensions.ServiceCollectionDescriptorExtensions.TryAddSingleton<G5Reprocess>(services);
        return true;
    }

    public static bool AddG5Reprocess(this IServiceCollection services, IConfiguration configuration, bool g5Enabled)
    {
        if (!configuration.GetValue<bool>("Acl:G5:Reprocess:Enabled")) return false;
        if (!g5Enabled) throw new InvalidOperationException("I7 requires the authenticated G5 runtime.");
        services.AddOptions<G5ReprocessOptions>().BindConfiguration("Acl:G5:Reprocess")
            .Validate(o => o.IsValid(), "Explicit bounded I7 connector policies required.").ValidateOnStart();
        services.AddSingleton<G5Reprocess>();
        return true;
    }
}
