# OCR extraction baseline

This corpus identifies existing Paperless behavior for US019. Reuse the same
file bytes when testing the OCR service. The service-side behavior tests and the
Pact contract that map these cases live in the `ocr-service` repository
(`tests/OcrService.Behavior.Guide` and `contracts/README.md`). Case ids are
shared: OCR-nn here is `OCR-nn` there.

Inputs are in `../samples/tesseract/`. Tests are in `test_tesseract_parser.py`
(abbreviated `tp`) and `test_ocr_characterization.py` (`oc`). Unless stated, the
mode is auto and the archive is requested.

## Cases

| Case   | Input                                              | Paperless test                                                                                                                | Observable result                                                                                           |
| ------ | -------------------------------------------------- | ----------------------------------------------------------------------------------------------------------------------------- | ----------------------------------------------------------------------------------------------------------- |
| OCR-01 | `simple.png`                                       | `tp` `TestParseImages::test_simple_png`                                                                                       | Text contains `This is a test document.`; archive exists.                                                   |
| OCR-02 | `multi-page-images.pdf`                            | `tp` `test_multi_page_images_skip`, `test_skip_noarchive_image_only_creates_archive`                                          | `page 1`, `page 2`, `page 3` in order; archive exists.                                                      |
| OCR-03 | `no-text-alpha.png`                                | `oc` `test_blank_image_returns_empty_text_and_archive`                                                                        | Empty text; archive starts with the PDF signature.                                                          |
| OCR-04 | Invalid PNG bytes made in `tmp_path`               | `oc` `test_corrupt_image_raises_unidentified_image_error`                                                                     | Raises `UnidentifiedImageError`. Not a service error contract.                                              |
| OCR-05 | `simple.png`; injected OCRmyPDF subprocess failure | `oc` `test_image_engine_failure_is_reported_as_parse_error`                                                                   | `ParseError` keeping the message and chaining the cause. Simulated failure.                                 |
| OCR-06 | `simple-alpha.png`                                 | `tp` `test_simple_alpha_png`                                                                                                  | Text contains the test sentence; archive exists.                                                            |
| OCR-07 | `simple-no-dpi.png`, `image_dpi=72`                | `tp` `test_no_dpi_with_default_dpi`                                                                                           | Text contains the test sentence; archive exists.                                                            |
| OCR-08 | `simple.bmp`                                       | `tp` `test_simple_image_contains_test_text[bmp]`                                                                              | Text contains the test sentence; archive exists.                                                            |
| OCR-09 | `simple.jpg`                                       | `tp` `test_simple_image_contains_test_text[jpeg]`                                                                             | Same as OCR-08.                                                                                             |
| OCR-10 | `simple.tif`                                       | `tp` `test_simple_image_contains_test_text[tiff]`                                                                             | Same as OCR-08.                                                                                             |
| OCR-11 | `simple.heic`                                      | `tp` `test_heic`                                                                                                              | Text contains `pizza`; archive exists.                                                                      |
| OCR-12 | `simple.gif`, `image_dpi=200`                      | `tp` `test_gif_with_explicit_dpi`                                                                                             | Text contains the test sentence; archive exists.                                                            |
| OCR-13 | `document.webp`, `image_dpi=72`                    | `tp` `test_webp_with_explicit_dpi`                                                                                            | Text matches `this is a ?webp document, created 11/14/2022.`; archive exists.                               |
| OCR-14 | `multi-page-images.tiff`                           | `tp` `test_multi_page_tiff`                                                                                                   | Three pages of text in order; archive exists.                                                               |
| OCR-15 | `multi-page-images-alpha.tiff`                     | `tp` `test_multi_page_tiff_alpha`                                                                                             | Same as OCR-14.                                                                                             |
| OCR-16 | `multi-page-images-alpha-rgb.tiff`                 | `tp` `test_multi_page_tiff_alpha_srgb`                                                                                        | Same as OCR-14.                                                                                             |
| OCR-17 | `multi-page-digital.pdf`                           | `tp` `test_multi_page_digital`, `test_simple_digital_creates_archive`, `test_produce_archive_flag[produce-archive-with-text]` | Three pages in order; archive exists.                                                                       |
| OCR-18 | `multi-page-digital.pdf`, `pages=2`, mode auto     | `tp` `test_multi_page_digital_pages_2[auto]`                                                                                  | Three pages in order; archive exists.                                                                       |
| OCR-19 | Same, mode redo                                    | `tp` `test_multi_page_digital_pages_2[redo]`                                                                                  | Same as OCR-18.                                                                                             |
| OCR-20 | Same, mode force                                   | `tp` `test_multi_page_digital_pages_2[force]`                                                                                 | Same as OCR-18.                                                                                             |
| OCR-21 | `multi-page-digital.pdf`, no archive               | `tp` `test_skip_noarchive_with_text_layer`, `test_produce_archive_flag[no-archive-with-text-layer]`                           | Three pages in order; no archive.                                                                           |
| OCR-22 | `simple-digital.pdf`                               | `tp` `test_tagged_pdf_produces_pdfa_archive_without_ocr`, `test_extract_text_from_digital_pdf`                                | Text contains `This is a test document.`; archive exists.                                                   |
| OCR-23 | `simple-digital.pdf`, no archive                   | `tp` `test_tagged_pdf_skips_ocr_in_auto_mode`                                                                                 | Non-empty text; no archive.                                                                                 |
| OCR-24 | `multi-page-images.pdf`, no archive                | `tp` `test_produce_archive_flag[no-archive-no-text-layer]`                                                                    | Three pages in order; no archive.                                                                           |
| OCR-25 | `multi-page-images.pdf`, mode redo, `pages=2`      | `tp` `test_multi_page_images_redo_pages_2`                                                                                    | `page 1`, `page 2` in order; `page 3` absent; archive exists.                                               |
| OCR-26 | `multi-page-images.pdf`, mode force, `pages=1`     | `tp` `test_multi_page_images_force_page_1`                                                                                    | `page 1` present; `page 2`, `page 3` absent; archive exists.                                                |
| OCR-27 | `with-form.pdf`                                    | `tp` `test_with_form_default`                                                                                                 | Both form sentences in order (case-sensitive); archive exists.                                              |
| OCR-28 | `with-form.pdf`, mode redo, no archive             | `tp` `test_with_form_redo_no_archive_when_not_requested`                                                                      | Both sentences in order; no archive.                                                                        |
| OCR-29 | `with-form.pdf`, mode force                        | `tp` `test_with_form_force`                                                                                                   | Both sentences in order.                                                                                    |
| OCR-30 | `signed.pdf`                                       | `tp` `test_signed_skip_mode_no_archive`                                                                                       | Both signature sentences in order (case-sensitive); **no archive**.                                         |
| OCR-31 | `encrypted.pdf`                                    | `tp` `test_encrypted_skip_mode_empty_text`                                                                                    | Empty text; **no archive**. Not an error.                                                                   |
| OCR-32 | `multi-page-mixed.pdf`                             | `tp` `test_multi_page_mixed_skip_mode`                                                                                        | `page 1` to `page 6` in order; archive exists.                                                              |
| OCR-33 | `multi-page-mixed.pdf`, no archive                 | `tp` `test_multi_page_mixed_skip_noarchive`                                                                                   | `page 4` to `page 6` in order; no archive.                                                                  |
| OCR-34 | `single-page-mixed.pdf`, mode redo                 | `tp` `test_single_page_mixed_redo_mode`                                                                                       | Text-layer and image-text sentences in order; archive exists.                                               |
| OCR-35 | `simple-digital.pdf`; injected Ghostscript failure | `tp` `test_gs_rendering_error_raises_parse_error`                                                                             | `ParseError`. Simulated failure.                                                                            |
| OCR-36 | Media types                                        | `tp` `test_supported_mime_types_returns_dict`, `test_score`                                                                   | PDF, JPEG, PNG, TIFF, GIF, BMP, WebP and HEIC are supported; `text/plain` and `application/msword` are not. |
| OCR-37 | `rotated.pdf`, rotate on                           | `tp` `test_rotate_auto_mode`                                                                                                  | Four sentences in order (case-sensitive, curly apostrophes).                                                |
| OCR-38 | `rtl-test.pdf`, mode off                           | `tp` `test_rtl_language_detected`                                                                                             | Arabic text layer preserved after NFKC and bidi normalization.                                              |
| OCR-39 | Option `clean=none`                                | `tp` `test_clean_option[clean-none]`                                                                                          | No `clean`, no `clean_final`.                                                                               |
| OCR-40 | Option `clean=clean`                               | `tp` `test_clean_option[clean-clean]`                                                                                         | `clean` only.                                                                                               |
| OCR-41 | Option `clean=clean-final`                         | `tp` `test_clean_final_auto_mode`, `test_clean_final_redo_mode_falls_back_to_clean`                                           | Auto: `clean_final` only. Redo: falls back to `clean`.                                                      |
| OCR-42 | Option `deskew`                                    | `tp` `test_deskew_option`                                                                                                     | Applies only in auto mode when enabled.                                                                     |
| OCR-43 | Option `max_image_pixels`                          | `tp` `test_max_image_pixels_positive`, `test_max_image_pixels_negative_omitted`                                               | Positive: converted to megapixels. Negative: omitted.                                                       |

