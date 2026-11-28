using System.Net;
using System.Text;
using System.Text.Json.Nodes;
using PaperlessAcl.Search;

namespace PaperlessAcl.Tests;

public sealed class SearchResilienceTests
{
    private static readonly Guid Correlation = Guid.Parse("16c915c4-fc7a-41cf-95dd-5c8768765510");
    private static string ErrorBody(string code, bool retryable = true) => new JsonObject
    {
        ["code"] = code, ["message"] = "private remote message", ["retryable"] = retryable,
        ["correlationId"] = Correlation.ToString("D"),
        ["details"] = new JsonArray(new JsonObject { ["field"] = "private field", ["message"] = "private detail" })
    }.ToJsonString();

    public static IEnumerable<object[]> CanonicalErrors()
    {
        foreach (var operation in Enumerable.Range(0, 4))
        foreach (var (status, code, kind, retry) in new[]
        {
            (400, "INVALID_QUERY", SearchErrorKind.InvalidRequest, false),
            (401, "UNAUTHENTICATED_SERVICE", SearchErrorKind.ServiceUnauthenticated, false),
            (403, "FORBIDDEN_SERVICE", SearchErrorKind.ServiceForbidden, false),
            (410, "CURSOR_EXPIRED", SearchErrorKind.CursorExpired, false),
            (429, "OVERLOADED", SearchErrorKind.Overloaded, true),
            (500, "INTERNAL_ERROR", SearchErrorKind.ServerFailure, false),
            (503, "SERVICE_UNAVAILABLE", SearchErrorKind.Unavailable, true),
            (504, "TIMEOUT", SearchErrorKind.RemoteTimeout, true)
        })
            yield return [operation, status, code, operation == 3 && status == 410 ? SearchErrorKind.InvalidErrorResponse : kind, retry];
    }

    [Theory]
    [MemberData(nameof(CanonicalErrors))]
    public async Task CanonicalErrors_AreTypedSafeAndNeverRetried(int operation, int status, string code, SearchErrorKind kind, bool retryable)
    {
        using var handler = new Handler((_, _) => Task.FromResult(Response(status, ErrorBody(code))));
        using var client = Client(handler);
        var result = await Invoke(new(client), operation);
        Assert.False(result.Success);
        Assert.Null(result.Value);
        Assert.Equal(kind, result.Error!.Kind);
        Assert.Equal((HttpStatusCode)status, result.Error.StatusCode);
        Assert.Equal(Correlation, result.Error.CorrelationId);
        Assert.Equal(retryable, result.Error.IsRetryable);
        if (kind != SearchErrorKind.InvalidErrorResponse)
        {
            Assert.Equal(code, result.Error.RemoteCode);
            Assert.Equal(Correlation, result.Error.RemoteCorrelationId);
        }
        Assert.DoesNotContain("private", result.Message);
        Assert.Equal(1, handler.Calls);
    }

    [Theory]
    [InlineData("INVALID_MODE")]
    [InlineData("INVALID_QUERY")]
    [InlineData("QUERY_TOO_LONG")]
    [InlineData("INVALID_DATE")]
    [InlineData("INVALID_NUMBER")]
    [InlineData("INVALID_CURSOR")]
    public async Task ValidationCodes_RespectOperationSpecificContracts(string code)
    {
        foreach (var operation in Enumerable.Range(0, 4))
        {
            var node = JsonNode.Parse(ErrorBody(code))!.AsObject();
            node.Remove("details");
            using var handler = new Handler((_, _) => Task.FromResult(Response(400, node.ToJsonString())));
            using var client = Client(handler);
            var result = await Invoke(new(client), operation);
            var valid = operation switch
            {
                0 => true,
                1 or 2 => code is "INVALID_QUERY" or "INVALID_CURSOR",
                _ => code != "INVALID_CURSOR"
            };
            Assert.Equal(valid ? SearchErrorKind.InvalidRequest : SearchErrorKind.InvalidErrorResponse, result.Error!.Kind);
            Assert.False(result.Error.IsRetryable);
        }
    }

