using System.Text.Json;
using System.Text.Json.Nodes;
using PaperlessAcl.Search;
using PaperlessAcl.Search.Transport;

namespace PaperlessAcl.Tests;

public sealed class SearchJsonTests
{
    private const string Candidates = """{"hits":[{"rootDocumentId":9223372036854775807,"candidateRank":51},{"rootDocumentId":42,"candidateRank":52,"score":-2.4}],"hasMore":true,"nextCursor":"opaque /+=","candidateCount":{"value":9223372036854775807,"relation":"AT_LEAST"}}""";
    private const string Suggestions = """{"sessionToken":"session /+=","expiresAt":"2030-01-01T12:05:00Z","suggestions":[{"term":"invoice","termToken":"term /+=","documentCount":9223372036854775807}],"hasMore":false,"nextCursor":null}""";
    private const string Support = """{"rootDocumentIds":[9223372036854775807,42],"hasMore":false,"nextCursor":null}""";
    private const string Highlights = """{"hits":[{"rootDocumentId":9223372036854775807,"highlights":{"content":"","notes":"<em>invoice</em>"}},{"rootDocumentId":42,"highlights":{}}]}""";

    [Theory]
    [InlineData(SearchMode.Text, "TEXT")]
    [InlineData(SearchMode.Title, "TITLE")]
    [InlineData(SearchMode.Advanced, "ADVANCED")]
    public void TextRequests_UseCanonicalProperties(SearchMode mode, string wire)
    {
        var request = JsonNode.Parse(SearchJson.Serialize(new SearchCandidatesRequest(mode, 25, "invoice")))!.AsObject();
        Assert.Equal(3, request.Count);
        Assert.Equal(wire, request["mode"]!.GetValue<string>());
        Assert.Equal("invoice", request["queryText"]!.GetValue<string>());
        Assert.Equal(25, request["limit"]!.GetValue<int>());
        var highlights = JsonNode.Parse(SearchJson.Serialize(new GetHighlightsRequest(mode, "", [long.MaxValue, 42])))!.AsObject();
        Assert.Equal(3, highlights.Count);
        Assert.Equal(wire, highlights["mode"]!.GetValue<string>());
        Assert.Equal("", highlights["queryText"]!.GetValue<string>());
        Assert.Equal(long.MaxValue, highlights["rootDocumentIds"]![0]!.GetValue<long>());
    }

    [Fact]
    public void MoreLike_UsesNumericSeedAndOpaqueCursorOnly()
    {
        var node = JsonNode.Parse(SearchJson.Serialize(new SearchCandidatesRequest(SearchMode.MoreLike, 50,
            seedRootDocumentId: long.MaxValue, cursor: "cursor /+=\U00010400")))!.AsObject();
        Assert.Equal(4, node.Count);
        Assert.Equal("MORE_LIKE", node["mode"]!.GetValue<string>());
        Assert.Equal(long.MaxValue, node["seedRootDocumentId"]!.GetValue<long>());
        Assert.Equal("cursor /+=\U00010400", node["cursor"]!.GetValue<string>());
        Assert.False(node.ContainsKey("queryText"));
        Assert.False(node.ContainsKey("sort"));
    }

    [Theory]
    [InlineData(SearchSortField.Relevance, "RELEVANCE")]
    [InlineData(SearchSortField.Created, "CREATED")]
    [InlineData(SearchSortField.Added, "ADDED")]
    [InlineData(SearchSortField.Modified, "MODIFIED")]
    [InlineData(SearchSortField.ArchiveSerialNumber, "ARCHIVE_SERIAL_NUMBER")]
    [InlineData(SearchSortField.PageCount, "PAGE_COUNT")]
    [InlineData(SearchSortField.NumNotes, "NUM_NOTES")]
    public void Sorts_HaveExplicitWireValues(SearchSortField field, string wire)
    {
        foreach (var (direction, expected) in new[] { (SearchSortDirection.Asc, "ASC"), (SearchSortDirection.Desc, "DESC") })
        {
            var node = JsonNode.Parse(SearchJson.Serialize(new SearchCandidatesRequest(SearchMode.Text, 1, "",
                sort: new(field, direction))))!;
            Assert.Equal(wire, node["sort"]!["field"]!.GetValue<string>());
            Assert.Equal(expected, node["sort"]!["direction"]!.GetValue<string>());
        }
    }

