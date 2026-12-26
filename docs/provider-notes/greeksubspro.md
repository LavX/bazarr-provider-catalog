# GreekSubs.pro Provider Notes

GreekSubs.pro is a Greek-only movie and episode subtitle site. It is not the same site as GreekSubs.net, which the [`greeksubs`](greeksubsnet.md) provider covers.

## Access

- Search needs no account: title pages and their subtitle ids are public.
- Downloads need a GreekSubs.pro account. The provider asks for `username` and `password` (both secret fields) and raises `ConfigurationError` before any request when either is missing, so a result is never offered that cannot be downloaded.
- Login is a form POST to `/login.php` with the page's `csrf_token`, `redirect`, `username` and `password`. Success is a `302` to `index.php` with a `PHPSESSID` session cookie; wrong credentials get a `200` page saying `Invalid username or password`, reported as an `AuthenticationError`.
- The provider logs in lazily, on the first download, and reuses the session. Changed credentials force a fresh login. When `/download.php` redirects to `login.php` (the session expired), it logs in again once and retries; a second refusal is an `AuthenticationError`, as are rejected credentials. Downloads that run at once and are refused on the same session renew it once between them.

## Lookup

- The site keys titles by TMDB id: `/movie_details.php?id=<tmdb>`, `/show_details.php?id=<tmdb>`, and `/season_details.php?show_id=<tmdb>&season=<n>`.
- With a movie `tmdb_id` or an episode `series_tmdb_id` the provider goes straight to the page. Otherwise it asks `/ajax/live_search.php?query=<name>`, a JSON endpoint the site's search box uses (`id`, `type` of `movie` or `tv_show`, `title`, `title_el`, `date`). It tries the title or series name, then up to two alternative names. Trailing `(2005)` and `(US)` qualifiers, as Sonarr names some shows, are dropped; TMDB titles carry neither. A `(2023)` in the name stands in for a missing video year.
- The live search returns only its 10 newest hits, so an older title that shares its name with newer ones never shows there: `Tron` (1982) is crowded out by `Tron: Ares`, `TRON: Legacy` and `Avengers: Age of Ultron`. When a live search comes back full without a match, the provider reads `/search.php?q=<name>`, which lists every hit, 25 a page, newest first (`&page=2` onwards). It reads up to 4 pages and stops once a page's years fall more than one below the video's.
- A result is taken only when its kind matches and its English or Greek title equals one of the video's names. The video's year then decides: exact, else off by one; a movie whose year differs more is a namesake and is never taken. Without a year, only a single name match is taken.

## Pages

- Each subtitle is a `div.subtitle-item[data-subtitle-id]` with a language flag (`data-lang="el"`), release and quality tags, the original file name, uploader, download count and upload time. On a season page each item sits in the `div.episode-card#episode-<n>` of its episode.
- A title the site lacks still answers `200`, with no items: no results. A season it lacks, season 0 included, redirects to `tv_shows.php`: no results.
- An item whose file name names another episode (`S01E02` on episode 3) is dropped. A double episode counts for both its episodes: `Terra_Nova_S01E01-E02` is filed under episode 1 alone and is offered for episode 2 too. A multi-episode video (a list of episodes) gets every item that holds one of them.
- Season and episode come from the file name in the forms seen on the site (`S01E01`, `s01e01e02`, `S01E01-E02`, `S01E01-02`, `1x01`, `1x01-1x02`). A bare `-<number>` counts only when it ends the word, so `S01E05-720p` stays one episode, and a run spans at most 30 episodes, so `Supernatural-s05e17-99 Problems` stays episode 17.
- Hearing-impaired files carry a standalone `Hi` or `SDH` in the name (`dig.2026.s01e02.1080p.web.h264-cakes.Hi.el.srt`); those results carry `hearing_impaired` and `language.hi`. A hearing-impaired-only request gets only those.

## Downloads

- `GET /download.php?id=<subtitle id>` serves the `.srt` or `.vtt` file itself with `Content-Disposition` and a matching `Content-Type`. The format comes from that file name, then the stored file name, the content type, and finally the content.
- An unknown id answers `200` `text/html` with `Subtitle not found in database`, reported as an error.
- Any other body in their place, HTML or empty, is an error.
- `encoding` is left out so the host detects it.

## Matching and scoring

- Release keys (`source`, `resolution`, `video_codec`, `audio_codec`, `release_group`, `streaming_service`, `edition`) come from guessit on the file name. Bazarr+ takes the video's own values from guessit, so the two compare directly: `AMZN` is `Amazon Prime`, `DDP5.1` is `Dolby Digital Plus`. A release group guessit cannot place, as in `stranger things-s01e03-... shortbrehd 1080p.bluray`, still matches as a whole word of three letters or more.
- The score is 40 plus 55 times the share of the kind's match weight the row earns, plus up to 5 for downloads, so two subtitles of the right episode still differ by how well their release fits.

## Errors

- Exhausted retries on `429` raise `APIThrottled`; on `5xx`, a connection failure or a timeout, `ServiceUnavailable`. Each search or download has a 60-second budget that caps every request's timeout and retry wait; running out raises `ServiceUnavailable`.

## Dependencies

- `guessit` 4.5.5 with `rebulk` 6.0.4, `babelfish` 0.6.1, `python-dateutil` 4.0.0 and `tzdata` 2026.6, and `ua-generator` 2.1.6 as across the catalog. All are pure `py3-none-any` wheels.
- Checked on Python 3.13.7, 3.14.10 and 3.15.0b2 by installing them from the manifest with `--require-hashes` and running the provider tests with `DeprecationWarning` as an error. `babelfish` 0.6.1 lists classifiers up to 3.12 only, and imports and converts languages without warnings on all three.

## Validation Targets

- Fixture tests cover movie and season parsing, live-search and search-page matching, double episodes, login, session expiry, rejected credentials, hearing-impaired tags, error mapping and download formats.
- Live smoke needs an account: `python3 -B -m sdk smoke-test --provider greeksubspro --config-file <config.json> --video-fixture <video.json> --language ell`, with a config file holding `username` and `password`, kept outside the repository.

## Live verification

- In December 2026 a sample of 40 shows, 126 season pages and 1,403 subtitles was all Greek: 1,128 `.srt` and 275 `.vtt`, 9 tagged hearing-impaired. One was a double episode (`Terra_Nova_S01E01-E02`).
- In December 2026, 132 of 132 movies resolved by title and year, among them `Dune` 1984 and 2021, `Godzilla` 1998 and 2014, `King Kong` 1976 and 2005, and `Tron` 1982 through the search page. 35 of 35 shows resolved to the subtitles their season pages list, from Sonarr-style names such as `Doctor Who (2023)`, `Superman & Lois` and `Schitt's Creek`.
- On 2026-12-21, 78 downloads (50 episodes, 28 movies; 39 `.srt`, 39 `.vtt`) went through Bazarr+'s `Subtitle` pipeline (`is_valid`, `normalize`, `get_modified_content`, with and without the `common` and `remove_HI` mods). 77 were UTF-8 and saved as Greek SRT with every cue kept, `.vtt` included.
- Subtitle `8670` (`pluribus-s01e07-1080p-x265-megusta-elite-subrip.srt`) is corrupt at the source: UTF-16 text re-saved through cp1253. The host's `is_valid` rejects it and takes the next candidate.
