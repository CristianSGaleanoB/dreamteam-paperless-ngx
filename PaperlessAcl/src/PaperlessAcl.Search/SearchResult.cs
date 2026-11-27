using System.Net;

namespace PaperlessAcl.Search;

public enum SearchErrorKind
{
    InvalidRequest, CursorExpired, ServiceUnauthenticated, ServiceForbidden,
    Overloaded, Unavailable, RemoteTimeout, ServerFailure, UnexpectedStatus,
    InvalidResponse, InvalidErrorResponse, TransportFailure, LocalTimeout,
    RequestInterrupted, ResponseTooLarge, NotImplemented
}

/// <summary>Safe diagnostics only; remote messages, details and query data are never retained.</summary>
public sealed record SearchError(
    SearchErrorKind Kind, Guid CorrelationId, HttpStatusCode? StatusCode = null,
    string? RemoteCode = null, Guid? RemoteCorrelationId = null, bool IsRetryable = false);

public sealed record SearchResult<T>
{
    public bool IsSuccess => Error is null;
    public T? Value { get; }
    public SearchError? Error { get; }
    public int Attempts { get; }
    public bool IsRetryable => Error?.IsRetryable ?? false;
    public string? ErrorCode => Error?.RemoteCode ?? (Error?.Kind switch
    {
        SearchErrorKind.InvalidResponse => "SEARCH_INVALID_RESPONSE",
        SearchErrorKind.InvalidErrorResponse => "SEARCH_INVALID_ERROR_RESPONSE",
        SearchErrorKind.TransportFailure => "SEARCH_TRANSPORT_ERROR",
        SearchErrorKind.LocalTimeout => "SEARCH_TIMEOUT",
        SearchErrorKind.ResponseTooLarge => "SEARCH_RESPONSE_TOO_LARGE",
        SearchErrorKind.RequestInterrupted => "SEARCH_REQUEST_INTERRUPTED",
        SearchErrorKind.NotImplemented => "SEARCH_NOT_IMPLEMENTED",
        SearchErrorKind.UnexpectedStatus => "SEARCH_HTTP_ERROR",
        _ => null
    });
    public string? ErrorMessage => Error is { } error
        ? $"Search failure: {error.Kind}. HTTP: {(int?)error.StatusCode}. Correlation ID: {error.CorrelationId:D}."
        : null;

    private SearchResult(T? value, SearchError? error, int attempts) => (Value, Error, Attempts) = (value, error, attempts);
    internal static SearchResult<T> Success(T value) => new(value, null, 1);
    internal static SearchResult<T> Failure(SearchError error, int attempts = 1) => new(default, error, attempts);
}
