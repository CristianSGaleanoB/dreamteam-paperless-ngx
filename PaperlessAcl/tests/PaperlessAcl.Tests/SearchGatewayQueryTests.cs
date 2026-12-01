using System.Net;
using System.Text.Json;

namespace PaperlessAcl.Tests;

/// <summary>Highlight, suggestion and supporting-document routes on the shared gateway pipeline.</summary>
public sealed partial class SearchGatewayTests
{
  private const string HighlightsPath = "/api/v1/search/highlights";
  private const string SuggestionsPath = "/api/v1/search/suggestions";
  private const string SupportPath = "/api/v1/search/suggestions/supporting-documents";

  private static (string Request, string Response) Sample(string path) => path switch
  {
	HighlightsPath => ("""{"mode":"TEXT","queryText":"invoice","rootDocumentIds":[42,73]}""", """{"hits":[]}"""),
	SuggestionsPath => ("""{"prefix":"invo","limit":10,"viewer":{"unrestricted":true}}""",
		"""{"sessionToken":"s","expiresAt":"2030-01-01T12:05:00+00:00","suggestions":[],"hasMore":false,"nextCursor":null}"""),
	SupportPath => ("""{"sessionToken":"s","termToken":"t","limit":100}""",
		"""{"rootDocumentIds":[],"hasMore":false,"nextCursor":null}"""),
	_ => throw new ArgumentOutOfRangeException(nameof(path))
  };

  [Theory]
  [InlineData(HighlightsPath,
	  """{"mode":"TEXT","queryText":"invoice","rootDocumentIds":[9223372036854775807,73,5]}""",
	  """{"hits":[{"rootDocumentId":9223372036854775807,"highlights":{"content":"<em>invoice</em>","notes":"n"}},{"rootDocumentId":73,"highlights":{"content":""}},{"rootDocumentId":5,"highlights":{}}]}""")]
  [InlineData(HighlightsPath, """{"mode":"TITLE","queryText":"","rootDocumentIds":[1]}""", """{"hits":[]}""")]
  [InlineData(HighlightsPath, """{"mode":"ADVANCED","queryText":"tag:finance","rootDocumentIds":[1]}""",
	  """{"hits":[{"rootDocumentId":1,"highlights":{"notes":""}}]}""")]
  [InlineData(SuggestionsPath, """{"prefix":"invo","limit":10,"viewer":{"userId":9223372036854775807,"groupIds":[7,9223372036854775807]}}""",
	  """{"sessionToken":"s","expiresAt":"2030-01-01T12:05:00+00:00","suggestions":[{"term":"invoice","termToken":"t1","documentCount":9223372036854775807},{"term":"invoices","termToken":"t2","documentCount":1}],"hasMore":true,"nextCursor":"c1"}""")]
  [InlineData(SuggestionsPath, """{"prefix":"invo","limit":10,"viewer":{"userId":3,"groupIds":[]}}""",
	  """{"sessionToken":"s","expiresAt":"2030-01-01T12:05:00+00:00","suggestions":[],"hasMore":false,"nextCursor":null}""")]
  [InlineData(SuggestionsPath, """{"prefix":"","limit":1000,"viewer":{"unrestricted":true},"sessionToken":"s","cursor":"c1"}""",
	  """{"sessionToken":"s","expiresAt":"2030-01-01T12:05:00.1234567+02:00","suggestions":[],"hasMore":false,"nextCursor":null}""")]
  [InlineData(SupportPath, """{"sessionToken":"s","termToken":"t","limit":2}""",
	  """{"rootDocumentIds":[42,9223372036854775807],"hasMore":true,"nextCursor":"c1"}""")]
  [InlineData(SupportPath, """{"sessionToken":"s","termToken":"t","limit":1,"cursor":"c1"}""",
	  """{"rootDocumentIds":[],"hasMore":false,"nextCursor":null}""")]
  public async Task Query_routes_keep_the_contract_shape_with_correlation_and_service_identity(
	  string path, string request, string response)
  {
	await using var gateway = await Gateway.Start(_ => Json(HttpStatusCode.OK, response));

	using var result = await gateway.Post(request, path: path);

	var body = await result.Content.ReadAsStringAsync();
	Assert.True(result.StatusCode == HttpStatusCode.OK, $"{result.StatusCode} {body}");
	Assert.Equal("application/json", result.Content.Headers.ContentType!.MediaType);
	AssertJson(response, body);
	Assert.Equal(Correlation, Assert.Single(result.Headers.GetValues("X-Correlation-Id")));
	var sent = Assert.Single(gateway.Search.Requests);
	Assert.Equal("https://search.invalid" + path, sent.Uri);
	Assert.Equal(Correlation, sent.Correlation);
	Assert.Equal("Bearer outbound-token", sent.Authorization);
	AssertJson(request, sent.Body);
  }

