# GreekSubs.net Provider Notes

GreekSubs.net is a Greek-only movie and episode subtitle source. It is not the same site as greeksubs.pro. The provider id stays `greeksubs` because it replaces the Bazarr built-in provider of that name.

## Behavior Preserved

- Looks up movie pages by movie IMDb id at `/en/view/<ttid>`.
- Looks up episode pages through the series IMDb page and the matching Season/Episode link.
- Episode links carry the episode title in their slug, often non-ASCII and served garbled (`un-mal-dÃ­a`, `Ã‰pisode-1.1`). They are requested percent-encoded as UTF-8, as a browser does; urllib refuses a non-ASCII URL, which crashed the search for Vis a vis season 1, Élite and Babylon Berlin.
- GreekSubs.net also files titles under its own catalogue, at `/view/greekmtdb:<id>`, with no IMDb id anywhere on the page. In December 2026, 18 of the 28 titles on its latest-uploads page were filed this way. Crossplot, Hands Across the Table and The Satanic Rites of Dracula answer `404` by IMDb id. Mamma Roma has both pages: the IMDb one lists two subtitles and the greekmtdb one a third, uploaded later.
- The site search, `/search/<title>/all`, lists greekmtdb pages, with each card's title, year and kind (`ΤΑΙΝΙΑ` or `ΣΕΙΡΑ`). `/search/<title>/movies` does not list them. The query spells spaces as `+`, since the site redirects to that form, and drops `/`, which it answers with `404`.
- A movie search always looks up greekmtdb pages besides the IMDb page, and merges up to two whose title (or an alternative title) and kind match, and whose year is within one of the video's. Words are compared without case, accents or punctuation, and without the season span the site appends to series titles (`Love Legend (S01)`, `Abbott Elementary (έως S06E07)`).
- A video with no IMDb id is searched by title alone, and then the title's IMDb page counts as a search result too.
- The namesake suffix Sonarr and Radarr append, `Doctor Who (2005)` or `Shameless (US)`, is dropped from the query: live, the site search found nothing for either, and 28 results without it.
- An episode search uses greekmtdb only when the IMDb series page yields no page for the episode, as for a series filed only under greekmtdb (Love Legend). A series' IMDb page already links the episodes it files under greekmtdb ids (`/view/greekmtdb:episode:<id>`, Abbott Elementary's sixth season).
- A failed greekmtdb lookup keeps the results the IMDb lookup found.
- Every result therefore matches the video's title or series, whatever the page calls it. A page reached by the video's IMDb id also gives `imdb_id` (movie), or `series_imdb_id` and, when the episode link carries the episode's IMDb id, `imdb_id` (episode). Bazarr+ scores these as the title or series and the year: without the year, an episode tops out at 220 of 330 points, under the default minimum of 80%. A page found by title gives the year only when its card's year equals the video's.
- An episode reached through a link labelled with its season and number matches both, whatever its release is called: live, 4 of 18 episode releases named neither in a form the provider reads (`Astrid et Raphaelle - Saison 7 Episode 5`, `The Chosen: ... | Season 6 | Episode 5`). The site can title a page in another language, such as French `Derrière les barreaux` for `Vis a vis`, which Sonarr calls `Locked Up`.
- GreekSubs.net answers `404` for a title or episode it does not carry. The search returns no results for it rather than failing, since the SDK counts a valid empty response as a success. Any other HTTP error still fails the search.
- Extracts `secCode` and one-use subtitle ids from the page before building `/dll/<subtitle_id>/0/<secCode>` download URLs.
- A `secCode` is single-use and bound to the `PHPSESSID` session that loaded the page. A valid one makes the `/dll/` GET serve the subtitle file itself (`Content-Disposition: attachment`); a used or foreign-session one gets a 302 to the home page. The gate GET does not follow redirects, so that refusal is recognized.
- The older gate page, whose hidden form fields had to be POSTed back for the bytes, is kept on purpose, in case GreekSubs.net serves it again. The POST does not follow redirects either: a redirect or an HTML page in reply is a refusal, which refreshes the token, rather than a subtitle.
- When the token is refused (a cached search result, an earlier download, another worker's session), reloads only the stored GreekSubs.net detail page in the current session, confirms the same subtitle id is still listed, then retries once with the new token.
- Leaves the encoding to the host, as the catalog guide asks. For Greek the host tries UTF-8 and then `windows-1253` first, which covers the live sample of 58 GreekSubs.net subtitles: 43 were `windows-1253` and 14 UTF-8. The worker used to report its own guess, with a `latin-1` fallback the host would have trusted over its own detection.
- Converts a subtitle served as UTF-16 or UTF-32 with a BOM to UTF-8 before normalizing its line endings. The one UTF-16 file in that sample ("Gladiator (2000) EXTENDED") used to come back with every line break doubled.
- A zip or rar download is handed to the host as `archive_b64`, with the episode, for host-side extraction. GreekSubs.net serves its season packs (`/view/legacy:season:<ttid>:<n>`, `/view/greekmtdb:season:<id>:<n>`) as zips. A 7z download is refused.
- Season packs are not offered as results. They are built automatically by the `AutoSeasonPack` and `AutoLegacySeasonPack` users, and in a live check (Game of Thrones seasons 3 and 8) each episode's files were exactly the rows of its own episode page.
- GreekSubs.net does not flag hearing-impaired subtitles; a release name with a standalone `HI` or `SDH` tag (not `non-SDH`) is reported as one, and is all a hearing-impaired-only request gets. The site has no forced subtitles, so a forced request returns nothing.
- Preserves uploader, upload date, download count, release info, and movie/episode match signals in Provider Hub result payloads. Release quality (source, resolution, codecs, release group) is matched by the host, which runs guessit on the release name.

## Validation Targets

- Fixture tests cover movie parsing, episode page selection, greekmtdb search results and title matching, searches without an IMDb id, match keys from IMDb pages and episode links, hearing-impaired and forced requests, language filtering, titles and episodes the site lacks, UTF-16 subtitles, zip, rar and 7z downloads, direct and legacy-form downloads, and bounded refresh of a refused token against the matching detail-page row.
- Live smoke should use Greek language (`ell`) and a video with a current IMDb id on greeksubs.net.
