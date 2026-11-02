using PaperlessAcl.Abstractions;

namespace PaperlessAcl.Search;

/// <summary>
/// Contract of the future search adapter. Phase 2.
/// </summary>
public interface ISearchAclAdapter
{
    Task<AclResult<LegacySearchResult>> SearchDocumentsAsync(LegacySearchQuery query, CancellationToken ct = default);

    Task<AclResult<bool>> RequestIndexAsync(int documentId, Guid correlationId, CancellationToken ct = default);
}

/// <summary>
/// Stub so the project lives in the solution. The logic arrives in phase 2.
/// </summary>
public sealed class SearchAclAdapterStub : ISearchAclAdapter
{
    public Task<AclResult<LegacySearchResult>> SearchDocumentsAsync(LegacySearchQuery query, CancellationToken ct = default)
    {
        var empty = new LegacySearchResult([], 0, TimeSpan.Zero);
        return Task.FromResult(AclResult<LegacySearchResult>.Success(empty));
    }

    public Task<AclResult<bool>> RequestIndexAsync(int documentId, Guid correlationId, CancellationToken ct = default) =>
        Task.FromResult(AclResult<bool>.Success(true));
}
