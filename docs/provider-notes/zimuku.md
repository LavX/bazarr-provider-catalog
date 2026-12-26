# Zimuku Provider Notes

## Status

- Catalog provider id: `zimuku`
- Legacy source reviewed: `/home/lavx/bazarr/custom_libs/subliminal_patch/providers/zimuku.py`
- Media type: movies and episodes
- Languages: English `eng`, Chinese `zho`, Simplified Chinese `zho-CN`, Traditional Chinese `zho-TW`
- Origin: `https://zimuku.org`

## Preserved Behavior

- Searches `https://zimuku.org/search?q=<query>`.
- Uses episode season query suffixes such as `.S01`, retrying with the bare title when a season-suffixed search returns no items.
- Parses non-shooter result pages from `div.item` rows, handling protocol-relative `//` URLs safely.
- Filters episode search results by Chinese (`第一季`, `第二期`, `2期`), English (`Season N`, `SN`), and Roman numeral (`Ⅲ`, `III`) season markers.
- Supports anime season packs with episode-range matching, `sc`/`tc` script labels, and bounded alternative-title fallback when the primary title returns no valid match.
- Merges and deduplicates results from the primary title plus at most one complementary alternative title (prioritizing Latin/ASCII alternatives when the primary title is non-ASCII, and vice versa), awarding full title/series match credit across aliases and preserving primary hits if the complementary lookup fails or rate-limits.
- Preserves Zimuku's season-year behavior, where an episode result year can be the season year rather than the show year.
- Parses subtitle rows from `tbody tr` blocks while skipping SUP-only listings.
- Expands rows with Simplified and Traditional Chinese flags into separate candidates and tracks mixed-Chinese listings.
- Supports English candidates when the row or filename advertises English.
- Follows detail pages through `a#down1` and final `a[rel=nofollow]` download links, rejecting direct PGS (`b"PG"`) and `.sup` payloads.
- Supports direct subtitle bodies and host-side extraction of ZIP, RAR, and 7z archives with worker-side member selection, CP437-to-GBK filename decoding, `.txt` exclusion, and strict Chinese script variant matching.

## Yunsuo Verification

The live origin currently presents a Yunsuo verification page before search. The plugin first tries a native bundled-template solver for the embedded BMP image challenge. If the challenge has no embedded image, it preserves the legacy behavior and submits browser-like click coordinates. A helper endpoint remains available for image samples the native solver cannot decode, capped at one external attempt per Yunsuo challenge with a shared cooldown after a failed or rejected solve.

- `captcha_response`: one-use manual verification text for the next challenged request.
- `captcha_solver_url`: optional helper endpoint that receives `image_b64`, `image_mime`, `provider`, and `type`.
- `captcha_solver_token`: optional bearer token for that helper endpoint.
- `captcha_solver_timeout_ms`: timeout for the helper endpoint.
