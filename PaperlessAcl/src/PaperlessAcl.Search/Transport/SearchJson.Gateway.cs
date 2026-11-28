using System.Text.Json;

namespace PaperlessAcl.Search.Transport;

/// <summary>An inbound query request outside the contract, carrying its canonical 400 code.</summary>
internal sealed class SearchRequestRejectedException(string code) : Exception
{
  internal string Code { get; } = code;
}

/// <summary>Server side of the query contract: the mirror of the request writers and response readers.</summary>
internal static partial class SearchJson
{
  internal static SearchCandidatesRequest ReadCandidatesRequest(string json) => ReadRequest(json, root =>
  {
	Object(root, "mode", "queryText", "seedRootDocumentId", "limit", "cursor", "sort");
	var mode = ReadMode(root);
	var query = root.TryGetProperty("queryText", out var queryText) ? QueryText(queryText) : null;
	long? seed = root.TryGetProperty("seedRootDocumentId", out var seedId) ? Integer(seedId, 1) : null;
	var limit = ReadLimit(root);
	var cursor = OptionalToken(root, "cursor");
	var sort = root.TryGetProperty("sort", out var order) ? ReadSort(order) : null;
	return new SearchCandidatesRequest(mode, limit, query, seed, cursor, sort);
  });

  internal static GetHighlightsRequest ReadHighlightsRequest(string json) => ReadRequest(json, root =>
  {
	Object(root, "mode", "queryText", "rootDocumentIds");
	var mode = ReadMode(root);
	// The highlights contract has no MORE_LIKE variant.
	if (mode == SearchMode.MoreLike) throw new SearchRequestRejectedException("INVALID_MODE");
	return new GetHighlightsRequest(mode, QueryText(Required(root, "queryText")),
		Array(root, "rootDocumentIds", item => Integer(item, 1)));
  });

  internal static SuggestTermsRequest ReadSuggestTermsRequest(string json) => ReadRequest(json, root =>
  {
	Object(root, "prefix", "limit", "viewer", "sessionToken", "cursor");
	return new SuggestTermsRequest(Text(Required(root, "prefix")), ReadLimit(root),
		ReadViewer(Required(root, "viewer")), root.TryGetProperty("sessionToken", out var session) ? SessionToken(session) : null, OptionalToken(root, "cursor"));
  });

  internal static SuggestionSupportRequest ReadSupportRequest(string json) => ReadRequest(json, root =>
  {
	Object(root, "sessionToken", "termToken", "limit", "cursor");
	return new SuggestionSupportRequest(SessionToken(Required(root, "sessionToken")), Token(Required(root, "termToken")),
		ReadLimit(root), OptionalToken(root, "cursor"));
  });

  internal static string Serialize(SearchCandidatesResponse response) => Write(writer =>
  {
	writer.WriteStartArray("hits");
	foreach (var hit in response.Hits)
	{
	  writer.WriteStartObject();
	  writer.WriteNumber("rootDocumentId", hit.RootDocumentId);
	  writer.WriteNumber("candidateRank", hit.CandidateRank);
	  if (hit.Score is { } score) writer.WriteNumber("score", score);
	  writer.WriteEndObject();
	}
	writer.WriteEndArray();
	WritePage(writer, response.HasMore, response.NextCursor);
	if (response.CandidateCount is { } count)
	{
	  writer.WriteStartObject("candidateCount");
	  writer.WriteNumber("value", count.Value);
	  writer.WriteString("relation", count.Relation switch
	  {
		CandidateCountRelation.Exact => "EXACT",
		CandidateCountRelation.AtLeast => "AT_LEAST",
		_ => throw new ArgumentOutOfRangeException(nameof(response))
	  });
	  writer.WriteEndObject();
	}
  });

