# Changelog

## 0.3.12 — 2027-01-01

- **Ask before translating a video that already has subtitles in your language:** Settings → General → *Ask me on import* (`EXISTING_SUBS=ask`). You get an ntfy notification with **Translate** and **Skip** buttons; the same buttons are on the dashboard and the job page. Nothing is read or paid for until you answer. Episodes of one show that are waiting together share one question. The buttons need a public address that your phone can reach.
- **Models without a known price are no longer counted as free:** their cost is estimated at $4/$20 per 1M tokens, so the monthly cap still stops them, and the job says so. Claude Opus 5.6 and Sonnet 5.6 are in the price list.
- **Paused jobs resume in a new month** even if the service was not running when the month changed.
- **A batch answer is never bought twice:** it is kept until its subtitle is written. Running out of AI credit during the last fixes pauses the job instead of failing it, and it continues from the kept answer.
- **Film notes use the film's description from Radarr** (before, only series had one).
- **Films with the same title no longer share notes and settings:** the key of a film now includes its year, and titles in non-Latin scripts get their own key instead of all sharing `unknown`.
- `/metrics` has the new state `waiting_answer`.
- **Upgrade note:** nothing to set. At the first start, existing film notes, corrections and settings move to the new keys. If you have a series titled only in a non-Latin script, save its notes again on its page.

## 0.3.11 — 2026-12-29

- **Cancel a job:** a **Cancel** button on the job page and in the dashboard list, and `POST /api/jobs/{id}/cancel`, for queued, waiting, paused, batched and running jobs. Reading a large video stops at once, no new AI request is started, and no subtitle file is written. A request the AI is already answering is still charged, and its cost is recorded. A cancelled job stays cancelled after a restart; **Retry** runs it again.
  - *Backlog:* the provider's batch is cancelled when no other job needs it (a single request in a batch can't be). Parts that were already finished are charged, and that cost is added to the job when the batch ends.
  - *Automatic translation off:* when you turn it off for a series or film that still has unfinished jobs from an import, its page offers to cancel them.
- **Folder check before translating:** the job first checks that it can create a file next to the video. If it can't (folder permissions, read-only mount), it fails at once with the folder's name and nothing is spent. Backlog jobs are checked before the batch is sent.
- **A failed write no longer loses the translation:** it is kept in `config/failed/` (30 days), and **Retry** writes it without translating again.
- **Costs are recorded as they are spent:** a job that fails, is cancelled, paused or interrupted halfway now counts against the monthly cap with what it really cost (before: $0), and a retry adds to the job's cost instead of replacing it.
- `/metrics` has the new state `cancelled` and the storage kind `failed`.
- **The container log shows what happened to every job:** queued, running, waiting for a source, done (with cost), skipped, failed, needs review and paused, one line each with the title and the reason. Problems are logged as warnings, so a log server can filter on them. Before, most outcomes were only visible in the web UI.
- **Upgrade note:** nothing to set. The database gets one small new table at the first start. Costs of jobs that failed before this version can't be recovered; they stay at $0.

## 0.3.10 — 2026-12-12

- **No more half lines in very long films:** when the model's answer hit its output limit, the line being written at that moment was kept cut off. It is now thrown away and requested again with the rest.
- **Very long films are translated in parts:** with Claude, more than 1,600 cues are split evenly into separate requests, so the answer stays clear of the output limit. Normal films and episodes still go in one request.
- **Three-line subtitles become two before translating** (common in closed captions), and a three-line answer that fits on two lines is rewrapped locally. Before, every such line needed a paid fix.
- **Out of AI credit = paused, not failed:** when the AI account is empty, jobs are paused, tried again every hour, and one notification is sent per day. *Resume paused jobs* retries at once.
- The log shows how many output tokens were thinking, when the provider reports it.
- **Upgrade note:** nothing to set. If an earlier job's log says *output truncated*, check the last line before the cut in the editor (it is the cue just before the re-requested ones), or re-translate.

## 0.3.9 — 2026-12-08

