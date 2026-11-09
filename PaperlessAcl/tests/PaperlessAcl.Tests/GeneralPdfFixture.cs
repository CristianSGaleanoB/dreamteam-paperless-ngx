using System.Text;

namespace PaperlessAcl.Tests;

internal static class GeneralPdfFixture
{
    public static byte[] Create(int pages = 2, int paddingBytes = 0)
    {
        var pdf = new StringBuilder("%PDF-1.7\n");
        var offsets = new List<int> { 0 };
        void Object(string body)
        {
            offsets.Add(pdf.Length);
            pdf.Append($"{offsets.Count - 1} 0 obj\n{body}\nendobj\n");
        }
        Object("<< /Type /Catalog /Pages 2 0 R >>");
        var children = string.Join(' ', Enumerable.Range(3, pages).Select(number => $"{number} 0 R"));
        Object($"<< /Type /Pages /Count {pages} /Kids [{children}] >>");
        for (var page = 0; page < pages; page++)
            Object("<< /Type /Page /Parent 2 0 R /MediaBox [0 0 612 792] /Resources << >> >>");
        if (paddingBytes > 0) pdf.Append('%').Append(' ', paddingBytes).Append('\n');
        var xref = pdf.Length;
        pdf.Append($"xref\n0 {offsets.Count}\n0000000000 65535 f \n");
        foreach (var offset in offsets.Skip(1)) pdf.Append(offset.ToString("D10", System.Globalization.CultureInfo.InvariantCulture)).Append(" 00000 n \n");
        pdf.Append($"trailer\n<< /Size {offsets.Count} /Root 1 0 R >>\nstartxref\n{xref}\n%%EOF\n");
        return Encoding.ASCII.GetBytes(pdf.ToString());
    }
}