`test_archive_preserves_page_count` (`oc`) independently opens the generated
archives with pikepdf: OCR-01 has one page and OCR-02 has three. It also
verifies that the archive is a readable PDF; it does not establish PDF/A
conformance.

OCR-39 to OCR-43 are option-to-engine rules (`TestOcrmypdfParameters`), observed
through the dict passed to OCRmyPDF. The service specifies them as a pure mapping.

## Paperless tests deliberately not mapped

These do not describe behavior observable at the OCR boundary, so they have no
service case. Each reason is specific.

| Paperless test                                                                                                                                                                                                               | Reason                                                                                                                                                |
| ---------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------- | ----------------------------------------------------------------------------------------------------------------------------------------------------- |
| `TestRasterisedDocumentParserProtocol` (attributes, `isinstance`, `can_produce_archive`, `requires_pdf_rendition`), `TestRasterisedDocumentParserLifecycle` (temp directory cleanup), `TestRasterisedDocumentParserRegistry` | Paperless plugin plumbing. Media type support is covered by OCR-36.                                                                                   |
| `TestGetPageCount`, `TestDpiHelpers`, `TestGetThumbnail`                                                                                                                                                                     | Paperless helpers; the thumbnail is not OCR output.                                                                                                   |
| `test_no_dpi_no_fallback_raises`                                                                                                                                                                                             | Passes only by mocking `calculate_a4_dpi` to return nothing; the real behavior is OCR-07.                                                             |
| `test_tagged_pdf_skips_ocr_in_auto_mode` (engine call), `test_tagged_pdf_without_text_does_not_skip_ocr` (`tagged-but-no-text.pdf`)                                                                                          | Assert whether OCRmyPDF was invoked through a mock, not a result. The observable part of the first is OCR-23. The second has no observable assertion. |
| Sidecar assertions in the mixed-PDF tests                                                                                                                                                                                    | The sidecar is an internal file. The extracted text is covered by OCR-32 and OCR-34.                                                                  |
| `test_basic_parameter_mapping`                                                                                                                                                                                               | Internal OCRmyPDF argument names and paths.                                                                                                           |