    [Fact]
    public void SuggestionAndSupportRequests_PreserveTokensAndOmitAbsentFields()
    {
        var first = JsonNode.Parse(SearchJson.Serialize(new SuggestTermsRequest("invo", 10, SearchViewer.Unrestricted)))!.AsObject();
        Assert.Equal(3, first.Count);
        Assert.True(JsonNode.DeepEquals(JsonNode.Parse("""{"unrestricted":true}"""), first["viewer"]));
        Assert.Equal("invo", first["prefix"]!.GetValue<string>());
        Assert.Equal(10, first["limit"]!.GetValue<int>());
        var next = JsonNode.Parse(SearchJson.Serialize(new SuggestTermsRequest("invo", 10, new(3, [7, long.MaxValue]),
            "session /+=", "cursor \U00010400")))!.AsObject();
        Assert.Equal(5, next.Count);
        Assert.True(JsonNode.DeepEquals(JsonNode.Parse("""{"userId":3,"groupIds":[7,9223372036854775807]}"""), next["viewer"]));
        var ungrouped = JsonNode.Parse(SearchJson.Serialize(new SuggestTermsRequest("", 1, new(3, []))))!;
        Assert.True(JsonNode.DeepEquals(JsonNode.Parse("""{"userId":3,"groupIds":[]}"""), ungrouped["viewer"]));
        Assert.Equal("session /+=", next["sessionToken"]!.GetValue<string>());
        Assert.Equal("cursor \U00010400", next["cursor"]!.GetValue<string>());
        var support = JsonNode.Parse(SearchJson.Serialize(new SuggestionSupportRequest("session", "term /+=", 1)))!.AsObject();
        Assert.Equal(3, support.Count);
        Assert.Equal("term /+=", support["termToken"]!.GetValue<string>());
        var continued = JsonNode.Parse(SearchJson.Serialize(new SuggestionSupportRequest("session", "term", 1, "cursor")))!;
        Assert.Equal("cursor", continued["cursor"]!.GetValue<string>());
    }

    [Fact]
    public void Responses_PreserveValuesOrderRanksAndAbsence()
    {
        var result = SearchJson.ReadCandidates(Candidates);
        Assert.Equal(new long[] { long.MaxValue, 42 }, result.Hits.Select(x => x.RootDocumentId));
        Assert.Equal(new long[] { 51, 52 }, result.Hits.Select(x => x.CandidateRank));
        Assert.Null(result.Hits[0].Score);
        Assert.Equal(-2.4, result.Hits[1].Score);
        Assert.Equal(new CandidateCount(long.MaxValue, CandidateCountRelation.AtLeast), result.CandidateCount);
        Assert.True(result.HasMore);
        Assert.Equal("opaque /+=", result.NextCursor);
        var suggestions = SearchJson.ReadSuggestions(Suggestions);
        Assert.Equal("session /+=", suggestions.SessionToken);
        Assert.Equal(new DateTimeOffset(2030, 1, 1, 12, 5, 0, TimeSpan.Zero), suggestions.ExpiresAt);
        Assert.Equal(new TermSuggestion("invoice", "term /+=", long.MaxValue), Assert.Single(suggestions.Suggestions));
        Assert.False(suggestions.HasMore);
        Assert.Null(suggestions.NextCursor);
        var support = SearchJson.ReadSupport(Support);
        Assert.Equal(new long[] { long.MaxValue, 42 }, support.RootDocumentIds);
        Assert.False(support.HasMore);
        Assert.Null(support.NextCursor);
        var highlights = SearchJson.ReadHighlights(Highlights);
        Assert.Equal(new long[] { long.MaxValue, 42 }, highlights.Hits.Select(x => x.RootDocumentId));
        Assert.Equal("", highlights.Hits[0].Highlights.Content);
        Assert.Equal("<em>invoice</em>", highlights.Hits[0].Highlights.Notes);
        Assert.Null(highlights.Hits[1].Highlights.Content);
        Assert.Null(highlights.Hits[1].Highlights.Notes);
    }

