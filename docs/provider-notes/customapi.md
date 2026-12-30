# Custom HTTP/JSON API (`customapi`)

`customapi` lets you connect Bazarr+ to any private or self-hosted HTTP/JSON REST subtitle API without writing a dedicated Python provider bundle.

## Configuration

| Setting | Required | Default | Description |
| --- | --- | --- | --- |
| `search_url` | Yes | | Search endpoint URL (`http://` or `https://`). May contain `{placeholder}` tokens. |
| `api_key` | No | `""` | Secret API key or token sent in `auth_header`. |
| `auth_header` | No | `"X-Api-Key"` | Header name for `api_key` (for example `X-Api-Key` or `Authorization`). |
| `auth_prefix` | No | `""` | Optional prefix prepended to `api_key` (for example `"Bearer "`). |
| `auth_headers_json` | No | `""` | Secret JSON object of extra headers (for example `{"X-Client": "bazarr"}`). |
| `extra_params` | No | `""` | Extra query parameters as a JSON object, `key=value&...`, or newline-separated `key=value` pairs. Supports `{placeholder}` interpolation. |
| `results_path` | No | `"results"` | Dot-notation path to the result list in the JSON response (leave blank when the root value is already a JSON array). |
| `field_map` | No | `""` | JSON object mapping candidate fields to dot-notation paths inside each result item. |
| `send_auth_on_download` | No | `true` | Send auth headers when downloading from the same origin as `search_url`. Auth headers are never sent off-origin. |
| `timeout_seconds` | No | `15` | Whole-request timeout in seconds (`5` to `60`). |

## Placeholders

Both `search_url` and `extra_params` support these placeholders:

- `{type}`: `"movie"` or `"episode"`
- `{query}`: Title + year (movies) or Series + `SxxExx` (episodes)
- `{title}`, `{series}`, `{year}`, `{season}`, `{episode}`
- `{imdb_id}`, `{tmdb_id}`
- `{language}`, `{languages}` (ISO 639-1 comma-separated, e.g. `en,es`)
- `{language_alpha3}`, `{languages_alpha3}` (ISO 639-2/T comma-separated, e.g. `eng,spa`)

When `search_url` has no placeholders, standard query parameters (`type`, `query`, `languages`, and any present `imdb_id`, `tmdb_id`, `year`, `season`, `episode`) are attached automatically and can be extended or overridden via `extra_params`.

## Expected JSON Response Contract

By default (`results_path: "results"`, empty `field_map`), the provider reads:

```json
{
  "results": [
    {
      "id": "sub-101",
      "language": "en",
      "download_url": "/download/sub-101.srt",
      "filename": "Movie.2024.1080p.WEB-DL.en.srt",
      "release": "Movie.2024.1080p.WEB-DL-GRP",
      "hearing_impaired": false,
      "forced": false,
      "score": 95,
      "page_link": "https://subs.example/sub/101",
      "ai_translated": false,
      "machine_translated": false
    }
  ]
}
```

### Custom `results_path` and `field_map` Example

For a nested API envelope such as:

```json
{
  "data": {
    "items": [
      {
        "uid": "42",
        "meta": {
          "lang": "pt-BR",
          "release_name": "Show.S01E02.1080p.WEB-DL",
          "hi": true,
          "forced": false
        },
        "files": [
          {
            "name": "show.s01e02.zip",
            "href": "https://subs.example/files/42.zip"
          }
        ]
      }
    ]
  }
}
```

Configure:

- `results_path`: `data.items`
- `field_map`:

```json
{
  "id": "uid",
  "language": "meta.lang",
  "download_url": "files.0.href",
  "filename": "files.0.name",
  "release": "meta.release_name",
  "hearing_impaired": "meta.hi",
  "forced": "meta.forced"
}
```

## Downloads and Archives

- Direct subtitle responses (`.srt`, `.ass`, `.ssa`, `.vtt`, `.sub`, `.smi`, `.txt`) are returned directly to Bazarr+.
- ZIP archives (`PK...`) are passed to the Bazarr+ host for safe archive extraction and episode member selection.
- HTML error pages are rejected.

## Security and SSRF Controls

- Only `http://` and `https://` URLs are allowed (no embedded credentials or fragments).
- Loopback (`127.0.0.0/8`, `::1`, `localhost`), link-local and cloud metadata (`169.254.0.0/16`, `fe80::/10`, `metadata.google.internal`), unspecified (`0.0.0.0`, `::`), multicast, and reserved IPs are blocked both at URL validation and at DNS/socket connect time.
- Redirects are limited to 3 hops, reject HTTPS-to-HTTP downgrades, re-validate every target against SSRF rules, and strip all authentication headers when redirecting to another origin.
- Response bodies are bounded (4 MiB for search JSON, 16 MiB for subtitle/archive downloads).