  [Fact]
  public async Task Suggestion_expiry_keeps_its_instant_with_a_numeric_offset()
  {
	await using var gateway = await Gateway.Start(_ => Json(HttpStatusCode.OK,
		Sample(SuggestionsPath).Response.Replace("+00:00", "Z")));
	using var result = await gateway.Post(Sample(SuggestionsPath).Request, path: SuggestionsPath);
	AssertJson(Sample(SuggestionsPath).Response, await result.Content.ReadAsStringAsync());
  }

  [Theory]
  [InlineData(HighlightsPath)]
  [InlineData(SuggestionsPath)]
  [InlineData(SupportPath)]
  public async Task Query_routes_require_the_inbound_policy_and_one_correlation_uuid(string path)
  {
	await using var gateway = await Gateway.Start(_ => Json(HttpStatusCode.OK, Sample(path).Response));
	var request = Sample(path).Request;

	using var anonymous = await gateway.Post(request, bearer: null, path: path);
	await AssertError(anonymous, HttpStatusCode.Unauthorized, "UNAUTHENTICATED_SERVICE", retryable: false);
	using var forbidden = await gateway.Post(request, bearer: gateway.Token(scope: "ocr.dispatch"), path: path);
	await AssertError(forbidden, HttpStatusCode.Forbidden, "FORBIDDEN_SERVICE", retryable: false);
	using var uncorrelated = await gateway.Post(request, correlation: [], path: path);
	await AssertErrorShape(uncorrelated, HttpStatusCode.BadRequest, "INVALID_QUERY", retryable: false);
	using var body = JsonDocument.Parse(await uncorrelated.Content.ReadAsStringAsync());
	AssertHeaderMatchesBody(uncorrelated, body.RootElement);
	Assert.Empty(gateway.Search.Requests);
  }

