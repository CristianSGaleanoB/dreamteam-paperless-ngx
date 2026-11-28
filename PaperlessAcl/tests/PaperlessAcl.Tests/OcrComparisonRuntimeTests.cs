using Microsoft.AspNetCore.Authorization;
using Microsoft.AspNetCore.Builder;
using Microsoft.AspNetCore.Routing;
using Microsoft.Extensions.Configuration;
using Microsoft.Extensions.DependencyInjection;
using Microsoft.Extensions.Options;
using PaperlessAcl.Service;
using PaperlessAcl.Service.Endpoints;

namespace PaperlessAcl.Tests;

public sealed class OcrComparisonRuntimeTests
{
    [Theory]
    [InlineData(false)]
    [InlineData(true)]
    public async Task Comparison_route_has_its_own_default_off_gate_and_existing_machine_policy(bool enabled)
    {
        var builder = WebApplication.CreateBuilder();
        await using var app = builder.Build();
        app.MapOcrComparison(enabled);
        var routes = ((IEndpointRouteBuilder)app).DataSources.SelectMany(source => source.Endpoints).ToArray();
        if (!enabled) Assert.Empty(routes);
        else
        {
            var route = Assert.Single(routes);
            Assert.Equal("/api/ocr/g5/comparison", Assert.IsType<RouteEndpoint>(route).RoutePattern.RawText);
            Assert.Equal(OcrConnectorAuthentication.Policy, Assert.Single(route.Metadata.GetOrderedMetadata<IAuthorizeData>()).Policy);
        }
    }

    [Fact]
    public void Comparison_cannot_be_enabled_without_the_authenticated_receipt_runtime()
    {
        var configuration = new ConfigurationBuilder().AddInMemoryCollection(new Dictionary<string, string?>
            { ["Acl:G5:Comparison:Enabled"] = "true" }).Build();
        Assert.Throws<InvalidOperationException>(() => new ServiceCollection().AddOcrComparison(configuration, false));
        Assert.False(new ServiceCollection().AddOcrComparison(new ConfigurationBuilder().Build(), true));
    }

    [Fact]
    public void Missing_or_unbounded_tool_configuration_is_invalid()
    {
        Assert.False(new OcrComparisonOptions().IsValid());
        Assert.False(new OcrComparisonOptions { PdfValidationExecutable = "/usr/bin/true", PdfTextExecutable = "/usr/bin/true",
            ScratchRoot = "/tmp/i6", DeadlineMilliseconds = 0, MaximumCapturedBytes = 4096, MaximumConcurrency = 1 }.IsValid());
    }

    [Fact]
    public async Task Diagnostic_process_failure_does_not_leave_owned_scratch()
    {
        var scratch = Directory.CreateTempSubdirectory("i6-tool-test-").FullName;
        try
        {
            using var inspector = new OcrComparisonPdfInspector(Options.Create(new OcrComparisonOptions
            {
                PdfValidationExecutable = "/usr/bin/false", PdfTextExecutable = "/usr/bin/false",
                ScratchRoot = scratch, DeadlineMilliseconds = 1000, MaximumCapturedBytes = 4096, MaximumConcurrency = 1
            }));
            var result = await inspector.InspectAsync("%PDF-invalid"u8.ToArray(), default);
            Assert.False(result.Valid);
            Assert.Empty(Directory.EnumerateFileSystemEntries(scratch));
            using var cancelled = new CancellationTokenSource();
            cancelled.Cancel();
            await Assert.ThrowsAnyAsync<OperationCanceledException>(() => inspector.InspectAsync([], cancelled.Token));
            Assert.Empty(Directory.EnumerateFileSystemEntries(scratch));
        }
        finally { Directory.Delete(scratch, recursive: true); }
    }

    [Fact]
    public async Task Excessive_process_output_is_bounded_and_owned_scratch_is_removed()
    {
        var scratch = Directory.CreateTempSubdirectory("i6-tool-limit-").FullName;
        try
        {
            using var inspector = new OcrComparisonPdfInspector(Options.Create(new OcrComparisonOptions
            {
                PdfValidationExecutable = "/usr/bin/printf", PdfTextExecutable = "/usr/bin/printf",
                ScratchRoot = scratch, DeadlineMilliseconds = 1000, MaximumCapturedBytes = 1, MaximumConcurrency = 1
            }));
            var error = await Assert.ThrowsAsync<PaperlessAcl.Contracts.ContractException>(() => inspector.InspectAsync("%PDF-test"u8.ToArray(), default));
            Assert.Equal("COMPARISON_TOOL_LIMIT", error.Code);
            Assert.Empty(Directory.EnumerateFileSystemEntries(scratch));
        }
        finally { Directory.Delete(scratch, recursive: true); }
    }
}