    public static IEnumerable<object[]> BadBodies()
    {
        foreach (var name in new[] { "code", "message", "retryable", "correlationId" })
        {
            var node = JsonNode.Parse(ErrorBody("SERVICE_UNAVAILABLE"))!.AsObject();
            node.Remove(name);
            yield return [node.ToJsonString()];
            node[name] = null;
            yield return [node.ToJsonString()];
            node[name] = new JsonArray();
            yield return [node.ToJsonString()];
        }
        foreach (var (field, value) in new[] { ("code", "UNKNOWN"), ("code", "INVALID_QUERY"), ("correlationId", "not-a-uuid"), ("retryable", "true") })
        {
            var node = JsonNode.Parse(ErrorBody("SERVICE_UNAVAILABLE"))!;
            node[field] = value;
            yield return [node.ToJsonString()];
        }
        foreach (var details in new[] { "null", "{}", "[{}]", "[{\"message\":null}]", "[{\"message\":\"m\",\"field\":null}]", "[{\"message\":\"m\",\"extra\":1}]" })
        {
            var node = JsonNode.Parse(ErrorBody("SERVICE_UNAVAILABLE"))!;
            node["details"] = JsonNode.Parse(details);
            yield return [node.ToJsonString()];
        }
        yield return ["{"];
        yield return ["null"];
        var extra = JsonNode.Parse(ErrorBody("SERVICE_UNAVAILABLE"))!;
        extra["unexpected"] = 1;
        yield return [extra.ToJsonString()];
    }

    [Theory]
    [MemberData(nameof(BadBodies))]
    public async Task InvalidCanonicalErrors_AreRejectedForEveryOperation(string json)
    {
        foreach (var operation in Enumerable.Range(0, 4))
        {
            using var handler = new Handler((_, _) => Task.FromResult(Response(503, json)));
            using var client = Client(handler);
            var result = await Invoke(new(client), operation);
            Assert.Equal(SearchErrorKind.InvalidErrorResponse, result.Error!.Kind);
            Assert.False(result.Error.IsRetryable);
            Assert.Null(result.Error.RemoteCode);
            Assert.Null(result.Value);
        }
    }

    [Theory]
    [InlineData(0)] [InlineData(1)] [InlineData(2)] [InlineData(3)]
    public async Task Retryability_RequiresTransientStatusMatchingBodyCorrelationAndRemoteConsent(int operation)
    {
        foreach (var mismatch in new[] { false, true })
        {
            var node = JsonNode.Parse(ErrorBody("SERVICE_UNAVAILABLE", mismatch))!;
            var remote = mismatch ? Guid.Parse("aaaaaaaa-aaaa-aaaa-aaaa-aaaaaaaaaaaa") : Correlation;
            node["correlationId"] = remote.ToString("D");
            using var handler = new Handler((request, _) =>
            {
                Assert.Equal(Correlation.ToString("D"), Assert.Single(request.Headers.GetValues("X-Correlation-Id")));
                return Task.FromResult(Response(503, node.ToJsonString()));
            });
            using var client = Client(handler);
            var result = await Invoke(new(client), operation);
            Assert.Equal(SearchErrorKind.Unavailable, result.Error!.Kind);
            Assert.Equal(Correlation, result.Error.CorrelationId);
            Assert.Equal(remote, result.Error.RemoteCorrelationId);
            Assert.False(result.Error.IsRetryable);
        }
    }

    [Theory]
    [InlineData(0)] [InlineData(1)] [InlineData(2)] [InlineData(3)]
    public async Task Limits_ApplyToSuccessAndErrorWithOrWithoutContentLength(int operation)
    {
        foreach (var status in new[] { 200, 503 })
        foreach (var knownLength in new[] { true, false })
        {
            var bytes = Encoding.UTF8.GetBytes(new string('x', 65));
            var position = 0;
            using var stream = new ControlledStream((buffer, _) =>
            {
                var count = Math.Min(buffer.Length, bytes.Length - position);
                bytes.AsMemory(position, count).CopyTo(buffer);
                position += count;
                return ValueTask.FromResult(count);
            });
            using var handler = new Handler((_, _) =>
            {
                var response = new HttpResponseMessage((HttpStatusCode)status) { Content = new StreamContent(stream) };
                if (knownLength) response.Content.Headers.ContentLength = 65;
                return Task.FromResult(response);
            });
            using var client = Client(handler);
            var result = await Invoke(new(client, new(maxResponseBytes: 64)), operation);
            Assert.Equal(SearchErrorKind.ResponseTooLarge, result.Error!.Kind);
            Assert.Null(result.Value);
            Assert.True(stream.Disposed);
            Assert.Equal(knownLength ? 0 : 65, position);
            Assert.Equal(1, handler.Calls);
        }
    }