  [Theory]
  [InlineData(HighlightsPath, "not-json", "INVALID_QUERY")]
  [InlineData(HighlightsPath, """{"queryText":"a","rootDocumentIds":[1]}""", "INVALID_MODE")]
  [InlineData(HighlightsPath, """{"mode":"text","queryText":"a","rootDocumentIds":[1]}""", "INVALID_MODE")]
  [InlineData(HighlightsPath, """{"mode":"MORE_LIKE","queryText":"a","rootDocumentIds":[1]}""", "INVALID_MODE")]
  [InlineData(HighlightsPath, """{"mode":"TEXT","rootDocumentIds":[1]}""", "INVALID_QUERY")]
  [InlineData(HighlightsPath, """{"mode":"TEXT","queryText":null,"rootDocumentIds":[1]}""", "INVALID_QUERY")]
  [InlineData(HighlightsPath, """{"mode":"TEXT","queryText":"a"}""", "INVALID_QUERY")]
  [InlineData(HighlightsPath, """{"mode":"TEXT","queryText":"a","rootDocumentIds":null}""", "INVALID_QUERY")]
  [InlineData(HighlightsPath, """{"mode":"TEXT","queryText":"a","rootDocumentIds":[]}""", "INVALID_QUERY")]
  [InlineData(HighlightsPath, """{"mode":"TEXT","queryText":"a","rootDocumentIds":[0]}""", "INVALID_QUERY")]
  [InlineData(HighlightsPath, """{"mode":"TEXT","queryText":"a","rootDocumentIds":[1,1]}""", "INVALID_QUERY")]
  [InlineData(HighlightsPath, """{"mode":"TEXT","queryText":"a","rootDocumentIds":["1"]}""", "INVALID_QUERY")]
  [InlineData(HighlightsPath, """{"mode":"TEXT","queryText":"a","rootDocumentIds":[1],"limit":1}""", "INVALID_QUERY")]
  [InlineData(SuggestionsPath, "[]", "INVALID_QUERY")]
  [InlineData(SuggestionsPath, """{"prefix":"a","limit":1}""", "INVALID_QUERY")]
  [InlineData(SuggestionsPath, """{"limit":1,"viewer":{"unrestricted":true}}""", "INVALID_QUERY")]
  [InlineData(SuggestionsPath, """{"prefix":7,"limit":1,"viewer":{"unrestricted":true}}""", "INVALID_QUERY")]
  [InlineData(SuggestionsPath, """{"prefix":"a","viewer":{"unrestricted":true}}""", "INVALID_QUERY")]
  [InlineData(SuggestionsPath, """{"prefix":"a","limit":0,"viewer":{"unrestricted":true}}""", "INVALID_QUERY")]
  [InlineData(SuggestionsPath, """{"prefix":"a","limit":1001,"viewer":{"unrestricted":true}}""", "INVALID_QUERY")]
  [InlineData(SuggestionsPath, """{"prefix":"a","limit":1,"cursor":"c","viewer":{"unrestricted":true}}""", "INVALID_QUERY")]
  [InlineData(SuggestionsPath, """{"prefix":"a","limit":1,"sessionToken":"s","viewer":{"unrestricted":true}}""", "INVALID_QUERY")]
  [InlineData(SuggestionsPath, """{"prefix":"a","limit":1,"sessionToken":"","cursor":"c","viewer":{"unrestricted":true}}""", "INVALID_QUERY")]
  [InlineData(SuggestionsPath, """{"prefix":"a","limit":1,"sessionToken":null,"cursor":null,"viewer":{"unrestricted":true}}""", "INVALID_QUERY")]
  [InlineData(SuggestionsPath, """{"prefix":"a","limit":1,"mode":"TEXT","viewer":{"unrestricted":true}}""", "INVALID_QUERY")]
  [InlineData(SupportPath, "", "INVALID_QUERY")]
  [InlineData(SupportPath, """{"termToken":"t","limit":1}""", "INVALID_QUERY")]
  [InlineData(SupportPath, """{"sessionToken":"s","limit":1}""", "INVALID_QUERY")]
  [InlineData(SupportPath, """{"sessionToken":"s","termToken":"t"}""", "INVALID_QUERY")]
  [InlineData(SupportPath, """{"sessionToken":"s","termToken":"","limit":1}""", "INVALID_QUERY")]
  [InlineData(SupportPath, """{"sessionToken":"s","termToken":"t","limit":1001}""", "INVALID_QUERY")]
  [InlineData(SupportPath, """{"sessionToken":"s","termToken":"t","limit":1,"cursor":null}""", "INVALID_QUERY")]
  [InlineData(SupportPath, """{"sessionToken":"s","termToken":"t","limit":1,"limit":2}""", "INVALID_QUERY")]
  public async Task Query_requests_outside_the_contract_are_rejected_before_search(string path, string request, string code)
  {
	await using var gateway = await Gateway.Start(_ => Json(HttpStatusCode.OK, Sample(path).Response));
	using var result = await gateway.Post(request, path: path);
	await AssertError(result, HttpStatusCode.BadRequest, code, retryable: false);
	Assert.Empty(gateway.Search.Requests);
  }

