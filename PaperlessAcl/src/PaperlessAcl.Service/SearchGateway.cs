using Microsoft.AspNetCore.Authentication.JwtBearer;
using PaperlessAcl.Search;
using PaperlessAcl.Service.Endpoints;

namespace PaperlessAcl.Service;

/// <summary>Default-off composition of the inbound Search routes and the outbound Search ACL adapter.</summary>
public static class SearchGateway
{
  public const string Switch = "Acl:Search:Enabled";

  public static bool AddSearchGateway(this IServiceCollection services, IConfiguration configuration, bool inboundEnabled)
  {
	if (!configuration.GetValue<bool>(Switch)) return false;
	if (!inboundEnabled)
	  throw new InvalidOperationException($"{Switch} requires Acl:SearchInbound:Enabled.");
	if (!configuration.GetValue<bool>("Acl:Search:Authentication:Enabled"))
	  throw new InvalidOperationException($"{Switch} requires Acl:Search:Authentication:Enabled.");
	services.AddSearchAcl(configuration);
	// The scheme serves only these routes, so its failures use the Search contract error body.
	services.Configure<JwtBearerOptions>(SearchConnectorAuthentication.Scheme, jwt => jwt.Events = new JwtBearerEvents
	{
	  OnChallenge = context =>
	  {
		context.HandleResponse();
		context.Response.Headers.WWWAuthenticate = JwtBearerDefaults.AuthenticationScheme;
		return SearchEndpoints.WriteAuthenticationError(context.HttpContext,
				  StatusCodes.Status401Unauthorized, "UNAUTHENTICATED_SERVICE");
	  },
	  OnForbidden = context => SearchEndpoints.WriteAuthenticationError(context.HttpContext,
		  StatusCodes.Status403Forbidden, "FORBIDDEN_SERVICE")
	});
	return true;
  }
}