    [Fact]
    public void EmptyResultsAndOptionalCount_AreValid()
    {
        const string empty = """{"hits":[],"hasMore":false,"nextCursor":null}""";
        var result = SearchJson.ReadCandidates(empty);
        Assert.Empty(result.Hits);
        Assert.Null(result.CandidateCount);
        Assert.Null(result.NextCursor);
        var counted = SearchJson.ReadCandidates(empty.Replace("\"hits\":[]", "\"hits\":[],\"candidateCount\":{\"value\":0,\"relation\":\"EXACT\"}"));
        Assert.Equal(new CandidateCount(0, CandidateCountRelation.Exact), counted.CandidateCount);
        Assert.Empty(SearchJson.ReadHighlights("{\"hits\":[]}").Hits);
        Assert.Empty(SearchJson.ReadSupport(Support.Replace("9223372036854775807,42", "")).RootDocumentIds);
        var node = JsonNode.Parse(Suggestions)!;
        node["suggestions"] = new JsonArray();
        Assert.Empty(SearchJson.ReadSuggestions(node.ToJsonString()).Suggestions);
    }

    // Mutate every object level: required properties cannot disappear/be null;
    // all objects reject extra fields. Optional non-nullable properties are tested too.
    public static IEnumerable<object[]> InvalidObjects()
    {
        foreach (var (operation, json, path, required, optional) in new[]
        {
            (0, Candidates, "", "hits hasMore nextCursor", "candidateCount"),
            (0, Candidates, "hits/0", "rootDocumentId candidateRank", "score"),
            (0, Candidates, "candidateCount", "value relation", ""),
            (1, Suggestions, "", "sessionToken expiresAt suggestions hasMore", ""),
            (1, Suggestions, "suggestions/0", "term termToken documentCount", ""),
            (2, Support, "", "rootDocumentIds hasMore", ""),
            (3, Highlights, "", "hits", ""),
            (3, Highlights, "hits/0", "rootDocumentId highlights", ""),
            (3, Highlights, "hits/0/highlights", "", "content notes")
        })
        {
            foreach (var name in required.Split(' ', StringSplitOptions.RemoveEmptyEntries))
            {
                var root = JsonNode.Parse(json)!;
                At(root, path).Remove(name);
                yield return [operation, root.ToJsonString()];
            }
            foreach (var name in (required + " " + optional).Split(' ', StringSplitOptions.RemoveEmptyEntries))
            {
                var root = JsonNode.Parse(json)!;
                At(root, path)[name] = null;
                yield return [operation, root.ToJsonString()];
            }
            var unknown = JsonNode.Parse(json)!;
            At(unknown, path)["unexpected"] = true;
            yield return [operation, unknown.ToJsonString()];
        }
        foreach (var operation in Enumerable.Range(0, 4))
        foreach (var json in new[] { "{", "null", "[]", "{}", "{\"hits\":[],\"hits\":[]}", "{\"hits\":[],}" })
        {
            // Removing the required highlights hits property already produces this case.
            if (operation == 3 && json == "{}") continue;
            yield return [operation, json];
        }
    }

    private static JsonObject At(JsonNode node, string path)
    {
        foreach (var part in path.Split('/', StringSplitOptions.RemoveEmptyEntries))
            node = node is JsonArray array ? array[int.Parse(part)]! : node[part]!;
        return node.AsObject();
    }

    [Theory]
    [MemberData(nameof(InvalidObjects))]
    public void InvalidStructure_IsRejected(int operation, string json) =>
        Assert.ThrowsAny<JsonException>(() => Read(operation, json));

    private static object Read(int operation, string json) => operation switch
    {
        0 => SearchJson.ReadCandidates(json), 1 => SearchJson.ReadSuggestions(json),
        2 => SearchJson.ReadSupport(json), _ => SearchJson.ReadHighlights(json)
    };

