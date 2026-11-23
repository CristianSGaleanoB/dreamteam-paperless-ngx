using Microsoft.AspNetCore.Authentication.JwtBearer;
using Microsoft.AspNetCore.Authorization;
using Microsoft.Extensions.Options;
using Microsoft.IdentityModel.Tokens;

namespace PaperlessAcl.Service;

/// <summary>Default-off receipt-only machine policy. DRAFT pending Critical review;
/// it neither authorizes document operations nor registers a G5 connector endpoint.</summary>
public static class G5ConnectorAuthentication
{
    public const string Policy = "G5ReceiptOnly";
    public const string Scheme = "G5Bearer";

    public static bool AddG5ConnectorAuthentication(this IServiceCollection services, IConfiguration configuration)
    {
        if (!configuration.GetValue<bool>(G5ConnectorAuthenticationOptions.Section + ":Enabled")) return false;
        services.AddOptions<G5ConnectorAuthenticationOptions>().BindConfiguration(G5ConnectorAuthenticationOptions.Section)
            .Validate(options => options.IsValid(), "Invalid G5 connector authentication configuration.").ValidateOnStart();
        services.AddAuthentication().AddJwtBearer(Scheme, _ => { });
        services.AddOptions<JwtBearerOptions>(Scheme)
            .Configure<IOptions<G5ConnectorAuthenticationOptions>>((jwt, settings) =>
            {
                var policy = settings.Value;
                jwt.Authority = policy.Authority;
                jwt.RequireHttpsMetadata = true;
                jwt.MapInboundClaims = false;
                jwt.IncludeErrorDetails = false;
                jwt.SaveToken = false;
                jwt.BackchannelTimeout = TimeSpan.FromSeconds(policy.MetadataTimeoutSeconds);
                jwt.RefreshInterval = TimeSpan.FromSeconds(policy.RefreshIntervalSeconds);
                jwt.AutomaticRefreshInterval = TimeSpan.FromSeconds(policy.AutomaticRefreshIntervalSeconds);
                jwt.RefreshOnIssuerKeyNotFound = true;
                jwt.TokenValidationParameters = new TokenValidationParameters
                {
                    ValidateIssuer = true, ValidIssuer = policy.Authority,
                    ValidateAudience = true, ValidAudience = policy.Audience,
                    RequireSignedTokens = true, ValidateIssuerSigningKey = true,
                    ValidateLifetime = true, RequireExpirationTime = true,
                    ClockSkew = TimeSpan.FromSeconds(policy.ClockSkewSeconds),
                    ValidAlgorithms = [SecurityAlgorithms.RsaSha256], IncludeTokenOnFailedValidation = false
                };
            });
        services.AddSingleton<IAuthorizationHandler, MachinePermissionHandler>();
        services.AddAuthorizationBuilder().AddPolicy(Policy, policy => policy.AddAuthenticationSchemes(Scheme)
            .RequireAuthenticatedUser().AddRequirements(new MachinePermission()));
        return true;
    }

    private sealed class MachinePermission : IAuthorizationRequirement;

    private sealed class MachinePermissionHandler(IOptions<G5ConnectorAuthenticationOptions> options)
        : AuthorizationHandler<MachinePermission>
    {
        protected override Task HandleRequirementAsync(AuthorizationHandlerContext context, MachinePermission requirement)
        {
            var settings = options.Value;
            if (context.User.FindAll("azp").Select(claim => claim.Value).SequenceEqual([settings.ClientId]) &&
                context.User.FindAll("scope").SelectMany(claim => claim.Value.Split(' ', StringSplitOptions.RemoveEmptyEntries))
                    .Contains(settings.DispatchScope, StringComparer.Ordinal))
                context.Succeed(requirement);
            return Task.CompletedTask;
        }
    }
}

public sealed class G5ConnectorAuthenticationOptions
{
    public const string Section = "Acl:G5";
    public string Authority { get; set; } = "";
    public string Audience { get; set; } = "";
    public string ClientId { get; set; } = "";
    public string DispatchScope { get; set; } = "";
    public int ClockSkewSeconds { get; set; } = -1;
    public int MetadataTimeoutSeconds { get; set; }
    public int RefreshIntervalSeconds { get; set; }
    public int AutomaticRefreshIntervalSeconds { get; set; }

    public bool IsValid() => Uri.TryCreate(Authority, UriKind.Absolute, out var issuer) &&
        issuer.Scheme == Uri.UriSchemeHttps && issuer.UserInfo.Length == 0 && issuer.Query.Length == 0 && issuer.Fragment.Length == 0 &&
        Audience == "paperless-acl" && ClientId == "paperless-django-ocr" && DispatchScope == "ocr.dispatch" &&
        ClockSkewSeconds is >= 0 and <= 300 && MetadataTimeoutSeconds is >= 1 and <= 30 &&
        RefreshIntervalSeconds is >= 1 and <= 3600 && AutomaticRefreshIntervalSeconds is >= 300 and <= 86400;
}