    [Theory]
    [InlineData(0)] [InlineData(1)] [InlineData(2)] [InlineData(3)]
    public async Task ExactByteLimit_IsAcceptedAndTruncatedJsonIsRejected(int operation)
    {
        var json = Empty(operation);
        using var handler = new Handler((_, _) => Task.FromResult(Response(200, json)));
        using var client = Client(handler);
        Assert.True((await Invoke(new(client, new(maxResponseBytes: Encoding.UTF8.GetByteCount(json))), operation)).Success);
        using var truncated = new Handler((_, _) => Task.FromResult(Response(200, json[..^1])));
        using var secondClient = Client(truncated);
        Assert.Equal(SearchErrorKind.InvalidResponse, (await Invoke(new(secondClient), operation)).Error!.Kind);
    }

    [Theory]
    [InlineData(0)] [InlineData(1)] [InlineData(2)] [InlineData(3)]
    public async Task DeadlineAndCallerCancellation_AreDistinctDuringSendAndBodyRead(int operation)
    {
        foreach (var reading in new[] { false, true })
        foreach (var callerCanceled in new[] { false, true })
        {
            using var source = new CancellationTokenSource();
            var time = new ManualTimeProvider();
            void Cancel() { if (callerCanceled) source.Cancel(); else time.Fire(); }
            using var stream = new ControlledStream((_, ct) =>
            {
                Cancel();
                return ValueTask.FromCanceled<int>(ct);
            });
            using var handler = new Handler((_, ct) =>
            {
                if (reading) return Task.FromResult(new HttpResponseMessage(HttpStatusCode.OK) { Content = new StreamContent(stream) });
                Cancel();
                return Task.FromCanceled<HttpResponseMessage>(ct);
            });
            using var client = Client(handler);
            var adapter = new SearchHttpAdapter(client, new(TimeSpan.FromSeconds(7)), time);
            if (callerCanceled)
            {
                var exception = await Assert.ThrowsAnyAsync<OperationCanceledException>(() => Invoke(adapter, operation, source.Token));
                Assert.Equal(source.Token, exception.CancellationToken);
                await Assert.ThrowsAnyAsync<OperationCanceledException>(() => Invoke(adapter, operation, source.Token));
            }
            else
            {
                var result = await Invoke(adapter, operation);
                Assert.Equal(SearchErrorKind.LocalTimeout, result.Error!.Kind);
                Assert.Null(result.Value);
                Assert.False(result.Error.IsRetryable);
            }
            Assert.Equal(TimeSpan.FromSeconds(7), time.DueTime);
            Assert.Equal(1, handler.Calls);
            if (reading) Assert.True(stream.Disposed);
        }
    }

    [Fact]
    public void Settings_RejectUnboundedOrOverlappingTimeoutsAndInvalidSizes()
    {
        foreach (var timeout in new[] { TimeSpan.Zero, TimeSpan.FromTicks(1), Timeout.InfiniteTimeSpan, TimeSpan.FromMinutes(6) })
            Assert.Throws<ArgumentOutOfRangeException>(() => new SearchHttpOptions(timeout));
        Assert.Throws<ArgumentOutOfRangeException>(() => new SearchHttpOptions(maxResponseBytes: 0));
        Assert.Throws<ArgumentOutOfRangeException>(() => new SearchHttpOptions(maxResponseBytes: 64 * 1024 * 1024 + 1));
        using var client = new HttpClient { BaseAddress = new("https://search.invalid") };
        Assert.Throws<ArgumentException>(() => new SearchHttpAdapter(client));
        Assert.Equal(TimeSpan.FromSeconds(30), new SearchHttpOptions().RequestTimeout);
        Assert.Equal(4 * 1024 * 1024, new SearchHttpOptions().MaxResponseBytes);
    }

