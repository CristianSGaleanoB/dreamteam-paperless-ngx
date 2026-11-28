using System.Runtime.CompilerServices;

[assembly: InternalsVisibleTo("PaperlessAcl.Tests")]
// The ACL host reuses the contract mapper for the inbound side of the candidates route.
[assembly: InternalsVisibleTo("PaperlessAcl.Service")]