  internal static string Serialize(GetHighlightsResponse response) => Write(writer =>
  {
	writer.WriteStartArray("hits");
	foreach (var hit in response.Hits)
	{
	  writer.WriteStartObject();
	  writer.WriteNumber("rootDocumentId", hit.RootDocumentId);
	  writer.WriteStartObject("highlights");
	  Optional(writer, "content", hit.Highlights.Content);
	  Optional(writer, "notes", hit.Highlights.Notes);
	  writer.WriteEndObject();
	  writer.WriteEndObject();
	}
	writer.WriteEndArray();
  });

  internal static string Serialize(SuggestTermsResponse response) => Write(writer =>
  {
	writer.WriteString("sessionToken", response.SessionToken);
	writer.WriteString("expiresAt", response.ExpiresAt);
	writer.WriteStartArray("suggestions");
	foreach (var suggestion in response.Suggestions)
	{
	  writer.WriteStartObject();
	  writer.WriteString("term", suggestion.Term);
	  writer.WriteString("termToken", suggestion.TermToken);
	  writer.WriteNumber("documentCount", suggestion.DocumentCount);
	  writer.WriteEndObject();
	}
	writer.WriteEndArray();
	WritePage(writer, response.HasMore, response.NextCursor);
  });

  internal static string Serialize(SuggestionSupportResponse response) => Write(writer =>
  {
	WriteIds(writer, "rootDocumentIds", response.RootDocumentIds);
	WritePage(writer, response.HasMore, response.NextCursor);
  });

  /// <summary>Parses one inbound request; anything the contract does not allow is a 400 rejection.</summary>
  private static T ReadRequest<T>(string json, Func<JsonElement, T> read)
  {
	try
	{
	  using var document = JsonDocument.Parse(json);
	  return read(document.RootElement);
	}
	catch (Exception error) when (error is JsonException or ArgumentException or InvalidOperationException)
	{
	  throw new SearchRequestRejectedException("INVALID_QUERY");
	}
  }

  private static string QueryText(JsonElement value)
  {
	var query = Text(value);
	if (query.EnumerateRunes().Count() > 4096) throw new SearchRequestRejectedException("QUERY_TOO_LONG");
	return query;
  }

  // The request models enforce the upper bound; the clamp only avoids an overflowing cast.
  private static int ReadLimit(JsonElement root) =>
	  (int)Math.Min(Integer(Required(root, "limit"), 1), int.MaxValue);

  private static string? OptionalToken(JsonElement root, string name) =>
	  root.TryGetProperty(name, out var value) ? Token(value) : null;

  private static void WritePage(Utf8JsonWriter writer, bool hasMore, string? nextCursor)
  {
	writer.WriteBoolean("hasMore", hasMore);
	writer.WriteString("nextCursor", nextCursor);
  }

  private static SearchMode ReadMode(JsonElement root)
  {
	if (root.TryGetProperty("mode", out var value) && value.ValueKind == JsonValueKind.String)
	  foreach (var mode in Enum.GetValues<SearchMode>())
		if (value.ValueEquals(Mode(mode))) return mode;
	throw new SearchRequestRejectedException("INVALID_MODE");
  }

  // Exactly one form: {"unrestricted": true}, or userId with groupIds.
  private static SearchViewer ReadViewer(JsonElement value)
  {
	if (value.TryGetProperty("unrestricted", out var unrestricted))
	{
	  Object(value, "unrestricted");
	  return unrestricted.ValueKind == JsonValueKind.True ? SearchViewer.Unrestricted : throw Invalid("unrestricted");
	}
	Object(value, "userId", "groupIds");
	return new SearchViewer(Integer(Required(value, "userId"), 1),
		Array(value, "groupIds", item => Integer(item, 1)));
  }

  private static SearchSort ReadSort(JsonElement value)
  {
	Object(value, "field", "direction");
	var field = Text(Required(value, "field"));
	var direction = Text(Required(value, "direction"));
	// Single throws InvalidOperationException for an unknown name, reported as INVALID_QUERY.
	return new(
		Enum.GetValues<SearchSortField>().Single(item => SortField(item) == field),
		Enum.GetValues<SearchSortDirection>().Single(item => SortDirection(item) == direction));
  }
}