  [Theory]
  [InlineData("null")]
  [InlineData("[]")]
  [InlineData("{}")]
  [InlineData("""{"unrestricted":false}""")]
  [InlineData("""{"unrestricted":"true"}""")]
  [InlineData("""{"unrestricted":null}""")]
  [InlineData("""{"unrestricted":true,"userId":1,"groupIds":[]}""")]
  [InlineData("""{"unrestricted":true,"groupIds":[]}""")]
  [InlineData("""{"unrestricted":false,"userId":1,"groupIds":[]}""")]
  [InlineData("""{"unrestricted":true,"unrestricted":true}""")]
  [InlineData("""{"userId":1}""")]
  [InlineData("""{"groupIds":[]}""")]
  [InlineData("""{"userId":0,"groupIds":[]}""")]
  [InlineData("""{"userId":-1,"groupIds":[]}""")]
  [InlineData("""{"userId":1.5,"groupIds":[]}""")]
  [InlineData("""{"userId":"1","groupIds":[]}""")]
  [InlineData("""{"userId":null,"groupIds":[]}""")]
  [InlineData("""{"userId":9223372036854775808,"groupIds":[]}""")]
  [InlineData("""{"userId":1,"groupIds":null}""")]
  [InlineData("""{"userId":1,"groupIds":[0]}""")]
  [InlineData("""{"userId":1,"groupIds":["2"]}""")]
  [InlineData("""{"userId":1,"userId":2,"groupIds":[]}""")]
  [InlineData("""{"userId":1,"groupIds":[],"superuser":true}""")]
  public async Task Invalid_viewers_are_rejected_before_search(string viewer)
  {
	await using var gateway = await Gateway.Start(_ => Json(HttpStatusCode.OK, Sample(SuggestionsPath).Response));
	using var result = await gateway.Post($$"""{"prefix":"a","limit":1,"viewer":{{viewer}}}""", path: SuggestionsPath);
	await AssertError(result, HttpStatusCode.BadRequest, "INVALID_QUERY", retryable: false);
	Assert.Empty(gateway.Search.Requests);
  }

  [Theory]
  [InlineData(1000, HttpStatusCode.OK)]
  [InlineData(1001, HttpStatusCode.BadRequest)]
  public async Task Viewers_accept_at_most_one_thousand_groups(int count, HttpStatusCode status)
  {
	await using var gateway = await Gateway.Start(_ => Json(HttpStatusCode.OK, Sample(SuggestionsPath).Response));
	var ids = string.Join(',', Enumerable.Range(1, count));
	using var result = await gateway.Post(
		$$$"""{"prefix":"a","limit":1,"viewer":{"userId":1,"groupIds":[{{{ids}}}]}}""", path: SuggestionsPath);
	Assert.Equal(status, result.StatusCode);
	Assert.Equal(status == HttpStatusCode.OK ? 1 : 0, gateway.Search.Requests.Count);
  }

  [Theory]
  [InlineData(100, HttpStatusCode.OK)]
  [InlineData(101, HttpStatusCode.BadRequest)]
  public async Task Highlights_accept_at_most_one_hundred_roots(int count, HttpStatusCode status)
  {
	await using var gateway = await Gateway.Start(_ => Json(HttpStatusCode.OK, """{"hits":[]}"""));
	var ids = string.Join(',', Enumerable.Range(1, count));
	using var result = await gateway.Post(
		$$"""{"mode":"TEXT","queryText":"a","rootDocumentIds":[{{ids}}]}""", path: HighlightsPath);
	Assert.Equal(status, result.StatusCode);
	Assert.Equal(status == HttpStatusCode.OK ? 1 : 0, gateway.Search.Requests.Count);
  }

