# GreekSubs.net Provider Notes

GreekSubs.net is a Greek-only movie and episode subtitle source. It is not the same site as greeksubs.pro. The provider id stays `greeksubs` because it replaces the Bazarr built-in provider of that name.

## Behavior Preserved

- Looks up movie pages by movie IMDb id at `/en/view/<ttid>`.
- Looks up episode pages through the series IMDb page and the matching Season/Episode link.
- Episode links carry the episode title in their slug, often non-ASCII and served garbled (`un-mal-dÃ­a`, `Ã‰pisode-1.1`). They are requested percent-encoded as UTF-8, as a browser does; urllib refuses a non-ASCII URL, which crashed the search for Vis a vis season 1, Élite and Babylon Berlin.
- GreekSubs.net also files titles under its own catalogue, at `/view/greekmtdb:<id>`, with no IMDb id anywhere on the page. In December 2026, 18 of the 28 titles on its latest-uploads page were filed this way. Crossplot, Hands Across the Table and The Satanic Rites of Dracula answer `404` by IMDb id. Mamma Roma has both pages: the IMDb one lists two subtitles and the greekmtdb one a third, uploaded later.
- The site search, `/search/<title>/all`, lists greekmtdb pages, with each card's title, year and kind (`ΤΑΙΝΙΑ` or `ΣΕΙΡΑ`). `/search/<title>/movies` does not list them. The query spells spaces as `+`, since the site redirects to that form, and drops `/`, which it answers with `404`.
- A movie search always looks up greekmtdb pages besides the IMDb page, and merges up to two whose title (or an alternative title) and kind match, and whose year is within one of the video's. Words are compared without case, accents or punctuation, and without the season span the site appends to series titles (`Love Legend (S01)`, `Abbott Elementary (έως S06E07)`).
- An episode search uses greekmtdb only when the IMDb series page yields no page for the episode, as for a series filed only under greekmtdb (Love Legend). A series' IMDb page already links the episodes it files under greekmtdb ids (`/view/greekmtdb:episode:<id>`, Abbott Elementary's sixth season).
- A failed greekmtdb lookup keeps the results the IMDb lookup found.
- Every result therefore matches the video's title or series, whatever the page calls it. The site can title a page in another language, such as French `Derrière les barreaux` for `Vis a vis`, which Sonarr calls `Locked Up`.
- GreekSubs.net answers `404` for a title or episode it does not carry. The search returns no results for it rather than failing, since the SDK counts a valid empty response as a success. Any other HTTP error still fails the search.
- Extracts `secCode` and one-use subtitle ids from the page before building `/dll/<subtitle_id>/0/<secCode>` download URLs.
- A `secCode` is single-use and bound to the `PHPSESSID` session that loaded the page. A valid one makes the `/dll/` GET serve the subtitle file itself (`Content-Disposition: attachment`); a used or foreign-session one gets a 302 to the home page. The gate GET does not follow redirects, so that refusal is recognized.
- The older gate page, whose hidden form fields had to be POSTed back for the bytes, is still handled if GreekSubs.net serves it. The POST does not follow redirects either: a redirect or an HTML page in reply is a refusal, which refreshes the token, rather than a subtitle.
- When the token is refused (a cached search result, an earlier download, another worker's session), reloads only the stored GreekSubs.net detail page in the current session, confirms the same subtitle id is still listed, then retries once with the new token.
- Reports non-UTF-8 subtitles as `windows-1253`, or `iso-8859-7` when `windows-1253` cannot decode them, not `latin-1`, so Greek text decodes correctly. In a live sample of 58 GreekSubs.net subtitles, 43 were `windows-1253` and 14 UTF-8.
- Converts a subtitle served as UTF-16 or UTF-32 with a BOM to UTF-8 before normalizing its line endings. The one UTF-16 file in that sample ("Gladiator (2000) EXTENDED") used to be reported as `latin-1`, with every line break doubled.
- A zip or rar download is handed to the host as `archive_b64`, with the episode, for host-side extraction. GreekSubs.net serves its season packs (`/view/legacy:season:<ttid>:<n>`, `/view/greekmtdb:season:<id>:<n>`) as zips. A 7z download is refused.
- Season packs are not offered as results. They are built automatically by the `AutoSeasonPack` and `AutoLegacySeasonPack` users, and in a live check (Game of Thrones seasons 3 and 8) each episode's files were exactly the rows of its own episode page.
- Preserves uploader, upload date, download count, release info, and movie/episode match signals in Provider Hub result payloads.

## Validation Targets

- Fixture tests cover movie parsing, episode page selection, greekmtdb search results and title matching, language filtering, titles and episodes the site lacks, UTF-16 subtitles, zip, rar and 7z downloads, direct and legacy-form downloads, and bounded refresh of a refused token against the matching detail-page row.
- Live smoke should use Greek language (`ell`) and a video with a current IMDb id on greeksubs.net.
