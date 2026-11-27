# Canonical OCR catalog

This repository owns the canonical OCR schemas, processing profiles and compatibility
vectors. Deployments and tests use this public directory, independently of private
`specs/` documentation. The 25 JSON files were copied byte for byte from the former
design catalog; identifiers, versions, digests and schema references are unchanged.

- Eleven `*.schema.json` files provide the complete local schema registry.
- Six `profiles/*.json` files define immutable processing capabilities and digests.
- Eight `vectors/*.json` files provide shared test cases; applications do not load them.

Paperless mounts this directory read-only at `/opt/ocr-contracts` for integrated
processing. The ACL image copies it to `/app/canonical-contracts`. Django's source
defaults and ACL tests resolve the same catalog. Standalone legacy Paperless does
not require an OCR mount or a sibling OCR checkout.

`PaperlessAcl/contracts/` contains different connector and historical prototype
contracts; it is not a replacement for this catalog. OCR Service retains its
independent, digest-pinned distribution at `ocr-service/contracts/catalog/`, with
validator sources at `contracts/runtime/`. It must remain byte-identical to this
catalog and `PaperlessAcl/src/PaperlessAcl.Contracts/`; its manifest and loader pin
remain unchanged by this relocation. Retain the vectors in the shared catalog to
preserve that distribution identity and run contract tests without private specs.

Contract changes require their own approval. To synchronize an approved revision,
copy these JSON files into the service catalog, synchronize approved validator
sources, regenerate the service's sorted `manifest.sha256`, and update its loader
pin and the Python parity test pin together. Never change published versions or
silently edit the vendored distribution as part of deployment maintenance.
