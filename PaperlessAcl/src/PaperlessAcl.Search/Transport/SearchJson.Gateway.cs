using System.Text.Json;

namespace PaperlessAcl.Search.Transport;

/// <summary>An inbound candidates request outside the contract, carrying its canonical 400 code.</summary>
internal sealed class SearchRequestRejectedException(string code) : Exception
{
  internal string Code { get; } = code;
}

/// <summary>Server side of the candidates contract: the mirror of the request writer and response reader.</summary>
internal static partial class SearchJson
{
  internal static SearchCandidatesRequest ReadCandidatesRequest(string json)
  {
	try
	{
	  using var document = JsonDocument.Parse(json);
	  var root = document.RootElement;
	  Object(root, "mode", "queryText", "seedRootDocumentId", "limit", "cursor", "sort");
	  var mode = ReadMode(root);
	  string? query = null;
	  if (root.TryGetProperty("queryText", out var queryText))
	  {
		query = Text(queryText);
		if (query.EnumerateRunes().Count() > 4096) throw new SearchRequestRejectedException("QUERY_TOO_LONG");
	  }
	  long? seed = root.TryGetProperty("seedRootDocumentId", out var seedId) ? Integer(seedId, 1) : null;
	  var limit = (int)Math.Min(Integer(Required(root, "limit"), 1), int.MaxValue);
	  var cursor = root.TryGetProperty("cursor", out var token) ? Token(token) : null;
	  var sort = root.TryGetProperty("sort", out var order) ? ReadSort(order) : null;
	  return new(mode, limit, query, seed, cursor, sort);
	}
	catch (Exception error) when (error is JsonException or ArgumentException or InvalidOperationException)
	{
	  throw new SearchRequestRejectedException("INVALID_QUERY");
	}
  }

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
	writer.WriteBoolean("hasMore", response.HasMore);
	writer.WriteString("nextCursor", response.NextCursor);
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

  private static SearchMode ReadMode(JsonElement root)
  {
	if (root.TryGetProperty("mode", out var value) && value.ValueKind == JsonValueKind.String)
	  foreach (var mode in Enum.GetValues<SearchMode>())
		if (value.ValueEquals(Mode(mode))) return mode;
	throw new SearchRequestRejectedException("INVALID_MODE");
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
