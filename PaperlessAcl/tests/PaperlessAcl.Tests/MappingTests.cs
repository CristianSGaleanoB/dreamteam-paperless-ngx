using PaperlessAcl.Ocr.Mapping;
using PaperlessAcl.Ocr.Models.Contract;
using PaperlessAcl.Ocr.Models.Legacy;

namespace PaperlessAcl.Tests;

public sealed class MappingTests
{
    [Theory]
    [InlineData("skip", "auto")]
    [InlineData("skip_noarchive", "auto")]
    [InlineData("SKIP_NOARCHIVE", "auto")]
    [InlineData("auto", "auto")]
    [InlineData("force", "force")]
    [InlineData("redo", "redo")]
    [InlineData("off", "off")]
    public void NormalizeMode_RemapsLegacyModes(string input, string expected)
    {
        Assert.Equal(expected, OcrContractMapper.NormalizeMode(input));
    }

    [Fact]
    public void ResolveTrigger_UsesReprocessWhenDocumentIdExists()
    {
        var consume = new LegacyConsumableDocument("/tmp/a.pdf", "a.pdf", "application/pdf", "c");
        var reprocess = consume with { DocumentId = 7 };

        Assert.Equal(OcrTriggers.Consume, OcrContractMapper.ResolveTrigger(consume));
        Assert.Equal(OcrTriggers.Reprocess, OcrContractMapper.ResolveTrigger(reprocess));
    }

    [Fact]
    public void ToOptionsSnapshot_AppliesDefaults()
    {
        var snapshot = OcrContractMapper.ToOptionsSnapshot(new LegacyOcrConfig(Language: "", Dpi: 0));

        Assert.Equal("eng", snapshot.Language);
        Assert.Equal(300, snapshot.Dpi);
    }

    [Fact]
    public void BuildInputObjectKey_UsesJobPrefix()
    {
        var jobId = Guid.NewGuid();

        var key = OcrContractMapper.BuildInputObjectKey(jobId, "/tmp/subido.pdf");

        Assert.Equal($"jobs/{jobId}/input/subido.pdf", key);
    }
}
