using System.Globalization;
using Microsoft.Extensions.Configuration;
using Microsoft.Extensions.DependencyInjection;

namespace PaperlessAcl.Search;

/// <summary>Explicit composition for a Search HTTP client; does not activate the application.</summary>
internal sealed record SearchConfiguration(Uri BaseUrl, SearchHttpOptions HttpOptions);

public static class SearchServiceRegistration
{
    public static IHttpClientBuilder AddSearchAcl(this IServiceCollection services, IConfiguration configuration)
    {
        ArgumentNullException.ThrowIfNull(services);
        ArgumentNullException.ThrowIfNull(configuration);
        var section = configuration.GetSection("Acl:Search");
        var rawUrl = section["BaseUrl"];
        if (!Uri.TryCreate(rawUrl, UriKind.Absolute, out var url) ||
            (url.Scheme != Uri.UriSchemeHttp && url.Scheme != Uri.UriSchemeHttps) ||
            string.IsNullOrEmpty(url.Host) || !string.IsNullOrEmpty(url.UserInfo) ||
            !string.IsNullOrEmpty(url.Query) || !string.IsNullOrEmpty(url.Fragment))
            throw new ArgumentException("Acl:Search:BaseUrl must be an absolute HTTP(S) URL without credentials, query or fragment.", nameof(configuration));

        var timeoutValue = section["RequestTimeout"];
        var bytesValue = section["MaxResponseBytes"];
        TimeSpan? timeout = null;
        var bytes = 4 * 1024 * 1024;
        if (timeoutValue is not null)
        {
            if (!TimeSpan.TryParse(timeoutValue, CultureInfo.InvariantCulture, out var parsed))
                throw new ArgumentException("Acl:Search:RequestTimeout must be a valid TimeSpan.", nameof(configuration));
            timeout = parsed;
        }
        if (bytesValue is not null && !int.TryParse(bytesValue, NumberStyles.Integer, CultureInfo.InvariantCulture, out bytes))
            throw new ArgumentException("Acl:Search:MaxResponseBytes must be an integer.", nameof(configuration));

        SearchHttpOptions options;
        try { options = new SearchHttpOptions(timeout, bytes); }
        catch (ArgumentOutOfRangeException)
        {
            throw new ArgumentException("Acl:Search timeout or response-size setting is outside the allowed range.", nameof(configuration));
        }

        var settings = new SearchConfiguration(url, options);
        return services.AddHttpClient("PaperlessAcl.Search", client =>
        {
            client.BaseAddress = settings.BaseUrl;
            client.Timeout = Timeout.InfiniteTimeSpan;
        }).AddTypedClient<ISearchAclAdapter>((client, _) => new SearchHttpAdapter(client, settings.HttpOptions));
    }
}