    [Theory]
    [InlineData("0")]
    [InlineData("-1")]
    [InlineData("1.01")]
    [InlineData("1.00000000000000000000000000000000001")]
    [InlineData("9223372036854775808")]
    [InlineData("1e1000")]
    [InlineData("\"42\"")]
    [InlineData("null")]
    public void InvalidIdsAndRanks_AreRejected(string number)
    {
        var candidates = JsonNode.Parse(Candidates)!;
        candidates["hits"]![0]!["rootDocumentId"] = JsonNode.Parse(number);
        Assert.ThrowsAny<JsonException>(() => SearchJson.ReadCandidates(candidates.ToJsonString()));

        var rankedCandidates = JsonNode.Parse(Candidates)!;
        rankedCandidates["hits"]![0]!["candidateRank"] = JsonNode.Parse(number);
        Assert.ThrowsAny<JsonException>(() => SearchJson.ReadCandidates(rankedCandidates.ToJsonString()));

        var support = JsonNode.Parse(Support)!;
        support["rootDocumentIds"]![0] = JsonNode.Parse(number);
        Assert.ThrowsAny<JsonException>(() => SearchJson.ReadSupport(support.ToJsonString()));

        var suggestions = JsonNode.Parse(Suggestions)!;
        suggestions["suggestions"]![0]!["documentCount"] = JsonNode.Parse(number);
        Assert.ThrowsAny<JsonException>(() => SearchJson.ReadSuggestions(suggestions.ToJsonString()));

        var highlights = JsonNode.Parse(Highlights)!;
        highlights["hits"]![0]!["rootDocumentId"] = JsonNode.Parse(number);
        Assert.ThrowsAny<JsonException>(() => SearchJson.ReadHighlights(highlights.ToJsonString()));
    }

    [Theory]
    [InlineData("42.0", 42L)]
    [InlineData("4.2e1", 42L)]
    [InlineData("9223372036854775807.000", long.MaxValue)]
    [InlineData("9007199254740993", 9007199254740993L)]
    public void IntegralNumbers_AreParsedWithoutFloatingPointLoss(string number, long expected) =>
        Assert.Equal(expected, SearchJson.ReadSupport(Support.Replace("9223372036854775807,42", number)).RootDocumentIds[0]);

    [Fact]
    public void InvalidScoresCountsAndDuplicates_AreRejected()
    {
        foreach (var score in new[] { "null", "\"2.4\"", "1e999", "1e-999", "true" })
            Assert.ThrowsAny<JsonException>(() => SearchJson.ReadCandidates(Candidates.Replace("-2.4", score)));
        foreach (var count in new[] { "-1", "0.5", "9223372036854775808", "null", "\"2\"" })
            Assert.ThrowsAny<JsonException>(() => SearchJson.ReadCandidates(Candidates.Replace("\"value\":9223372036854775807", "\"value\":" + count)));
        Assert.ThrowsAny<JsonException>(() => SearchJson.ReadCandidates(Candidates.Replace("AT_LEAST", "exact")));
        Assert.ThrowsAny<JsonException>(() => SearchJson.ReadSupport(Support.Replace("9223372036854775807", "42")));
    }

    [Theory]
    [InlineData(0, Candidates)]
    [InlineData(1, Suggestions)]
    [InlineData(2, Support)]
    public void Pagination_RequiresNullableCursorAndConsistentBoolean(int operation, string json)
    {
        foreach (var (more, cursor) in new (JsonNode?, JsonNode?)[]
        {
            (true, null), (false, "token"), (true, ""), ("true", "token"), (null, null), (true, 1)
        })
        {
            var node = JsonNode.Parse(json)!;
            node["hasMore"] = more;
            node["nextCursor"] = cursor;
            Assert.ThrowsAny<JsonException>(() => Read(operation, node.ToJsonString()));
        }
        var missing = JsonNode.Parse(json)!.AsObject();
        missing.Remove("nextCursor");
        Assert.ThrowsAny<JsonException>(() => Read(operation, missing.ToJsonString()));
    }

    [Fact]
    public void Tokens_CountUnicodeCodePointsAndRemainOpaque()
    {
        var token = string.Concat(Enumerable.Repeat("\U00010400", 4096));
        var node = JsonNode.Parse(Suggestions)!;
        node["sessionToken"] = token;
        Assert.Equal(token, SearchJson.ReadSuggestions(node.ToJsonString()).SessionToken);
        foreach (var invalid in new[] { "", string.Concat(Enumerable.Repeat("\U00010400", 32768)) + "a" })
        {
            node = JsonNode.Parse(Suggestions)!;
            node["sessionToken"] = invalid;
            Assert.ThrowsAny<JsonException>(() => SearchJson.ReadSuggestions(node.ToJsonString()));
        }
        node = JsonNode.Parse(Suggestions)!;
        node["suggestions"]![0]!["termToken"] = token + "a";
        Assert.ThrowsAny<JsonException>(() => SearchJson.ReadSuggestions(node.ToJsonString()));
        node = JsonNode.Parse(Suggestions)!;
        node["suggestions"]![0]!["term"] = "";
        Assert.ThrowsAny<JsonException>(() => SearchJson.ReadSuggestions(node.ToJsonString()));
    }

