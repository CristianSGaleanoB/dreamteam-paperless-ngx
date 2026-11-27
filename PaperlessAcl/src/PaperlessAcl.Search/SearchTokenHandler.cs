using System.Net.Http.Headers;
using System.Text.Json;

namespace PaperlessAcl.Search;

internal sealed class SearchTokenHandler(IHttpClientFactory clients, Uri endpoint, string clientId, string secret, string scope) : DelegatingHandler
{
  protected override async Task<HttpResponseMessage> SendAsync(HttpRequestMessage request, CancellationToken cancellationToken)
  {
	using var client = clients.CreateClient("PaperlessAcl.Search.Token");
	using var form = new FormUrlEncodedContent(new Dictionary<string, string>
	{
	  ["grant_type"] = "client_credentials",
	  ["client_id"] = clientId,
	  ["client_secret"] = secret,
	  ["scope"] = scope,
	});
	using var tokenRequest = new HttpRequestMessage(HttpMethod.Post, endpoint) { Content = form };
	using var response = await client.SendAsync(tokenRequest, HttpCompletionOption.ResponseHeadersRead, cancellationToken);
	if (!response.IsSuccessStatusCode) { throw new HttpRequestException("Service identity is unavailable."); }
	await using var stream = await response.Content.ReadAsStreamAsync(cancellationToken);
	var bytes = new byte[16385];
	var length = 0;
	while (length < bytes.Length)
	{
	  var read = await stream.ReadAsync(bytes.AsMemory(length), cancellationToken);
	  if (read == 0) { break; }
	  length += read;
	}
	if (length > 16384) { throw new HttpRequestException("Invalid service identity response."); }
	try
	{
	  using var json = JsonDocument.Parse(bytes.AsMemory(0, length));
	  if (json.RootElement.ValueKind != JsonValueKind.Object
		  || !json.RootElement.TryGetProperty("access_token", out var value) || value.ValueKind != JsonValueKind.String
		  || !json.RootElement.TryGetProperty("token_type", out var type) || type.ValueKind != JsonValueKind.String
		  || !string.Equals(type.GetString(), "Bearer", StringComparison.OrdinalIgnoreCase)
		  || string.IsNullOrWhiteSpace(value.GetString())
		  || !AuthenticationHeaderValue.TryParse("Bearer " + value.GetString(), out var authorization)
		  || authorization.Parameter != value.GetString())
		throw new HttpRequestException("Invalid service identity response.");
	  request.Headers.Authorization = authorization;
	}
	catch (JsonException) { throw new HttpRequestException("Invalid service identity response."); }
	return await base.SendAsync(request, cancellationToken);
  }
}
