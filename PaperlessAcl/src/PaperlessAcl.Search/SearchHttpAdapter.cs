using System.Net;
using System.Text;
using System.Text.Json;
using PaperlessAcl.Search.Transport;

namespace PaperlessAcl.Search;

/// <summary>Canonical query HTTP boundary. The caller owns and configures HttpClient.</summary>
public sealed class SearchHttpAdapter : ISearchAclAdapter
{
    private readonly HttpClient _client;

    private readonly SearchHttpOptions _options;
    private readonly TimeProvider _timeProvider;

    public SearchHttpAdapter(HttpClient client, SearchHttpOptions? options = null, TimeProvider? timeProvider = null)
    {
        ArgumentNullException.ThrowIfNull(client);
        if (client.BaseAddress is null)
            throw new ArgumentException("Search HttpClient requires a BaseAddress.", nameof(client));
        if (client.Timeout != Timeout.InfiniteTimeSpan)
            throw new ArgumentException("Set HttpClient.Timeout to InfiniteTimeSpan; the adapter owns the deadline.", nameof(client));
        _client = client;
        _options = options ?? new SearchHttpOptions();
        _timeProvider = timeProvider ?? TimeProvider.System;
    }

    public Task<SearchResult<SearchCandidatesResponse>> SearchCandidatesAsync(
        SearchCandidatesRequest request, Guid correlationId, CancellationToken ct = default) =>
        SendAsync<SearchCandidatesRequest, SearchCandidatesResponse>(request, "/api/v1/search/candidates",
            SearchJson.Serialize, SearchJson.ReadCandidates, correlationId, ct);

    public Task<SearchResult<SuggestTermsResponse>> SuggestTermsAsync(
        SuggestTermsRequest request, Guid correlationId, CancellationToken ct = default) =>
        SendAsync<SuggestTermsRequest, SuggestTermsResponse>(request, "/api/v1/search/suggestions",
            SearchJson.Serialize, SearchJson.ReadSuggestions, correlationId, ct);

    public Task<SearchResult<SuggestionSupportResponse>> GetSuggestionSupportAsync(
        SuggestionSupportRequest request, Guid correlationId, CancellationToken ct = default) =>
        SendAsync<SuggestionSupportRequest, SuggestionSupportResponse>(request, "/api/v1/search/suggestions/supporting-documents",
            SearchJson.Serialize, SearchJson.ReadSupport, correlationId, ct);

    public Task<SearchResult<GetHighlightsResponse>> GetHighlightsAsync(
        GetHighlightsRequest request, Guid correlationId, CancellationToken ct = default) =>
        SendAsync<GetHighlightsRequest, GetHighlightsResponse>(request, "/api/v1/search/highlights",
            SearchJson.Serialize, SearchJson.ReadHighlights, correlationId, ct);

    private async Task<SearchResult<TResponse>> SendAsync<TRequest, TResponse>(
        TRequest request, string path, Func<TRequest, string> serialize, Func<string, TResponse> read,
        Guid correlationId, CancellationToken ct)
    {
        ArgumentNullException.ThrowIfNull(request);
        ct.ThrowIfCancellationRequested();
        using var message = new HttpRequestMessage(HttpMethod.Post, path)
        {
            Content = new StringContent(serialize(request), Encoding.UTF8, "application/json")
        };
        message.Headers.Add("X-Correlation-Id", correlationId.ToString("D"));
        using var deadline = new CancellationTokenSource(_options.RequestTimeout, _timeProvider);
        using var linked = CancellationTokenSource.CreateLinkedTokenSource(ct, deadline.Token);
        var token = linked.Token;
        HttpStatusCode? status = null;
        try
        {
            using var response = await _client.SendAsync(message, HttpCompletionOption.ResponseHeadersRead, token).ConfigureAwait(false);
            status = response.StatusCode;
            token.ThrowIfCancellationRequested();
            var json = await ReadBodyAsync(response.Content, token).ConfigureAwait(false);
            if (status == HttpStatusCode.OK)
            {
                var result = read(json);
                token.ThrowIfCancellationRequested();
                return SearchResult<TResponse>.Success(result);
            }
            if ((int)status is not (400 or 401 or 403 or 410 or 429 or 500 or 503 or 504))
                return Fail(SearchErrorKind.UnexpectedStatus);
            var error = SearchJson.ReadError(json, status.Value, path, correlationId);
            token.ThrowIfCancellationRequested();
            return SearchResult<TResponse>.Failure(error);
        }
        catch (OperationCanceledException) when (ct.IsCancellationRequested)
        {
            ct.ThrowIfCancellationRequested();
            throw;
        }
        catch (OperationCanceledException)
        {
            return Fail(deadline.IsCancellationRequested ? SearchErrorKind.LocalTimeout : SearchErrorKind.RequestInterrupted);
        }
        catch (ResponseTooLargeException) { return Fail(SearchErrorKind.ResponseTooLarge); }
        catch (JsonException) { return Fail(InvalidBodyKind()); }
        catch (DecoderFallbackException) { return Fail(InvalidBodyKind()); }
        catch (HttpRequestException) { return Fail(SearchErrorKind.TransportFailure); }
        catch (IOException) { return Fail(SearchErrorKind.TransportFailure); }

        SearchErrorKind InvalidBodyKind() => status == HttpStatusCode.OK
            ? SearchErrorKind.InvalidResponse : SearchErrorKind.InvalidErrorResponse;
        SearchResult<TResponse> Fail(SearchErrorKind kind)
        {
            ct.ThrowIfCancellationRequested();
            return SearchResult<TResponse>.Failure(new(kind, correlationId, status));
        }
    }

    private async Task<string> ReadBodyAsync(HttpContent content, CancellationToken ct)
    {
        if (content.Headers.ContentLength > _options.MaxResponseBytes) throw new ResponseTooLargeException();
        await using var stream = await content.ReadAsStreamAsync(ct).ConfigureAwait(false);
        using var body = new MemoryStream();
        var buffer = new byte[Math.Min(8192, _options.MaxResponseBytes + 1)];
        while (true)
        {
            var remaining = _options.MaxResponseBytes - (int)body.Length;
            var count = await stream.ReadAsync(buffer.AsMemory(0, Math.Min(buffer.Length, remaining + 1)), ct).ConfigureAwait(false);
            if (count == 0) break;
            if (count > remaining) throw new ResponseTooLargeException();
            body.Write(buffer, 0, count);
        }
        ct.ThrowIfCancellationRequested();
        return new UTF8Encoding(false, true).GetString(body.GetBuffer(), 0, (int)body.Length);
    }

    private sealed class ResponseTooLargeException : Exception;
}
