# Bazarr+ Provider Catalog

> Official community catalog of subtitle provider plugins for the **[Bazarr+](https://github.com/LavX/bazarr) Provider Hub**. Load extra subtitle sources into your Bazarr+ install without waiting on a new release.

[![Bazarr+](https://img.shields.io/badge/Built%20for-Bazarr%2B-2ea44f?logo=github)](https://github.com/LavX/bazarr)
[![Bazarr+ Docs](https://img.shields.io/badge/Docs-lavx.github.io%2Fbazarr-blue)](https://lavx.github.io/bazarr/)
[![Python](https://img.shields.io/badge/Python-3.13%20to%203.15-blue?logo=python&logoColor=white)](https://www.python.org/)
[![License](https://img.shields.io/badge/License-MIT-yellow)](LICENSE)

## What is this?

[Bazarr+](https://github.com/LavX/bazarr) is an enhanced fork of Bazarr that adds a **Provider Hub**: a plugin system that loads subtitle providers from an external catalog and runs each one in an isolated worker. This repo is that catalog.

If you run **Bazarr+ alongside Sonarr / Radarr / Plex / Jellyfin / Emby**, install providers from here via the Bazarr+ Marketplace to expand your subtitle sources beyond the built-in providers, with no rebuild and no restart of Sonarr/Radarr.

## Providers in this catalog

| Provider | Version | Notes |
| --- | --- | --- |
| [`addic7ed`](providers/addic7ed/) | 0.1.8 | Uses [Addic7ed](https://www.addic7ed.com) for movie and episode subtitles. Requires username and password or valid cookies. |
| [`altyazidb`](providers/altyazidb/) | 0.1.2 | Uses the [AltyaziDB](https://altyazidb.com) API for Turkish and English movie and episode subtitles, including partial and full season packs. Requires an API key. |
| [`animekalesi`](providers/animekalesi/) | 0.1.9 | Scrapes [AnimeKalesi](https://www.animekalesi.com) for Turkish anime episode subtitles. Direct subtitle files and ZIP packages are supported. |
| [`animesubinfo`](providers/animesubinfo/) | 0.1.7 | Scrapes [AnimeSub.info](http://animesub.info) for Polish anime movie and episode subtitles. Direct subtitle files and ZIP packages are supported. |
| [`animetosho`](providers/animetosho/) | 0.1.9 | Archive-only provider using [AnimeTosho](https://animetosho.org) JSON feeds to find embedded subtitle attachments for older anime episodes by AniDB episode id. New torrent ingestion stopped on May 9, 2026. No login or API key. |
| [`animetosho_xyz`](providers/animetosho_xyz/) | 0.1.5 | Searches the separate AnimeTosho JSON feeds for embedded anime episode subtitles. No login or API key. |
| [`assrt`](providers/assrt/) | 0.1.12 | Searches the [Assrt](https://assrt.net) API for Chinese and English movie and episode subtitles. Requires an API token. |
| [`autotranslate`](providers/autotranslate/) | 0.1.0 | Translates an available local subtitle file or embedded subtitle track using Bazarr+'s active Translation engine over the host translation bridge. |
| [`avistaz`](providers/avistaz/) | 0.1.8 | Uses [AvistaZ](https://avistaz.to) release pages from Sonarr or Radarr history to download attached subtitles. Requires session cookies. |
| [`banglasubtitle`](providers/banglasubtitle/) | 0.1.0 | Searches BanglaSubtitle (banglasubtitle.com) via WordPress REST API and WPDM packages for Bengali movie and episode subtitles. Archives are extracted host-side. |
| [`bayflix`](providers/bayflix/) | 0.1.4 | Searches the [Bayflix](https://bayflix.sb) Bulgarian subtitle JSON API for movie and episode subtitles and hands ZIP, RAR, and 7z downloads to Bazarr for extraction. No login or API key. |
| [`bazarr_peer`](providers/bazarr_peer/) | 0.1.6 | Searches other Bazarr+ instances through their Distribution Hub compat API, with each instance's own API key. Requires the endpoint address and API key for each instance ([notes](docs/provider-notes/bazarr_peer.md)). |
| [`betaseries`](providers/betaseries/) | 0.1.9 | Searches the [BetaSeries](https://www.betaseries.com) API for French and English episode subtitles. Requires an API key. |
| [`bollynook`](providers/bollynook/) | 0.1.7 | Scrapes [BollyNook](https://www.bollynook.com) for movie subtitles across Indian and international languages. No login or API key. |
| [`bsplayer`](providers/bsplayer/) | 0.1.3 | Uses the BSPlayer subtitles SOAP API for hash and size based movie and episode subtitle lookup. No login or API key. |
| [`cinemaz`](providers/cinemaz/) | 0.1.9 | Uses [CinemaZ](https://cinemaz.to) release pages from Sonarr or Radarr history to download attached subtitles. Requires session cookies. |
| [`customapi`](providers/customapi/) | 0.1.0 | Generic configurable HTTP/JSON REST subtitle provider for integrating self-hosted or private JSON subtitle APIs without writing a custom provider bundle. |
| [`embeddedsubtitles`](providers/embeddedsubtitles/) | 0.1.6 | Extracts subtitle streams embedded in local movie and episode media files with ffprobe and ffmpeg, suppressing duplicate unknown-language fallbacks by language and disposition, and exposing regional variants (Brazilian Portuguese, Latin American Spanish, Traditional Chinese, Cantonese) from language tags and track titles. No login or API key. |
| [`fansubs`](providers/fansubs/) | 0.1.10 | Scrapes [fansubs.ru](http://fansubs.ru) for Russian anime and Asian cinema subtitles. No login or API key. |
| [`gestdown`](providers/gestdown/) | 0.2.3 | Uses the public [Subvault](https://subvault.tv) (formerly Gestdown) API for episode subtitles by TVDB show id, season, episode, and language. No login or API key. |
| [`gomlab`](providers/gomlab/) | 0.1.0 | Scrapes the GOM Lab Subtitle Archive (gomlab.com) for Korean, English, and Japanese movie and episode subtitles. Supports direct SRT downloads, pure-Python SAMI (.smi) to UTF-8 SRT conversion, and host-side archive extraction. |
| [`greeksubs`](providers/greeksubsnet/) | 0.3.1 | Scrapes [GreekSubs.net](https://greeksubs.net) for Greek movie and episode subtitles by IMDb id and by title. No login or API key. |
| [`greeksubspro`](providers/greeksubspro/) | 0.1.1 | Scrapes [GreekSubs.pro](https://greeksubs.pro) for Greek movie and episode subtitles by TMDB id or title. Requires username and password for downloads ([notes](docs/provider-notes/greeksubspro.md)). |
| [`greeksubtitles`](providers/greeksubtitles/) | 0.1.11 | Scrapes [GreekSubtitles](https://gr.greek-subtitles.com) for Greek and English movie and episode subtitles. ZIP and RAR downloads are supported. |
| [`grupahatak`](providers/grupahatak/) | 0.1.0 | Scrapes GrupaHatak (grupahatak.pl) for Polish TV series episode subtitles. Matches episode releases and hands downloaded ZIP archives to the host for extraction. |
| [`hdbits`](providers/hdbits/) | 0.1.9 | Uses authenticated [HDBits](https://hdbits.org) JSON APIs for movie and episode subtitles. Requires username and passkey. |
| [`indexsubtitle`](providers/indexsubtitle/) | 0.1.0 | Scrapes indexsubtitle.cc multilingual movie and TV series subtitle pages. Supports IMDb and title lookup with host-side ZIP extraction and no login or API key. |
| [`isubtitles`](providers/isubtitles/) | 0.1.8 | Scrapes [iSubtitles.org](https://isubtitles.org) for movie and episode subtitles in broad multilingual coverage. No login or API key. |
| [`jimaku`](providers/jimaku/) | 0.1.8 | Uses the [Jimaku](https://jimaku.cc) API for Japanese movie and episode subtitles. Requires API key. |
| [`karagarga`](providers/karagarga/) | 0.1.10 | Uses [Karagarga](https://karagarga.in) tracker search and forum attachments for English movie subtitles. Requires tracker and forum credentials. |
| [`kitsunekko`](providers/kitsunekko/) | 0.1.6 | Scrapes [Kitsunekko](https://kitsunekko.net) for anime subtitle directories and ZIP packs. No login or API key. |
| [`ktuvit`](providers/ktuvit/) | 0.1.6 | Uses [Ktuvit.me](https://www.ktuvit.me) services for Hebrew movie and episode subtitles. Requires email and hashed password. |
| [`legendasdivx`](providers/legendasdivx/) | 0.2.7 | Scrapes [LegendasDivx](https://www.legendasdivx.pt) for European and Brazilian Portuguese movie and episode subtitles. Requires username and password. Uses ai-cloudscraper, with optional FlareSolverr and captcha solver fallbacks. |
| [`legendasnet`](providers/legendasnet/) | 0.1.7 | Uses the [Legendas.net](https://legendas.net) API for Brazilian Portuguese movie and episode subtitles. Requires username and password. |
| [`legendei`](providers/legendei/) | 0.1.0 | Searches Legendei (legendei.net) via WordPress REST API for Brazilian Portuguese movie and episode subtitles. Archives are extracted host-side. |
| [`moviesubtitles`](providers/moviesubtitles/) | 0.1.7 | Scrapes [Moviesubtitles.org](https://www.moviesubtitles.org) for movie subtitles, including multipart archives. No login or API key. |
| [`my_subs`](providers/my_subs/) | 0.1.6 | Scrapes [My-Subs.co](https://my-subs.co) for movie and episode subtitles in many languages. No login or API key. |
| [`napiprojekt`](providers/napiprojekt/) | 0.1.14 | Searches [NapiProjekt](https://www.napiprojekt.pl) for Polish subtitles using hash lookup and catalog scraping with optional author filters or opt-in hash-only mode. Uses ai-cloudscraper with inline Anubis solving and optional FlareSolverr fallback. |
| [`napisy24`](providers/napisy24/) | 0.1.5 | Uses the [Napisy24](https://napisy24.pl) hash API for Polish movie and episode subtitles. Optional username and password. |
| [`nekur`](providers/nekur/) | 0.1.8 | Scrapes [Nekur](https://subtitri.nekur.net) for Latvian movie subtitles. No login or API key. |
| [`opensubtitles`](providers/opensubtitles_org/) | 0.1.22 | Scrapes OpenSubtitles.org natively with ai-cloudscraper, inline Anubis solving, randomized session identities and bounded fresh-session recovery. |
| [`opensubtitlescom`](providers/opensubtitlescom/) | 0.1.17 | Uses the official [OpenSubtitles.com](https://www.opensubtitles.com) API for movie and episode subtitles. Requires username, password, and API key. |
| [`pipocas`](providers/pipocas/) | 0.1.10 | Scrapes [Pipocas.tv](https://pipocas.tv) for movie and episode subtitles in Portuguese, Brazilian Portuguese, English, and Spanish. Login required. |
| [`prijevodionline`](providers/prijevodionline/) | 0.3.6 | Uses the [Prijevodi-Online](https://www.prijevodi-online.org) API for Croatian, Serbian, Bosnian, Montenegrin, Macedonian, and Serbo-Croatian episode and movie subtitles. Series work without an account; movies need one. An optional account can spend download tokens, only when you turn that on and within a per-download limit ([notes](docs/provider-notes/prijevodionline.md)). |
| [`r3sub`](providers/r3sub/) | 0.1.0 | Scrapes R3Sub (r3sub.com) for Traditional Chinese movie and episode subtitles using IMDb ID and title search. Direct subtitle files and RAR/ZIP archives (extracted host-side) are supported. |
| [`regielive`](providers/regielive/) | 0.1.6 | Uses the RegieLive Bazarr API for Romanian movie and episode subtitles, with public HTML search fallback when the API rejects a request. No login or user API key. |
| [`shooter`](providers/shooter/) | 0.1.4 | Queries [Shooter.cn](https://www.shooter.cn) hash-based subtitle API for English and Chinese movie and episode subtitles. No login or API key. |
| [`slopodnapisi`](providers/slopodnapisi/) | 0.1.0 | Scrapes Slo-Podnapisi (slo-podnapisi.net) for Slovenian, Croatian, and English movie and episode subtitles. Downloads ZIP archives for host-side extraction. |
| [`smoke`](providers/smoke/) | 0.2.0 | Deterministic no-network fixture for install / worker sanity checks. Not a real subtitle source. |
| [`soustitreseu`](providers/soustitreseu/) | 0.1.14 | Scrapes [Sous-Titres.eu](https://www.sous-titres.eu) for French and English movie and episode subtitles. No login or API key. |
| [`sub_scene`](providers/sub_scene/) | 0.1.24 | Scrapes [sub-scene.com](https://sub-scene.com) (Subscene clone) for movie and episode subtitles in 35+ languages including Vietnamese, Arabic, Bengali, Danish, Dutch. Uses ai-cloudscraper with inline Anubis solving and optional FlareSolverr fallback. |
| [`subcentral`](providers/subcentral/) | 0.1.4 | Scrapes [SubCentral.de](https://www.subcentral.de) forum subtitle threads for German and English episode releases with a stable desktop Firefox identity. No login or API key. |
| [`subclub`](providers/subclub/) | 0.1.7 | Scrapes [Subclub.eu](https://www.subclub.eu) for Estonian movie and episode subtitles. No login or API key. |
| [`subdl`](providers/subdl/) | 0.2.10 | Uses the official [SubDL](https://subdl.com) API for movie and episode subtitles, including season packs and optional anime search fallbacks. With a SubDL Plus or Pro account it can also offer SubDL AI translations for missing languages, off by default. API key required. |
| [`subf2m`](providers/subf2m/) | 0.1.11 | Scrapes [SubF2M](https://subf2m.co) for movie and episode subtitle ZIP files in 30+ languages. Configurable User-Agent and SSL verification. Resolves titles through their slug when the site's search endpoint is unavailable, and answers empty for titles the site carries without subtitles in the wanted languages. |
| [`subhd`](providers/subhd/) | 0.1.12 | Scrapes [SubHD.tv](https://subhd.tv) for Chinese-first movie and episode subtitles with multilingual releases. No login or API key. When the site asks for a Turnstile check before a download, it needs a solver with the `turnstile.solve` command, such as the Cloudflare Bypass plugin. |
| [`subkade`](providers/subkade/) | 0.1.0 | Searches Subkade (subkade.ir) via WordPress REST API and post pages for Persian, Arabic, and English movie and episode subtitles. Archives are extracted host-side. |
| [`subs4free`](providers/subs4free/) | 0.2.4 | Scrapes [Subs4Free](https://www.subs4free.info) for Greek and English movie subtitles. No login or API key. |
| [`subs4series`](providers/subs4series/) | 0.3.4 | Scrapes [Subs4Series](https://www.subs4series.com) for Greek and English episode subtitles, season packs included. Uses ai-cloudscraper with inline Anubis solving, optional FlareSolverr fallback, and download gates solved through the Bazarr+ captcha service or optional captcha helper settings. |
| [`subsarr`](providers/subsarr/) | 0.1.6 | Connects to a self-hosted [Subsarr](https://github.com/slimcdk/subsarr) API for Subscene-style movie and episode subtitles. Requires a Base URL. |
| [`subsdump`](providers/subsdump/) | 0.1.2 | Uses a self-hosted [SubsDump](https://github.com/D3lphi3r/SubsDump) JSON API for movie and episode subtitles in 70+ languages, including Brazilian Portuguese. Requires a base URL; an optional API key is sent when the instance uses one. |
| [`subsland`](providers/subsland/) | 0.1.0 | Scrapes [Subsland](https://subsland.com) for Bulgarian, English, and Russian movie and episode subtitles, including season packs. Requires browser session cookies (`uid` and `pass`). |
| [`subsource`](providers/subsource/) | 0.1.9 | Uses the official [SubSource](https://subsource.net) API for movie and episode subtitles, with bounded retries for short rate-limit resets. API key required. |
| [`subsro`](providers/subsro/) | 0.1.6 | Uses the [Subs.ro](https://subs.ro/api) API for Romanian and English movie and episode subtitles. Requires an API key. ZIP and RAR downloads are supported. |
| [`subssabbz`](providers/subssabbz/) | 0.1.10 | Scrapes [subs.sab.bz](http://subs.sab.bz) for Bulgarian and English movie and episode subtitles. ZIP and RAR downloads are supported. |
| [`subsunacs`](providers/subsunacs/) | 0.1.9 | Scrapes [subsunacs.net](https://subsunacs.net) for Bulgarian and English movie and episode subtitles. Direct entry pages plus ZIP, RAR, and 7Z downloads are supported. |
| [`subsynchro`](providers/subsynchro/) | 0.1.9 | Scrapes [SubSynchro](https://www.subsynchro.com) for French movie release subtitle ZIP files. No login or API key. |
| [`subtis`](providers/subtis/) | 0.2.0 | Queries [api.subt.is](https://api.subt.is) for Spanish movie subtitles using hash, size, filename, and alternative lookups. No login or API key. |
| [`subtitlecat`](providers/subtitlecat/) | 0.1.12 | Scrapes [subtitlecat.com](https://www.subtitlecat.com) (no login, no API key). Worked example for the [scraper authoring guide](docs/writing-a-scraper-provider.md). |
| [`subtitles4free`](providers/subtitles4free/) | 0.1.1 | Scrapes subtitles4free.net movie and TV episode subtitles across 75+ languages by IMDb ID or title search. No login or API key required. |
| [`subtitlestar`](providers/subtitlestar/) | 0.1.16 | Scrapes [subtitlestar.com](https://subtitlestar.com) for Persian/Farsi movie and episode subtitles. No login or API key. |
| [`subtitrarinoi`](providers/subtitrarinoi/) | 0.1.8 | Scrapes [subtitrari-noi.ro](https://www.subtitrari-noi.ro) for Romanian movie and episode subtitles. No login or API key. |
| [`subtitriid`](providers/subtitriid/) | 0.1.10 | Scrapes [subtitri.do.am](https://subtitri.do.am) for Latvian movie subtitles. No login or API key. |
| [`subtitulamostv`](providers/subtitulamostv/) | 0.1.7 | Scrapes [subtitulamos.tv](https://www.subtitulamos.tv) for episode subtitles in Spanish variants, English, Catalan, Galician, and Portuguese. No login or API key. |
| [`subx`](providers/subx/) | 0.1.5 | Uses the [SubX](https://subx-api.duckdns.org/docs/getting-started/quickstart/) API for Spanish movie and episode subtitles. Requires an API key. ZIP and RAR downloads are supported. |
| [`supersubtitles`](providers/supersubtitles/) | 0.1.9 | Scrapes [feliratok.eu](https://feliratok.eu) for Hungarian and English movie and episode subtitles. No login or API key. |
| [`titlovi`](providers/titlovi/) | 0.1.13 | Uses the [Titlovi](https://kodi.titlovi.com/api/subtitles) Kodi API for movie and episode subtitles. Login required. |
| [`titrari`](providers/titrari/) | 0.1.9 | Scrapes [Titrari.ro](https://www.titrari.ro) for Romanian and English movie and episode subtitles. No login or API key. |
| [`titulky`](providers/titulky/) | 0.1.9 | Scrapes [Titulky.com](https://premium.titulky.com) for Czech and Slovak movie and episode subtitles. VIP login required. |
| [`tsukihime`](providers/tsukihime/) | 0.1.6 | Uses the [TsukiHime](https://tsukihime.org) API with AniList movie ids, the AniDB series id and the AniDB episode number. XZ downloads are size-bounded. |
| [`turkcealtyaziorg`](providers/turkcealtyaziorg/) | 0.1.15 | Scrapes [TurkceAltyazi.org](https://turkcealtyazi.org) by IMDb id for Turkish and English movie and episode subtitles. Uses ai-cloudscraper by default with inline Anubis solving and optional FlareSolverr fallback for Cloudflare challenges. |
| [`tvsubtitles`](providers/tvsubtitles/) | 0.1.8 | Searches the official [tvsubtitles.net](https://www.tvsubtitles.net) show index for multilingual episode subtitles, with a stable generated desktop browser identity. No login or API key. |
| [`unit3d`](providers/unit3d/) | 0.1.6 | Searches the UNIT3D subtitle API of one or more trackers, each with its own API key, inside one shared time budget. Requires tracker endpoints and API keys. |
| [`vladoon`](providers/vladoon/) | 0.1.4 | Searches the [Vladoon](https://vladoon.com) JSON API for Bulgarian movie and episode subtitles, including season packs, and hands its ZIP downloads to Bazarr for member extraction. No login or API key. |
| [`whisperai`](providers/whisperai/) | 0.1.6 | Generates subtitles through a user-supplied Whisper web service by extracting local audio with ffmpeg. Requires endpoint configuration. |
| [`wizdom`](providers/wizdom/) | 0.1.9 | Uses [wizdom.xyz](https://wizdom.xyz) for Hebrew movie and episode subtitles, with TMDB lookup when an IMDb id is not supplied. Uses ai-cloudscraper with inline Anubis solving and optional FlareSolverr fallback for Cloudflare browser challenges. |
| [`workflow_provider`](providers/workflow_provider/) | 0.1.0 | Fallback subtitle provider that matches and runs workflows from installed workflow plugins over the host plugin broker. |
| [`wyzie`](providers/wyzie/) | 0.1.0 | Queries the Wyzie Subs REST API for movie and episode subtitles across 60+ languages using IMDb, TMDB, AniList, MAL, AniDB, or Kitsu IDs. Requires a Wyzie API key. |
| [`xunlei`](providers/xunlei/) | 0.1.0 | Queries the Xunlei Oracle Subtitle API for Simplified Chinese, Traditional Chinese, English, and bilingual movie and episode subtitles using Xunlei CID file hashing with filename/title fallback. No login or API key required. |
| [`yavkanet`](providers/yavkanet/) | 0.1.18 | Scrapes [Yavka.net](https://yavka.net) for Bulgarian, English, Russian, Spanish, and Italian subtitles by IMDb id. Uses ai-cloudscraper with inline Anubis solving and optional FlareSolverr fallback. |
| [`yifysubtitles`](providers/yifysubtitles/) | 0.2.1 | Scrapes [YIFYSubtitles](https://yifysubtitles.ch) for movie subtitles in broad multilingual coverage. No login or API key. |
| [`yts_subs`](providers/yts_subs/) | 0.1.0 | Scrapes yts-subs.com movie subtitle pages across 70+ languages by IMDb ID or title search. No login or API key required. |
| [`zimuku`](providers/zimuku/) | 0.1.17 | Scrapes [Zimuku](https://zimuku.org) for Chinese and English movie and episode subtitles. Includes native Yunsuo image verification with optional helper fallback. |
| [`zoomlk`](providers/zoomlk/) | 0.1.0 | Searches Zoom.lk (zoom.lk) via WordPress REST API for Sinhala movie and episode subtitles. Archives are extracted host-side. |

Every provider here ships independently of Bazarr+ releases. [Contribute](#contributing) your own.

Browser-style providers generate a current desktop User-Agent once per provider instance and reuse it for search and download. Challenge helpers supply a matching User-Agent and cookies. Explicit user settings and service-required API identities take precedence. This reduces reliance on outdated browser strings; it does not remove upstream outages or account limits.

## Install a provider into Bazarr+

1. Open **Bazarr+** → **Settings** → **Providers** → Provider Hub → Marketplace.
2. Point the catalog source at this repo's `catalog.json`:
   ```
   https://raw.githubusercontent.com/LavX/bazarr-provider-catalog/main/catalog.json
   ```
3. Browse the Marketplace, click **Install** on the provider you want, and restart Bazarr+ when prompted.
4. Configure the provider from the regular Providers settings page. Each plugin advertises its own config schema.

> See the [Bazarr+ documentation](https://lavx.github.io/bazarr/) for the broader install / config flow.

## Layout

- `catalog.json`: embedded Provider Hub V1 catalog manifest. This is the file Bazarr+ fetches.
- `revocations.json`: optional list of plugins and releases to withdraw from hosts, copied into the signed feed as `revocations`. Each branch has its own. See [sdk/README.md](sdk/README.md#revocations).
- `providers/addic7ed/`: uses Addic7ed movie and episode subtitle listings with login or cookie authentication.
- `providers/altyazidb/`: uses the AltyaziDB JSON API for Turkish and English movie and episode subtitles with X-API-Key authentication.
- `providers/animekalesi/`: scrapes AnimeKalesi Turkish anime episode subtitle pages.
- `providers/animesubinfo/`: scrapes AnimeSub.info Polish anime movie and episode subtitles.
- `providers/animetosho/`: archive-only AnimeTosho JSON feed provider for embedded subtitle attachments on older anime episodes by AniDB episode id.
- `providers/autotranslate/`: translates local external subtitle files or embedded subtitle tracks via Bazarr+'s host translation capability.
- `providers/bayflix/`: searches the Bayflix JSON API for Bulgarian movie and episode subtitles, with ZIP, RAR, and 7z archive downloads.
- `providers/bazarr_peer/`: searches other Bazarr+ instances through their Distribution Hub compat API, each with its own API key.
- `providers/betaseries/`: searches the BetaSeries API for token-authenticated French and English episode subtitles.
- `providers/bollynook/`: scrapes BollyNook movie subtitle pages and downloads.
- `providers/bsplayer/`: uses the BSPlayer subtitles SOAP API for hash and size based movie and episode subtitle lookup.
- `providers/embeddedsubtitles/`: extracts subtitle streams embedded in local movie and episode media files with ffprobe and ffmpeg, exposing regional variants from language tags and track titles.
- `providers/fansubs/`: production community provider, scrapes fansubs.ru for Russian anime and Asian cinema subtitle releases.
- `providers/gestdown/`: uses the public Subvault (formerly Gestdown) API at `api.subvault.tv` for episode subtitles by TVDB id, season, episode, and language.
- `providers/greeksubsnet/`: scrapes GreekSubs.net movie and episode subtitle listings by IMDb id and by title.
- `providers/greeksubspro/`: scrapes GreekSubs.pro movie and season pages by TMDB id or title, with logged-in downloads.
- `providers/greeksubtitles/`: scrapes GreekSubtitles movie and episode search results.
- `providers/isubtitles/`: scrapes iSubtitles movie and episode subtitle pages.
- `providers/jimaku/`: uses the Jimaku API for Japanese movie and episode subtitles.
- `providers/kitsunekko/`: scrapes Kitsunekko anime subtitle directories and ZIP packs.
- `providers/ktuvit/`: uses Ktuvit.me services for Hebrew movie and episode subtitles.
- `providers/legendasdivx/`: scrapes LegendasDivx for European and Brazilian Portuguese movie and episode subtitles.
- `providers/legendasnet/`: uses the Legendas.net API for Brazilian Portuguese movie and episode subtitles.
- `providers/moviesubtitles/`: scrapes Moviesubtitles.org movie subtitle listings and multipart downloads.
- `providers/napisy24/`: uses the Napisy24 hash API for Polish movie and episode subtitles.
- `providers/my_subs/`: scrapes My-Subs.co movie and episode subtitle listings.
- `providers/napiprojekt/`: searches NapiProjekt Polish subtitles by hash and catalog pages, with ai-cloudscraper, inline Anubis solving, and optional FlareSolverr fallback for catalog Cloudflare challenges.
- `providers/nekur/`: scrapes Nekur Latvian movie subtitle listings and archive downloads.
- `providers/opensubtitles_org/`: scrapes OpenSubtitles.org natively with ai-cloudscraper, inline Anubis solving, and optional FlareSolverr fallback.
- `providers/opensubtitlescom/`: uses the official OpenSubtitles.com API for movie and episode subtitles.
- `providers/prijevodionline/`: uses the Prijevodi-Online JSON API for episode and movie subtitles, with optional sign-in and opt-in token-priced downloads.
- `providers/regielive/`: uses the RegieLive Bazarr API for Romanian movie and episode subtitles, with public HTML search fallback when the API rejects a request.
- `providers/shooter/`: queries Shooter.cn's hash-based API for English and Chinese movie and episode subtitles.
- `providers/smoke/`: deterministic no-network smoke provider for install and worker checks.
- `providers/soustitreseu/`: scrapes Sous-Titres.eu movie and episode subtitle listings and archive downloads.
- `providers/subcentral/`: scrapes SubCentral.de forum threads for German and English episode subtitles.
- `providers/subclub/`: scrapes Subclub.eu movie and episode subtitle listings and downloads.
- `providers/subdl/`: uses the official SubDL API for movie and episode subtitles with optional anime pack handling, and can offer SubDL AI translations for missing languages with a Plus or Pro account, off by default.
- `providers/subf2m/`: scrapes SubF2M movie and episode subtitle pages and ZIP downloads.
- `providers/subs4free/`: scrapes Subs4Free movie subtitle listings and downloads, solving the site's Anubis challenge inline.
- `providers/subs4series/`: scrapes Subs4Series episode subtitles with ai-cloudscraper, inline Anubis solving, optional FlareSolverr fallback, anti-block requests, download captchas solved through the Bazarr+ captcha service or optional captcha helper settings, and archive extraction.
- `providers/subhd/`: scrapes SubHD.tv Chinese-first movie and episode subtitle pages.
- `providers/subsarr/`: connects to a configured self-hosted Subsarr API.
- `providers/subsdump/`: uses a self-hosted SubsDump JSON API for movie and episode subtitles, with an optional API key.
- `providers/subsland/`: scrapes subsland.com for Bulgarian, English, and Russian movie and episode subtitles, including season packs, using browser session cookies.
- `providers/subsource/`: uses the official SubSource API for movie and episode subtitles.
- `providers/subsynchro/`: scrapes SubSynchro French movie release subtitle ZIP files.
- `providers/subtis/`: queries api.subt.is for Spanish movie subtitles using hash, size, filename, and alternative lookups.
- `providers/subtitrarinoi/`: scrapes subtitrari-noi.ro Romanian movie and episode subtitle downloads.
- `providers/subtitlestar/`: scrapes subtitlestar.com for Persian/Farsi movie and episode subtitles.
- `providers/subtitriid/`: scrapes subtitri.do.am for Latvian movie subtitles.
- `providers/subtitulamostv/`: scrapes subtitulamos.tv for episode subtitle pages and direct downloads.
- `providers/sub_scene/`: scrapes sub-scene.com (Subscene clone) for movie and episode subtitles in 35+ languages including Vietnamese, Arabic, Bengali, Danish, Dutch, using ai-cloudscraper, inline Anubis solving, and optional FlareSolverr fallback.
- `providers/subsro/`: uses the Subs.ro API for Romanian and English movie and episode subtitles with API-key authentication.
- `providers/subssabbz/`: scrapes subs.sab.bz for Bulgarian and English movie and episode subtitles with ZIP and RAR downloads.
- `providers/subsunacs/`: scrapes subsunacs.net for Bulgarian and English movie and episode subtitles with direct entry pages plus ZIP, RAR, and 7Z downloads.
- `providers/subx/`: uses the SubX API for Spanish movie and episode subtitles with API-key authentication.
- `providers/subtitlecat/`: first production community provider, scrapes subtitlecat.com using stdlib only. Worked example referenced by [docs/writing-a-scraper-provider.md](docs/writing-a-scraper-provider.md).
- `providers/yavkanet/`: scrapes Yavka.net by IMDb id, including ai-cloudscraper, inline Anubis solving, Cloudflare fallback, and archive downloads.
- `providers/supersubtitles/`: scrapes feliratok.eu Hungarian and English movie and episode subtitle listings.
- `providers/titrari/`: scrapes Titrari.ro movie and episode subtitle listings, including ZIP and RAR downloads.
- `providers/titlovi/`: uses the Titlovi Kodi API for authenticated movie and episode subtitle search and downloads.
- `providers/turkcealtyaziorg/`: scrapes TurkceAltyazi.org movie and episode subtitle listings by IMDb id.
- `providers/tvsubtitles/`: scrapes tvsubtitles.net episode subtitle listings and ZIP downloads.
- `providers/unit3d/`: searches the UNIT3D subtitle API of one or more trackers, each with its own API key, inside one shared time budget.
- `providers/vladoon/`: searches the Vladoon JSON API for Bulgarian movie and episode subtitles, including season packs, with ZIP archive downloads.
- `providers/wizdom/`: uses wizdom.xyz for Hebrew movie and episode subtitles, with TMDB lookup when an IMDb id is missing. Uses ai-cloudscraper with inline Anubis solving and optional FlareSolverr fallback for Cloudflare browser challenges.
- `providers/whisperai/`: generates subtitles through a configured Whisper web service after extracting local audio with ffmpeg.
- `providers/workflow_provider/`: fallback subtitle provider backed by active workflow plugins over Bazarr+'s host plugin broker.
- `providers/yifysubtitles/`: scrapes YIFYSubtitles movie subtitle pages and ZIP downloads.
- `providers/zimuku/`: scrapes Zimuku (zimuku.org) for Chinese and English movie and episode subtitles, with native Yunsuo image verification and optional helper settings.
- Non-provider plugins (translators and managed services) now live in [LavX/bazarr-plugin-catalog](https://github.com/LavX/bazarr-plugin-catalog). This repository publishes subtitle providers only.
- `sdk/`: standalone authoring tools and templates, see the [SDK reference](sdk/README.md).
- `providers/titulky/`: scrapes Titulky.com Czech and Slovak movie and episode subtitle listings and archive downloads.
- `tests/`: catalog validation tests. The released-host tests load vendored copies of Bazarr's `manifest.py` and `migration.py` from `sdk/released_hosts/` and import the snapshot script from `scripts/`.

## Writing your own provider

Want to add another subtitle source? Start with the full walkthrough:

**→ [docs/writing-a-scraper-provider.md](docs/writing-a-scraper-provider.md)**

Adding providers in batches? Use the practical checklist:

**→ [docs/provider-bulk-creation-guide.md](docs/provider-bulk-creation-guide.md)**

The 5-minute version:

```bash
cp -R sdk/templates providers/myprovider
$EDITOR providers/myprovider/provider.json providers/myprovider/provider.py
python3 -B -m sdk build-catalog
python3 -B -m sdk validate
python3 -B -m sdk smoke-test --provider myprovider --config-json '{"api_token":"dev-token"}' --skip-download
python3 -B -m unittest discover -s tests
```

Use [`providers/smoke/`](providers/smoke/) for the manifest reference and [`providers/subtitlecat/`](providers/subtitlecat/) for a real scraping pattern.

## Common Commands

```bash
python3 -B -m sdk build-catalog   # regenerate catalog.json and the provider table above from all provider manifests
python3 -B -m sdk validate        # validate manifests, hashes, schema, revocations.json
python3 -B -m sdk runtime-matrix  # print supported Bazarr+ Python runtimes
python3 -B -m sdk smoke-test      # exercise a provider against the worker contract
python3 -B -m unittest discover -s tests
```

## Runtime Matrix

Provider Hub workers target the Bazarr+ Python runtime range `>=3.13,<3.16`: Python `3.13`, `3.14`, and `3.15`. Python `3.12` is no longer supported.

Pure wheels such as `py3-none-any` can be covered by one hash. ABI-specific wheels need hashes for every supported ABI tag, currently `cp313`, `cp314`, and `cp315`, or a compatible stable-ABI wheel such as `cp311-abi3`, on every Bazarr+ platform the provider is expected to install on. Check the current policy with:

```bash
python3 -B -m sdk runtime-matrix
```

Provider manifests declare pure Python `.py` files only. Dependencies, when needed, must be pinned wheel requirements with SHA256 hashes. See the [SDK reference](sdk/README.md).

## Contributing

Pull requests welcome. A good provider PR:

- Adds `providers/<id>/provider.py` and `providers/<id>/provider.json`.
- Adds `tests/test_<id>.py` exercising query building, parsing, scoring, and the search/download flow against captured HTML fixtures in `tests/fixtures/`.
- Bumps the version and regenerates `catalog.json` and the README provider table (`python3 -B -m sdk build-catalog`). A new provider's row starts with its manifest description; edit the notes by hand if you like, they are kept.
- Passes `python3 -B -m sdk validate` and `python3 -B -m unittest discover -s tests`.
- Follows the patterns in [docs/writing-a-scraper-provider.md](docs/writing-a-scraper-provider.md) and the bulk checklist in [docs/provider-bulk-creation-guide.md](docs/provider-bulk-creation-guide.md).

## Related

- **[Bazarr+](https://github.com/LavX/bazarr)**: the enhanced Bazarr fork that consumes this catalog. Adds AI translation via OpenRouter, OpenSubtitles.org scraper, provider priority, API key encryption, batch translation, mass subtitle sync, advanced filters, and security hardening.
- [Bazarr+ Documentation](https://lavx.github.io/bazarr/)
- [Bazarr (upstream)](https://github.com/morpheus65535/bazarr)

---

<sub>Keywords: bazarr, bazarr+, bazarr plus, subtitle provider, subtitle plugin, subtitle scraper, subtitlecat, subtitles, jellyfin, plex, emby, radarr, sonarr, opensubtitles, provider hub, python plugin, subtitle automation.</sub>