    private static string Empty(int operation) => operation switch
    {
        0 => """{"hits":[],"hasMore":false,"nextCursor":null}""",
        1 => """{"sessionToken":"s","expiresAt":"2030-01-01T00:00:00Z","suggestions":[],"hasMore":false,"nextCursor":null}""",
        2 => """{"rootDocumentIds":[],"hasMore":false,"nextCursor":null}""",
        _ => """{"hits":[]}"""
    };
    private sealed record Observation(bool Success, object? Value, SearchError? Error, string? Message);
    private static Observation Observe<T>(SearchResult<T> result) => new(result.IsSuccess, result.Value, result.Error, result.ErrorMessage);
    private static async Task<Observation> Invoke(SearchHttpAdapter adapter, int operation, CancellationToken ct = default) => operation switch
    {
        0 => Observe(await adapter.SearchCandidatesAsync(new(SearchMode.Text, 1, ""), Correlation, ct)),
        1 => Observe(await adapter.SuggestTermsAsync(new("", 1, SearchViewer.Unrestricted), Correlation, ct)),
        2 => Observe(await adapter.GetSuggestionSupportAsync(new("s", "t", 1), Correlation, ct)),
        _ => Observe(await adapter.GetHighlightsAsync(new(SearchMode.Text, "", [42]), Correlation, ct))
    };
    private static HttpClient Client(Handler handler) => new(handler) { BaseAddress = new("https://search.invalid"), Timeout = Timeout.InfiniteTimeSpan };
    private static HttpResponseMessage Response(int status, string json) => new((HttpStatusCode)status) { Content = new StringContent(json, Encoding.UTF8, "application/json") };
    private sealed class Handler(Func<HttpRequestMessage, CancellationToken, Task<HttpResponseMessage>> send) : HttpMessageHandler
    {
        public int Calls { get; private set; }
        protected override Task<HttpResponseMessage> SendAsync(HttpRequestMessage request, CancellationToken ct) { Calls++; return send(request, ct); }
    }
    private sealed class ManualTimeProvider : TimeProvider
    {
        private TimerCallback? _callback;
        private object? _state;
        public TimeSpan DueTime { get; private set; }
        public override ITimer CreateTimer(TimerCallback callback, object? state, TimeSpan dueTime, TimeSpan period)
        {
            _callback = callback; _state = state; DueTime = dueTime;
            return new ManualTimer();
        }
        public void Fire() => _callback!(_state);
        private sealed class ManualTimer : ITimer
        {
            public bool Change(TimeSpan dueTime, TimeSpan period) => true;
            public void Dispose() { }
            public ValueTask DisposeAsync() => ValueTask.CompletedTask;
        }
    }
    private sealed class ControlledStream(Func<Memory<byte>, CancellationToken, ValueTask<int>> read) : Stream
    {
        public bool Disposed { get; private set; }
        public override bool CanRead => true;
        public override bool CanSeek => false;
        public override bool CanWrite => false;
        public override long Length => throw new NotSupportedException();
        public override long Position { get => throw new NotSupportedException(); set => throw new NotSupportedException(); }
        public override ValueTask<int> ReadAsync(Memory<byte> buffer, CancellationToken ct = default) => read(buffer, ct);
        protected override void Dispose(bool disposing) { Disposed = true; base.Dispose(disposing); }
        public override int Read(byte[] buffer, int offset, int count) => throw new NotSupportedException();
        public override void Flush() => throw new NotSupportedException();
        public override long Seek(long offset, SeekOrigin origin) => throw new NotSupportedException();
        public override void SetLength(long value) => throw new NotSupportedException();
        public override void Write(byte[] buffer, int offset, int count) => throw new NotSupportedException();
    }
}
