using Microsoft.AspNetCore.Authentication.JwtBearer;
using Microsoft.AspNetCore.Authorization;
using Microsoft.Extensions.Options;
using Microsoft.IdentityModel.Tokens;

namespace PaperlessAcl.Service;

/// <summary>Default-off receipt-only machine policy. DRAFT pending Critical review;
/// it neither authorizes document operations nor registers a G5 connector endpoint.</summary>
public static class OcrConnectorAuthentication
{
    /// <summary>Authenticated machine policy used by active connector routes.</summary>
    public const string Policy = "G5ReceiptOnly";
    /// <summary>Dedicated bearer scheme for Django-to-ACL connector operations.</summary>
    public const string Scheme = "G5Bearer";

    /// <summary>Registers the optional exact machine identity/scope bearer policy and finite HTTPS metadata validation.</summary>
    /// <param name="services">Existing dependency-injection collection to extend within the selected capability.</param>
    /// <param name="configuration">Host configuration read without changing deployment settings.</param>
    /// <returns>True when the active machine policy was explicitly enabled and registered.</returns>
    public static bool AddOcrConnectorAuthentication(this IServiceCollection services, IConfiguration configuration)
    {
        if (!configuration.GetValue<bool>(OcrConnectorAuthenticationOptions.Section + ":Enabled")) return false;
        services.AddOptions<OcrConnectorAuthenticationOptions>().BindConfiguration(OcrConnectorAuthenticationOptions.Section)
            .Validate(options => options.IsValid(), "Invalid G5 connector authentication configuration.").ValidateOnStart();
        services.AddAuthentication().AddJwtBearer(Scheme, _ => { });
        services.AddOptions<JwtBearerOptions>(Scheme)
            .Configure<IOptions<OcrConnectorAuthenticationOptions>>((jwt, settings) =>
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

    /// <summary>Exact Django machine identity and dispatch-scope requirement for connector access.</summary>
    private sealed class MachinePermission : IAuthorizationRequirement;

    /// <summary>Checks the single expected azp identity and exact space-delimited dispatch scope.</summary>
    /// <param name="options">Configured issuer, audience and machine-client authorization constraints.</param>
    private sealed class MachinePermissionHandler(IOptions<OcrConnectorAuthenticationOptions> options)
        : AuthorizationHandler<MachinePermission>
    {
        /// <summary>Succeeds only for the configured single machine-client claim and exact dispatch scope token.</summary>
        /// <param name="context">Current authorization evaluation containing the machine principal and requirements.</param>
        /// <param name="requirement">Required machine-client permission for this named OCR connector capability.</param>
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

/// <summary>Explicit Django machine-to-ACL bearer identity and finite metadata/key-refresh policy.</summary>
public sealed class OcrConnectorAuthenticationOptions
{
    /// <summary>Configuration section gating active authenticated connector composition.</summary>
    public const string Section = "Acl:G5";
    /// <summary>Expected HTTPS token issuer and metadata authority.</summary>
    public string Authority { get; set; } = "";
    /// <summary>Exact paperless-acl audience required by validation.</summary>
    public string Audience { get; set; } = "";
    /// <summary>Exact Django OCR machine-client identity required in azp.</summary>
    public string ClientId { get; set; } = "";
    /// <summary>Exact dispatch scope token required for connector access.</summary>
    public string DispatchScope { get; set; } = "";
    /// <summary>Explicit token-lifetime tolerance, in seconds.</summary>
    public int ClockSkewSeconds { get; set; } = -1;
    /// <summary>Finite metadata backchannel timeout, in seconds.</summary>
    public int MetadataTimeoutSeconds { get; set; }
    /// <summary>Minimum signing-key refresh interval, in seconds.</summary>
    public int RefreshIntervalSeconds { get; set; }
    /// <summary>Automatic signing-key refresh interval, in seconds.</summary>
    public int AutomaticRefreshIntervalSeconds { get; set; }

    /// <summary>Requires the supported fixed audience/client/scope, HTTPS authority and explicit finite validation timings.</summary>
    /// <returns>True when the documented configuration constraints hold without external service qualification.</returns>
    public bool IsValid() => Uri.TryCreate(Authority, UriKind.Absolute, out var issuer) &&
        issuer.Scheme == Uri.UriSchemeHttps && issuer.UserInfo.Length == 0 && issuer.Query.Length == 0 && issuer.Fragment.Length == 0 &&
        Audience == "paperless-acl" && ClientId == "paperless-django-ocr" && DispatchScope == "ocr.dispatch" &&
        ClockSkewSeconds is >= 0 and <= 300 && MetadataTimeoutSeconds is >= 1 and <= 30 &&
        RefreshIntervalSeconds is >= 1 and <= 3600 && AutomaticRefreshIntervalSeconds is >= 300 and <= 86400;
}