    [Theory]
    [InlineData(4097)]
    [InlineData(32768)]
    public void SessionTokensArePreservedAcrossRequestAndResponse(int length)
    {
        var token = new string('s', length);
        var viewer = SearchViewer.Unrestricted;
        var suggest = new SuggestTermsRequest("in", 1, viewer, token, "cursor");
        var support = new SuggestionSupportRequest(token, "term", 1, "cursor");
        Assert.Equal(token, SearchJson.ReadSuggestTermsRequest(SearchJson.Serialize(suggest)).SessionToken);
        Assert.Equal(token, SearchJson.ReadSupportRequest(SearchJson.Serialize(support)).SessionToken);
        var response = JsonNode.Parse(Suggestions)!;
        response["sessionToken"] = token;
        Assert.Equal(token, SearchJson.ReadSuggestions(response.ToJsonString()).SessionToken);
        Assert.ThrowsAny<ArgumentException>(() => new SuggestTermsRequest("in", 1, viewer, token, new string('c', 4097)));
        Assert.ThrowsAny<ArgumentException>(() => new SuggestionSupportRequest(token, new string('t', 4097), 1));
    }

    [Fact]
    public void SessionTokenAboveMaximumIsRejected()
    {
        var token = new string('s', 32769);
        Assert.ThrowsAny<ArgumentException>(() => new SuggestionSupportRequest(token, "term", 1));
        var response = JsonNode.Parse(Suggestions)!;
        response["sessionToken"] = token;
        Assert.ThrowsAny<JsonException>(() => SearchJson.ReadSuggestions(response.ToJsonString()));
    }

    [Fact]
    public void ContinuationResponses_PreserveOpaqueTokensAndEnforceCursorLength()
    {
        foreach (var (operation, json) in new[] { (0, Candidates), (1, Suggestions), (2, Support) })
        {
            var node = JsonNode.Parse(json)!;
            node["hasMore"] = true;
            node["nextCursor"] = " untouched /+=\U00010400 ";
            var result = Read(operation, node.ToJsonString());
            var cursor = result switch
            {
                SearchCandidatesResponse candidates => candidates.NextCursor,
                SuggestTermsResponse suggestions => suggestions.NextCursor,
                SuggestionSupportResponse support => support.NextCursor,
                _ => throw new InvalidOperationException()
            };
            Assert.Equal(" untouched /+=\U00010400 ", cursor);
            node["nextCursor"] = new string('a', 4097);
            Assert.ThrowsAny<JsonException>(() => Read(operation, node.ToJsonString()));
        }
    }

    [Theory]
    [InlineData("2030-01-01")]
    [InlineData("2030-01-01T12:05:00")]
    [InlineData("2030-02-30T12:05:00Z")]
    [InlineData("2030-01-01 12:05:00Z")]
    [InlineData("2030-01-01T12:05:00.12345678Z")]
    [InlineData("2016-12-31T23:59:60Z")]
    public void InvalidOrUnrepresentableDates_AreRejected(string date) =>
        Assert.ThrowsAny<JsonException>(() => SearchJson.ReadSuggestions(Suggestions.Replace("2030-01-01T12:05:00Z", date)));

    [Theory]
    [InlineData("2030-01-01t12:05:00z")]
    [InlineData("2030-01-01T08:05:00-04:00")]
    public void Rfc3339Dates_RetainInstant(string date) =>
        Assert.Equal(new DateTimeOffset(2030, 1, 1, 12, 5, 0, TimeSpan.Zero),
            SearchJson.ReadSuggestions(Suggestions.Replace("2030-01-01T12:05:00Z", date)).ExpiresAt);
}