- **Stacked subtitle lines are joined before translating:** some SRT tracks store each line of a two-line subtitle as a separate cue with exactly the same timing (seen on a web release where 61 % of the cues were such fragments). The model then got half-sentences and had to translate them in the source's word order, and players stacked the cues on screen, often with the lines in reverse order. Cues with the same start, end and position are now merged into one two-line cue when an SRT is loaded, so the model sees whole sentences and the output has one cue per subtitle (on that film: 1,449 cues instead of 2,079, half as many lines flagged). ASS files are unchanged: there, events with the same timing are usually separate signs. Sound descriptions split across two cues are whole again and are dropped before translation, as single ones always were.
- **Upgrade note:** translations made earlier from such a source keep their fragments. Re-translate them to get the merged version (job page → **Re-translate**; the old file stays in the editor's history). To find them, look for a source subtitle whose cues often share identical timestamps.

## 0.3.8 — 2026-11-18

- **Re-imports never pay twice:** CaptionizeRR now keeps its own copy of every translation it writes or you save in the editor (`config/kept/`, outside the library). When Sonarr or Radarr deletes our subtitle together with the old file (an upgrade, or an upgrade loop re-importing the same release) and the same video comes back, the kept copy is lined up with it like any previous release: matching lines are reused, only changed ones are translated. For an identical re-import that's $0. Copies follow renames; translations made before 0.3.8 get a copy at the first start.

## 0.3.7 — 2026-11-18

- **One dashboard row per repeat import:** when Sonarr or Radarr imports a video we already translated again (an upgrade loop, a manual re-import), the earlier *translation already exists* rows are folded into the newest one, with a count (*imported 19 times*). Existing repeats are folded once at start-up. A repeat-import loop usually means the *arr scores the release name higher than the saved file (a custom format that matches the release title only), so it keeps "upgrading"; check its history.

## 0.3.6 — 2026-11-17

- **Subtitles from the audio when a video has none** (Whisper): the last resort after the video's own text tracks, subtitle files next to it and Bazarr (which still gets its 3-hour wait first). Whisper writes down what is said in the source-language audio; the words become readable subtitle lines (pauses, sentence ends, two lines, about 6 s on screen; repeated phrases over silence removed); then it is translated as usual and goes to review, labelled *from the English audio (speech recognition)*. Typical case: Blu-ray remuxes whose only subtitles are images (PGS). Settings → Connections → Whisper → *Make a subtitle from the audio when a video has none* (`SPEECH_SOURCE`, on by default). No AI cost; a few minutes of the Whisper machine per episode (15 min for a 70-min episode on a 4-core NUC). Measured on a 70-minute episode against its real English subtitle: 89 % of the spoken words caught, timing within 0.25 s typically, every line within two lines of 42 characters and 6 s.
- README status line no longer names a version; the GitHub description mentions OpenAI-compatible models and Whisper.

## 0.3.5 — 2026-11-17

- **Renames keep everything with the file:** when Sonarr or Radarr renames a video, our subtitle files already followed it; now the job history, the editor's previous versions, the stored source copy, the record of deliberately skipped lines and the OpenSubtitles share record follow too. Before, a renamed episode showed as *Video deleted* on the dashboard with no Edit button, and the editor and re-sync lost the stored source. Verified live with a real Sonarr rename.
- Docs and website: renames, large files and existing subtitles in the README; OpenSubtitles and Prometheus in the architecture overview; two more feature cards on the website (*Your library at a glance*, *Share or keep*).

## 0.3.4 — 2026-11-17

- **Editor has the job page's actions:** Download, Share…, Re-translate, Re-sync to speech (with Whisper) and *Job & history* sit at the top of the editor, instead of a lone "Share on OpenSubtitles" link.
- **Large files:** getting at a subtitle track means reading the whole video (a 4K remux is 50–80 GB; over a network share that took 11 minutes for one film). Every text subtitle track is now extracted in that one pass and cached, so a forced track or another language doesn't cost a second read, and the job says "reading the video's subtitle tracks" meanwhile instead of showing nothing.
- **Videos that already have subtitles in your language** (often Blu-ray remuxes): the job notes which tracks it found, and *Settings → General → Videos that already have subtitles in that language* can skip them on import (default: translate anyway; a manual start always translates).
- **"Line split?" check:** two short neighbouring lines that share a couple of common words (e.g. «У неё есть брат.» / «То есть у неё был... был брат.») are no longer flagged; at least three shared words are needed. That false alarm alone could send a film to review.
- The note about subtitles already in the video names an untitled track "an untitled track" instead of its format.
- Notes drafted for a film are labelled "film notes" (and point to the film page), not "series notes"; the editor heading for a film drops the quality tag ("Film (2008)", not "Film (2008) Remux-2160p").

## 0.3.3 — 2026-11-17

- **Language-neutral interface:** series and film tables have one **Translation** column with an entry per target language ("DE · Edit", "IT · Not translated", "ES · Review") instead of a column headed with a language code; language codes are shown in capitals as values everywhere (dashboard *Language* column, editor list, film page with the language's name). Examples in the setup wizard, error messages and docs no longer suggest Russian (`de`, or `es, fr`); the internal fallback target language is no longer Russian. No language is preset: the setup wizard asks.

## 0.3.2 — 2026-11-17

- **Library films read like episode rows:** a column per language with **Edit** / **Review** or *Not translated* (instead of "ru not yet"); every film can be selected, with the same "already translated, will be replaced" warning as episodes. Series pages say *Not translated* instead of a dash. The film estimate shows the price of a film (about twice an episode).
- **Translating several films at once** now uses each film's own languages and notes (they were ignored when films were selected together on the Library page).

## 0.3.1 — 2026-11-17

Fixes from the first full season run after 0.3.0:

- **Editor is easy to reach:** an **Editor** item in the top menu opens a page with the translations waiting for your review first, then the latest ones, each with **Review** / **Edit**, and a search. Series and film pages have real **Edit** / **Review** buttons instead of a bare ✓.
- **Editor text boxes no longer collapse:** opening the editor through *Review* shows only flagged lines; the hidden boxes were sized at zero and stayed slivers when you switched to *All*. They are now sized when shown, on window resize, and have a minimum height.
- **Reviews close when you fix them:** saving in the editor closes the job's review when nothing serious is left (only soft notes such as a possible speaker label); **Mark as reviewed** in the editor and on the job page accepts a file as it is (e.g. a fast line nobody can shorten). Before, a review stayed pending after the line was fixed.
- **Speaker-label check:** a colon that introduces quoted speech ("я так и сказал: «Ох»") is no longer reported as a kept speaker label. Soft notes on a finished job read "small notes left (no review needed)".
- **Videos that can't be read right now** (a file still seeding in a torrent client, hardlinked on a network share, answers "Invalid argument") make the job wait and retry every 30 minutes for a day instead of failing; re-sync jobs too.

- **`captionizerr eval`:** `--only` limits the run to cases whose name contains a string (repeatable); `--keep DIR` saves each model's lines as `DIR/<case>.json` (private, like the cases) for reading side by side. OpenAI-compatible models now get the `--effort` you pass, or the effort saved in the web UI; the CLI reads the UI-saved settings (read-only) instead of only the environment, so a model is measured the way it translates.

## 0.3.0 — 2026-11-16

- **Film pages:** a film in the Library opens its own page: status per language with editor, download, share and job links; **Translate** / **Translate again** / backlog; its history; film settings (translate automatically on import, languages, swearing tone) and film notes, which the AI can draft from the overview and the film's own subtitles.
- **Series page markers:** each episode shows what happened to its translation (*needs review*, *source cut short*, *ending completed*, *re-synced*, *in progress*, *failed*) and links to its job. Columns have fixed widths, so seasons line up.
- **When to use Whisper:** Settings → Connections → Whisper → *Use it automatically for*: downloaded subtitles and completed endings (default), every translation including built-in tracks, or nothing but the **Re-sync to speech** button (`SPEECH_SYNC=auto|all|off`).
- **Setup wizard:** the media step offers an optional Whisper address with a test.
- **In progress** on the dashboard names the running job and its current step ("translating 700 lines from the built-in English track", "listening to the audio") and how long it has been running.
- **Job page:** all actions (editor, download, share, re-translate, re-sync, retry) sit in one row under the title.

## 0.2.9 — 2026-11-16

UI polish after a full review of every page on desktop and phone:

- **Dashboard on phones:** each translation is a compact card (title, details, time · language · model, state, cost, actions) instead of a table cut off at the right.
- **Replaced translations hidden:** older versions of files that were translated again no longer fill the list; a note says how many are hidden, with **Show them**.
- **Plain words:** details read "755 lines from the built-in English track, its missing ending from a downloaded subtitle; 23 lines checked and fixed" instead of "755 cues from en (embedded + sidecar ending); 23 flagged, 0 open". Only the display changed.
- **Job page:** a **History of this file** list (translations, re-syncs, editor work) links every job for that episode; re-sync jobs show **Free** instead of a table of zero tokens; the source reads "imported by Sonarr", "started by hand", "re-sync to speech".
- **Editor:** lines left out on purpose (TV promos, adverts the model confirmed) are shown greyed out as *skipped on purpose* instead of red "empty", and no longer count as flagged. Recorded with each new translation and kept in step by re-sync; for older files, the last translation's state decides.
- **Share:** the suggested OpenSubtitles comment says where the subtitle really came from (the release's own track, completed from another subtitle, or a downloaded one) and whether its timing was checked against the speech.
- "Other spend" is now **Other activity**; line re-translations are titled "Show S02E05: line 13" instead of the file name.
- Settings: storage sizes in KB/MB (no more "0.0 MB"), short swearing options with a hint, whole numbers without a trailing ",0".

## 0.2.8 — 2026-11-16

- **Sync to speech (Whisper):** connect a speech-to-text service (Settings → Connections → Whisper; any whisper-asr-webservice-compatible server, or the small faster-whisper one in `deploy/whisper`). Each subtitle line is found in the transcript of the audio, and the timing follows the speech:
  - endings taken from another release (cut-off tracks) are moved onto the speech; on one test episode the Bazarr ending was 3.7 s early, because that release is edited differently right after the cut;
  - downloaded subtitles are synced to the speech before translating;
  - each translation's page has **Re-sync to speech**, which re-times the existing file without re-translating (free; the old timing stays in the editor's history).
  Matching is word by word, so music and effects don't fool it; a line whose words land in two places isn't trusted, outliers are ignored, and the track's own habit of how early it shows a line is kept, so a track that's already right is left alone; lines less than 0.5 s off are not touched.
- Interrupted jobs are requeued only when the service starts (opening the database from the CLI or a script no longer flips a running job back to queued).
- The line an embedded track stops on is kept when the ending comes from another file (it could be dropped when that file was timed earlier).

## 0.2.7 — 2026-11-16

- **Incomplete source tracks:** a built-in subtitle track that stops early (its last line stretched over the rest of the video, or nothing for the last quarter) is now detected. A complete subtitle file next to the video in the same language is used instead; otherwise Bazarr is asked for one and the job waits up to 3 hours, then translates what there is, shortens the stretched line and goes to Needs review with a note saying where the source stops. Any source line longer than a minute is shortened. Found on WEB-DL releases whose English CC tracks end 5–14 minutes early.
- **Edge cases of that check:** a long last line only counts as a cut when it reaches the end of the video (a song over the credits doesn't make a job wait); a line stretched over a minute in the middle of a track sends the job to review, since dialogue may be missing there; a Batch result is applied to the exact source it was built from, so a subtitle arriving while the batch runs can't shift the line numbers; a video that can't be read (e.g. a network-share hiccup) fails with a readable message.
- **Downloaded subtitles are lined up before use:** the built-in track is kept for everything it covers (its timing is exact) and only the missing ending is taken from the downloaded subtitle, lined up on the lines both share in the 5 minutes before the cut (within 0.1 s in testing) (shift and stretch: a file made for 25 fps drifts by minutes otherwise, and Bazarr's sync only shifts). A file that doesn't line up closely is not used. The original file is never changed: the combined copy lives in the cache.

## 0.2.6 — 2026-11-16

- **Notes for removed series:** Settings → System can check for translator's notes, correction logs and per-series settings whose series or movie is no longer in Sonarr or Radarr, and delete them one by one. Nothing is deleted automatically (a series downloaded again reuses its notes). Nothing is listed or deleted while Sonarr or Radarr can't be reached, and each Delete checks again first.
- **Deleted videos:** when a series or movie is deleted on the server, its rows on the dashboard and its job pages are marked "Video deleted" and lose Edit, Retry, Download, Share and Re-translate. The rows stay so the month's spending still adds up. Nothing is marked while the library folder is unreachable (e.g. a network share that isn't mounted).

## 0.2.5 — 2026-11-16

- **Dashboard:** an older translation of a file that was translated again is marked "Replaced by a newer translation" and loses its Edit button. Its job page links to the newer job.
- **Job page:** Editor, Download, Share and Re-translate sit together in one row.
- **Costs:** estimates on the series and library pages show three decimals below $0.10 (e.g. $0.008).
- **OpenSubtitles upload fixed for episodes:** the title lookup now uses the episode's own IMDb ID (OpenSubtitles' `IMDBEpisode`) instead of the series' ID, which OpenSubtitles refuses for episode files. Uploading an episode under the series ID is caught with a clear message, and upload errors are logged.
- **Download:** the share page and each job's page can download the translation, under exactly its name on disk, to share it by hand.
- The share form credits the model that made the file, not the model selected now.
- **Docs:** re-translate, download, effort settings (`CAPTIONIZERR_OPENAI_EFFORT`, `CAPTIONIZERR_OLLAMA_EFFORT`) and automatic prices are documented. The README's safety section now says exactly which files can be replaced.
- **Cleanup:** removed unused imports and variables.

## 0.2.4 — 2026-11-16

- **Re-translate:**
  - A button on a job's page, and the series page can now select already-translated episodes.
  - The file (and its forced track) is replaced. The previous version stays in the editor's history.
  - Retrying a "needs review" job may now replace its own file; before, it was skipped as "already exists".
- **Effort for other providers:**
  - OpenAI-compatible gets a reasoning effort setting (model default / minimal / low / medium / high). It's dropped, with a note, if a model rejects it.
  - Ollama gets thinking off / low / medium / high, falling back to plain on/off or none for models without levels.
- **API key fields:**
  - Aligned with the other fields.
  - They say **✓ Saved** or **Not set**, with the key's last four characters and the date it was saved.

## 0.2.3 — 2026-11-16

- **Web UI:**
  - The name is shown as **CaptionizeRR** on the web pages and the website.
  - The Translations list has a **Model** column, and each job's page names the model that did the work.
  - Long job notes are shortened to two lines; the full note shows on hover and on the job page.
  - Sub-dime costs show three decimals (e.g. $0.008 per episode).
  - System → "Changed here" uses readable setting names.
- **CLI:** `captionizerr translate` now requires `--lang` instead of silently defaulting to Russian.
- Examples on the website, in the README and in the UI no longer assume Russian.
- **Review accuracy:**
  - Short ALL-CAPS on-screen text such as `TEST SUBJECT: AI COLEMAN` is no longer mistaken for a speaker label.
  - Style-only issues (a leftover speaker label, lost italics) still get a fix attempt, but no longer put a whole job into "needs review".
  - The editor's flags now come from the pipeline's own validator, with the same tolerances, so the editor and the job status never disagree.
  - A job's detail names its open lines ("open: #296 …"), and **Review** opens the editor on the flagged lines.
- `deploy/deploy.sh` waits for running translations before restarting (`--force` to skip).
- **OpenAI-compatible providers:**
  - Uses `max_completion_tokens` where required (newer OpenAI models such as `gpt-6-luna`), adapting to whichever parameter a server names, and drops an unsupported `temperature`.
  - API errors are shown readably.
  - The Base URL is prefilled with OpenAI's address.
- **Automatic prices:**
  - **Find models** lists your provider's models.
  - Picking one (or pressing **Test**) fills in its price and shows the cost per episode.
  - Sources: the built-in table (Anthropic), OpenRouter's live prices, the LiteLLM community price list, and $0 for local servers. They're cached for 24 h and used offline when stale.
  - A warning appears when $0 prices would leave the budget cap blind.
  - The built-in Anthropic prices are cross-checked against the published list.
- OpenSubtitles login errors explain the one-time opensubtitles.org sign-in.
- **Switching vendors or models keeps costs correct:**
  - Each job records its model. "Per episode" estimates use the current model's own history, otherwise its price; before, they averaged across models.
  - Editor line re-translations are priced by the model that did them; before, they were always priced as the Anthropic model.
  - An open backlog batch is still collected after switching away from Anthropic.
  - An unknown price is stated in the job's detail instead of silently counting $0, and dated snapshot model names are priced.
  - The CLI uses the same keys (including keys saved in the UI) and price lookup as the service.

## 0.2.2

Documentation release: **the application is unchanged from 0.2.1** apart from the version number. No need to upgrade for fixes.

- **Project website:** https://captionizerr.github.io/captionizerr/ (published from `site/` by GitHub Pages). It includes:
  - a side-by-side example, with Captionizerr's real output for an original scene next to an illustrative literal translation;
  - architecture diagrams, a UI tour, features, measured cost and quality, quick start, security and a FAQ.
- The README and the repository homepage link to the website.

## 0.2.1

Security and documentation fixes from a full review. Upgrading is recommended; nothing to change.

- **Fixed (security):**
  - A crafted editor request could use a series name to read `.md` files outside `config/context/` (sent to the AI as notes) or append to files outside `config/feedback/`. Series keys are now checked wherever they become file names.
  - "Back"/"next" links accepted `/\host`, which browsers treat as another site (open redirect). They now accept local paths only, including in "Translate selected".
- The image no longer carries pip build leftovers. `.dockerignore` and `.gitignore` keep `.env`, `secrets/`, `config/` and databases out of builds and commits.
- **Docs:**
  - The configuration page wrongly said secrets can only be set in the environment.
  - SECURITY.md now describes the current protections and recommendations.
  - The README reports the measured local-model comparison.

## 0.2.0

**Set everything up in the browser.** A fresh install opens a setup wizard (login, AI provider and key, languages and budget, Sonarr/Radarr, media server); no config file is needed any more.

- **Settings** are split into General, AI provider, Connections, Security and System. The separate "AI providers" page merged in; old URLs redirect.
- **Keys and passwords in the UI:**
  - stored in `config/secrets.json` (mode 600), never in the database, never shown back (write-only fields);
  - the UI password is a salted PBKDF2 hash;
  - secrets from files (`*_FILE`) or the environment still win, and show as "Set on the server".
- **Test button for every connection** (Anthropic, Ollama, OpenAI-compatible, Sonarr, Radarr, Jellyfin/Emby, Plex, Bazarr, ntfy, OpenSubtitles), all read-only or free.
- **One-click webhooks:** "Set up webhook" creates or updates Captionizerr's webhook in Sonarr/Radarr (Basic auth; import, upgrade and rename) and confirms with the app's test event. Making a new webhook key updates connected webhooks automatically.
- **Security:**
  - every secret accepts `<NAME>_FILE` (Docker/compose secrets);
  - webhooks authenticate with HTTP Basic (the key as the password) instead of a key in the URL; `?apikey=` still works;
  - 10 failed logins or keys lock an address out for 15 minutes;
  - SECURITY.md has a Caddy HTTPS recipe.
- **Dashboard:** "Needs attention", "In progress" and budget at a glance; the list shows translations, with filters and an Edit button; editor and notes costs sit under "Other spend".
- **Library:** search, an "only with untranslated" filter, and translated progress per series.
- **Editor:** compact rows with ↻ per line; lines without dialogue hidden by default; dropped subtitle-site credits no longer count as flagged.
- **Fixed:**
  - "Set up webhook", line re-translation and OpenSubtitles upload no longer block the server (the webhook setup deadlocked waiting for Sonarr's callback);
  - the example `docker-compose.yml` had invalid YAML;
  - first-run setup could replace a webhook key passed in directly.

**Upgrading from 0.1.0:**
- Nothing to do: existing environment variables and settings keep working, and an already configured instance skips the wizard.
- Optionally move your webhooks to the new auth with **Settings → Connections → Re-create webhook**.

## 0.1.0 (first public release)

- Sonarr/Radarr webhooks, job queue, monthly budget cap with estimates, ntfy notifications, Jellyfin rescan, Prometheus metrics.
- Translation pipeline: whole-episode requests with prompt caching, validation (reading speed, length, leftovers, line boundaries, tags), targeted fix rounds.
- Sources: embedded text tracks, sidecar files, and a Bazarr fallback (download + sync); any source language.
- SRT and ASS (styles, signs, drawings and karaoke preserved).
- Web UI: dashboard, library (translate existing episodes and films), series settings and notes, side-by-side editor with per-line re-translate, settings, providers, storage and cleanup.
- Providers: Anthropic (with Batch API backlog at half price), Ollama (local), OpenAI-compatible.
- Optional login for the web UI; daily housekeeping including orphan cleanup and a daily DB snapshot.
- Upgrades re-time the previous translation (keeping edits) instead of re-translating; forced tracks get `.forced` translations.
- Open backlog batches are reserved against the budget; the editor opens without blocking while a source track is extracted.
- Plex and Emby rescans; the Settings page shows overrides of environment values with reset.
- Opt-in "Share on OpenSubtitles" (AI-translation flag, duplicate check, review confirmation).
- Validator flags leftover speaker labels and lost italics.
- `captionizerr eval` / `eval-build` quality check-set (chrF), `backfill-sources`, `--provider` for the CLI.