## Corpus hashes

SHA-256 of the checked-in inputs. The service tests verify them before each case.

```text
document.webp                    318270e2f26caa67b2261c738189eff48f350176d018c82a81e20fb549543f56
encrypted.pdf                    98776ae4380390c942c5a9a5958bc37ad01ce3cfefc9d6d33f2ec557934f929a
multi-page-digital.pdf           550d1bae0f746d4f7c6be07054eb20cc2f11988a58ef64ceae45e98f85e92a5b
multi-page-images.pdf            706124ecde3c31616992fa979caed17a726b1c9ccdba70e82a4ff796cea97ccf
multi-page-images.tiff           895b618159ea9a5a9de110e40fc3e977dc30f861b57a088aa3b8a7b107e31ba5
multi-page-images-alpha.tiff     2e91ef4b3152e8cb93ec99993c60b1c0dd0a391d5bc693bd64b3cdb5a44c6015
multi-page-images-alpha-rgb.tiff 4fd0506804250310afffbe92eadb0ee9216a224118ebc44f30305f3cedddc6e0
multi-page-mixed.pdf             c497eb4a873d4626184de2b1e57cad1f850e4d37f39c75d2c7fcea9944ff597f
no-text-alpha.png                a0ea205979f49e4ddfb98462be55cb7c175181b90fb7da1c8a3d8614eabaf21b
rotated.pdf                      c136c787e142edd3003fcb99c0a298b914a21e58ddca3be69983af6e836d4395
rtl-test.pdf                     57560ca0fbc9a6cff0bc94d68418653f207334b3815c13995b021824f801e687
signed.pdf                       25b0e97efe3389b540e873b678b20be24488ebab5b76c72f368884d99cedf6cc
simple.bmp                       a59b69147cfbefc3277367f9a042e5874397c7dbb041c132314ad7746669a032
simple.gif                       20924e683a3e267281a638d525007c819f656b9d36ac92b559548eff62a281d4
simple.heic                      3844815329138f11890aacd6bab5a1ac3064d5a60448fd79aab9244d0a9bd2aa
simple.jpg                       d1817f99387192201d1a7a348a2154ab33df6a5983074e5df87ade807cdee347
simple.png                       c435cd5f9adf306655bd2da3b696393291bbc939a761cf6e9513f8906caf78fd
simple.tif                       cb6d6c6dfadf7c268aebde1d10e38dc8f75603f704f81219c3e39ab46ad6b3c3
simple-alpha.png                 31173012d0ebd0a4ff0be1e909f27aa6a57619f52ae9f7c0366b2ddb4c37f188
simple-digital.pdf               1093cf6e32adbd16b06969df09215d42c4a3a8938cc18b39455953f08d1ff2ab
simple-no-dpi.png                9203f9ec9274506fb8d968f5d148f916ec3528ef5434a883ec01d2bae69c1d6d
single-page-mixed.pdf            44b4cbb340fe6e92705eba053b000553d07b849bb7659b04e9283fbc119d1a09
tagged-but-no-text.pdf           e855c2ec943af14835a2e0b011d6377db44c6a0e309433ec0d72161f8c071bec
with-form.pdf                    f1ba6b7ff8548214a75adec228f5468a14fe187f445bc0b9485cbf1c35b15915
```

