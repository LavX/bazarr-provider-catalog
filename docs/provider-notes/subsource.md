# SubSource provider notes

Clean-room target for `subsource`.

## Public behavior

- Site: `https://subsource.net/`
- API base URL: `https://api.subsource.net/api/v1`
- Required setting: `api_key`.
- Current API authentication: `X-API-Key` header. The live no-key response also says `api_key` query parameter is accepted.
- Supported media: movies and episodes.
- Title lookup endpoint: `GET /movies/search`.
- Subtitle list endpoint: `GET /subtitles`.
- Download endpoint: `GET /subtitles/{id}/download`.
- Downloads are ZIP or RAR archives. Corrupt or unreadable archives fail per subtitle without throttling the provider.

## Rate limits

- Every request passes through a shared process-wide rate-limit schedule paced by `X-RateLimit-Remaining` and `X-RateLimit-Reset` response headers across provider instances.
- A `429` response's absolute `X-RateLimit-Reset` value is preferred, followed by JSON `retryAfter` and the standard `Retry-After` header, blocking all provider instances for the refusal duration.
- The provider retries one short reset of at most 60 seconds through the shared schedule. A longer reset or a refusal without a delay is surfaced immediately as `TooManyRequests` so the host can throttle the provider.
- Authentication failures remain immediate and are not retried.

## Compatibility quirks

- Title lookup prefers IMDb id when available, accepts matching or single exact IMDb lookup hits even when the video carries a localized title (while rejecting mismatched returned IMDb ids), and falls back across bounded primary and alternative titles when IMDb search returns no match.
- Episode title lookup includes `season`.
- Subtitle search requests all wanted languages in a single comma-separated API call (`limit=100`) and follows `pagination.pages` instead of only fetching the first language and page.
- Successful title lookups and non-empty subtitle queries are cached with bounded TTLs; unsuccessful (`success: false`), missing-title, and empty responses are never cached.
- Forced subtitles are only returned for forced language requests.
- Hearing-impaired language requests require hearing-impaired metadata or commentary markers.
- Episode results must parse the requested season from release names. A season result without a specific episode is treated as a pack.
- Pack downloads select the archive member matching the requested season and episode.
- Live no-key probe on 2026-05-29 returned HTTP 401 with `API key required`. Invalid-key probe returned HTTP 401 with `Invalid API key`.

## License notes

Implementation is a clean-room Provider Hub plugin under this repository's MIT license. Behavior notes above describe public API contracts only.