  // The suggestion operations only declare INVALID_QUERY and INVALID_CURSOR for a 400.
  [Theory]
  [InlineData(HighlightsPath, "QUERY_TOO_LONG")]
  [InlineData(SuggestionsPath, "INVALID_QUERY")]
  [InlineData(SupportPath, "INVALID_QUERY")]
  public async Task Oversized_query_input_is_rejected_with_a_code_the_operation_declares(string path, string code)
  {
	await using var gateway = await Gateway.Start(_ => Json(HttpStatusCode.OK, Sample(path).Response));
	var longText = new string('a', 4097);
	var overlong = path switch
	{
	  HighlightsPath => $$"""{"mode":"TEXT","queryText":"{{longText}}","rootDocumentIds":[1]}""",
	  SuggestionsPath => $$$"""{"prefix":"{{{longText}}}","limit":1,"viewer":{"unrestricted":true}}""",
	  _ => $$"""{"sessionToken":"s","termToken":"{{longText}}","limit":1}"""
	};

	using var field = await gateway.Post(overlong, path: path);
	await AssertError(field, HttpStatusCode.BadRequest, code, retryable: false);
	foreach (var chunked in new[] { false, true })
	{
	  using var padded = await gateway.Post(Sample(path).Request + new string(' ', 200_000), chunked: chunked, path: path);
	  await AssertError(padded, HttpStatusCode.BadRequest, code, retryable: false);
	}
	Assert.Empty(gateway.Search.Requests);
  }

  [Theory]
  [InlineData(HighlightsPath, 400, "INVALID_DATE", 400, "INVALID_DATE", false)]
  [InlineData(HighlightsPath, 400, "INVALID_CURSOR", 500, "INTERNAL_ERROR", false)]
  [InlineData(HighlightsPath, 410, "CURSOR_EXPIRED", 500, "INTERNAL_ERROR", false)]
  [InlineData(HighlightsPath, 401, "UNAUTHENTICATED_SERVICE", 503, "SERVICE_UNAVAILABLE", false)]
  [InlineData(HighlightsPath, 503, "SERVICE_UNAVAILABLE", 503, "SERVICE_UNAVAILABLE", true)]
  [InlineData(SuggestionsPath, 400, "INVALID_CURSOR", 400, "INVALID_CURSOR", false)]
  [InlineData(SuggestionsPath, 400, "INVALID_DATE", 500, "INTERNAL_ERROR", false)]
  [InlineData(SuggestionsPath, 410, "CURSOR_EXPIRED", 410, "CURSOR_EXPIRED", false)]
  [InlineData(SuggestionsPath, 429, "OVERLOADED", 429, "OVERLOADED", true)]
  [InlineData(SupportPath, 410, "CURSOR_EXPIRED", 410, "CURSOR_EXPIRED", false)]
  [InlineData(SupportPath, 403, "FORBIDDEN_SERVICE", 503, "SERVICE_UNAVAILABLE", false)]
  [InlineData(SupportPath, 504, "TIMEOUT", 504, "TIMEOUT", true)]
  public async Task Query_route_errors_become_canonical_errors_without_remote_text(
	  string path, int remoteStatus, string remoteCode, int status, string code, bool retryable)
  {
	await using var gateway = await Gateway.Start(_ => Json((HttpStatusCode)remoteStatus,
		$$"""{"code":"{{remoteCode}}","message":"remote private text","retryable":true,"correlationId":"{{Correlation}}"}"""));
	using var result = await gateway.Post(Sample(path).Request, path: path);
	await AssertError(result, (HttpStatusCode)status, code, retryable);
  }

  [Theory]
  [InlineData(HighlightsPath)]
  [InlineData(SuggestionsPath)]
  [InlineData(SupportPath)]
  public async Task Query_route_failures_are_never_an_empty_success(string path)
  {
	var transport = false;
	await using var gateway = await Gateway.Start(_ => transport
		? throw new HttpRequestException("private transport detail")
		: Json(HttpStatusCode.OK, "{}"));

	using var invalid = await gateway.Post(Sample(path).Request, path: path);
	await AssertError(invalid, HttpStatusCode.InternalServerError, "INTERNAL_ERROR", retryable: false);
	transport = true;
	using var unreachable = await gateway.Post(Sample(path).Request, path: path);
	await AssertError(unreachable, HttpStatusCode.ServiceUnavailable, "SERVICE_UNAVAILABLE", retryable: false);
  }
}