Most assertions use ordered, case-insensitive substrings; OCR-27 to OCR-30,
OCR-37 and OCR-38 are case-sensitive or normalized as listed above. None
establishes equality of the complete text or PDF/A conformance. The service's
normalization and acceptable differences still need team agreement.
Cross-implementation comparisons remain pending until the service is implemented.

## Run

Run the whole baseline locally with Docker Desktop or Docker Engine. From the
Paperless repository root, build the test image (network access is needed for
the first build):

```sh
docker build --platform linux/amd64 -f docker/Dockerfile.ocr-tests -t paperless-ocr-characterization:local .
```

On Windows PowerShell, run the complete baseline (89 tests, about 5 minutes):

```powershell
docker run --rm --network none `
  --mount "type=bind,source=$((Get-Location).Path)\src,target=/workspace/src,readonly" `
  --mount "type=bind,source=$((Get-Location).Path)\pyproject.toml,target=/workspace/pyproject.toml,readonly" `
  paperless-ocr-characterization:local `
  -n 0 -q --no-cov -o cache_dir=/tmp/pytest-cache `
  src/paperless/tests/parsers/test_tesseract_parser.py `
  src/paperless/tests/parsers/test_ocr_characterization.py
```

On macOS or Linux use the same arguments with `$(pwd)/src` and `$(pwd)/pyproject.toml`
in the mounts and `\` as the line continuation. Without arguments the container
runs the quick smoke subset (7 tests: OCR-01 to OCR-05 plus the page-count check).

The expected full result is `89 passed`. Rebuild the image after changes to
`pyproject.toml`, `uv.lock`, or the Dockerfile. Run from the same checkout used
to build it. The image pins the Paperless 3.2.1 runtime by digest, including
Python 3.14.7, Tesseract 5.5.0 and OCRmyPDF 17.12.1. Testing dependencies are
exported from `uv.lock` with their hashes. The runtime image is an immutable
reference, but building Python packages from source is not guaranteed to be
bit-for-bit reproducible. The command uses `linux/amd64`; other architectures
require Docker emulation and have not been validated. The image must remain
compatible with this checkout when either is updated.

To run these cases in another configured Paperless test environment:

```sh
python -m pytest -n 0 -q --no-cov \
  src/paperless/tests/parsers/test_tesseract_parser.py \
  src/paperless/tests/parsers/test_ocr_characterization.py
```

The successful OCR cases are integration-level characterization tests and
require the configured parser dependencies and OCR tools. OCR-05 and OCR-35
replace the engine call with a deterministic failure and check the parser's error
handling.
