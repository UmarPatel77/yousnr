# YouSNR

*All signal, no noise.* YouTube → You**SNR**, as in signal-to-noise ratio.

YouTube-style transcript pages at `yousnr.com/<videoID>`, hosted free on GitHub Pages.
Just the transcript, with chapter headings, timestamps, search, copy and .txt/.srt download. Pictures and the video itself come in only when you ask for them.

**Video frames.** Click a line or paragraph to see what the video looked like then, and press ▶ to play it from there (see *Play it in the picture box*). The pictures are YouTube's own preview frames (the ones you see when you drag along the progress bar: up to 320×180, a few seconds apart), loaded by the visitor's browser straight from YouTube. YouSNR saves where they are when a video is fetched (`data/frames/ID.json`), and in the background it scores every frame by how much it stands out from the video's usual shot, so a click shows the frame that matters in that stretch (a slide, a screenshot, a cutaway, even one that's up for a second or two), with a strip of the stretch's other frames underneath; clicking one shows it and moves ▶ there. Older videos get their frames in the background through yt-dlp, about 30 an hour; `yousnr frames --all` does them now. Scoring needs Pillow (in requirements.txt). If YouTube has no preview frames for a video, a click opens YouTube like before.

**Pictures beside the words.** Where a video shows something worth seeing (a slide, a chart, a screenshot, a page of handwriting, a cutaway), a picture of it sits under the line where it first appears, with a ▶ time that plays the video from there, in the picture box. YouSNR picks them when it scores the frames (`frames.py`, `pick_moments`):
- **No pictures of the usual shot.** The talking head, a second camera angle that keeps coming back, a static podcast screen, black frames.
- **One picture per slide.** A slide that builds up (bullets appearing, handwriting filling a page) is shown complete, at the time it first appeared.
- **Spaced out.** At least 10 seconds apart, with a sensible number per video.

Pictures load only as you scroll to them. *Hide pictures* turns them off (the page remembers), and they step aside while you search. `yousnr frames --show ID` lists a video's pictures.

**Play it in the picture box.** ▶ turns the picture into YouTube's own player, in the same place and size. Double-clicking a line, or clicking a picture beside the words, starts it straight away.
- **The page follows along:** the words being said are marked and kept in view, the strip shows the frames around them, and the caption says who's talking when YouSNR knows. If you scroll away it leaves you alone until you come back; clicking the time in the player's corner takes you to the words.
- **Tap any line** and the video jumps there. In paragraphs and Speakers, it's the words you tap, not the start of the paragraph.
- **Scrolled out of sight,** the player waits in the corner, and on a smaller window the page moves over to make room (on a phone, it's at the top). *Close* or Esc ends it.
- **Changing tab** keeps it playing in browsers that can move a playing frame (Chrome and Edge 133+, Firefox 144+, not Safari yet); elsewhere the box reopens at the same moment, ready to play. Chapters pauses it.
- **Nothing is loaded from YouTube's player until you press ▶**, and then it's the youtube-nocookie.com one, never smaller than the 200×200 YouTube asks for. If the video's owner doesn't allow playing on other sites, the box says so and links to YouTube.

**Speakers** is a third tab, next to Chapters and Transcript, on videos where two or more people really talk: the same words, laid out by who says them.
- **Set like a printed interview:** a narrow column of serif text, about 64 characters a line (45 to 75 is what reads best; the Transcript tab runs to about 109), with first names and times in the margin, space instead of boxes, and colour only on the names. On a phone the name and time go above the words. A "Right." or "Yeah." in the middle of someone's turn is set inside it, in brackets (an "Explain that." gets a turn of its own), and sound tags like [laughter] are small and grey. Nothing is left out.
- **Who:** the names at the top show each person's share of the words; click one to read only them. Search, Copy, .txt, *Hide timestamps* and *YouTube's original* work here too, and the page remembers which tab you read in.
- **How it's worked out** (`speakers.py`):
  1. Claude Haiku reads the title, description and parts of the transcript: do two or more people really talk? One person: remembered, nothing more to pay.
  2. AssemblyAI listens to the whole video once and tells the voices apart. A new video uses the audio its word check just downloaded; it's deleted right after.
  3. Its words are lined up with YouTube's. Only where each person starts is saved (a line, and a word in YouTube's own version of it, which never changes), so no word changes and later word fixes can't move anyone. A change of voice that AssemblyAI puts in the middle of its own sentence moves to the end of a sentence up to three words away.
  4. Claude Sonnet says who each voice is, and two voices with one name become one person (hosts often record the intro and ads on another microphone). A name is kept only if it's written in the title, channel, description, chapters or transcript, and if no other voice says "I'm …" with it. Otherwise it says "Host", "Guest" or "Speaker 2".
- **Cost:** $0.23 per hour of conversation ($0.21 + $0.02, AssemblyAI) plus a cent or two for Claude. `YOUSNR_SPEAKERS_BUDGET` caps it (dollars a month, default 10, separate from the word checks' cap; 0 turns the feature off). This month's spending is in `data/_speakers_usage.json`, not published. The header's "What these mean" shows what's left.
- **Without Claude credit:** a video listed in `data/speakers/who.json` needs no Claude at all. Claude read its transcript beforehand, in the app, and wrote down who talks and a few stretches that are certainly theirs. The voices are then matched to those lines, and if they don't fit, there's no tab. Everything else waits until Claude answers again. A tab worked out by reading alone, without the audio, says so on the page.
- **When:** a new video right after its word check, usually a few minutes after it's added; an open page shows the tab without a reload. Older videos follow in the background, most-viewed first, at most `YOUSNR_SPEAKERS_PER_HOUR` conversations an hour (default 6).
- **Fixing one:** `yousnr speakers VIDEO --show` lists its people and first turns. `--name "2=Alex Spiro"` names one by hand (the server then leaves that video alone), `--hide` takes the tab away, `--force` listens even if Claude heard one person, and replaces speakers that were put right by hand (otherwise those are left alone). Running it again without `--fresh` is free: AssemblyAI's full answer is kept on the server in `cache/speakers/`. Results are in `data/speakers/ID.json`.

**Paragraphs** switches the transcript from YouTube's lines (which break mid-sentence) to sentence paragraphs: each paragraph starts at the start of a sentence and runs a few sentences, breaking earlier after a question or where a new speaker or topic likely starts ("So,", "Yeah,", "Okay"…), and at chapter headings. When a paragraph starts partway through one of YouTube's lines, its time is estimated from where the words sit in that line and shown with a ~ (about then; it links to that second). Search, Copy, .txt and *Hide timestamps* follow the view; .srt stays in YouTube's lines. The page remembers the choice. It's all done in the page, so every video has it, including new ones.

**What's left**, in the header of every page, live from the server (hidden when it's offline, refreshed every minute, red under 15%).
- **Each tile** shows what's left in dollars, then in the service's own unit and when it refills:
  - **Word checks** "$4.88/$5 · ≈ 9.6 h of audio · resets Jan 1": YouSNR's monthly cap for ElevenLabs and AssemblyAI together.
  - **Pangram** "$4.80/$5 · 24 checks · resets Jan 1".
  - **ElevenLabs** shows its account's credits and renewal date when its key can read them.
  - **AssemblyAI** (or Pangram) shows its account balance if you tell YouSNR what it is: put `YOUSNR_BALANCE_ASSEMBLYAI=10` (or `_PANGRAM`) in `~/.config/yousnr.env` with what its dashboard shows right now, and YouSNR subtracts what it spends from then on. After a top-up, set the new balance.
- **Clicking a tile, or "What these mean"** opens the details. For each service: how it charges, in its own unit (ElevenLabs $0.20 an hour of audio plus $0.05 for key terms; AssemblyAI $0.21 plus $0.05, billed to the second; Pangram $0.05 per 100 words), what YouSNR used this month, and how its account refills. Speakers has a cap of its own, in its own entry. ElevenLabs credits renew on the plan's billing date and roll over, up to twice the plan. AssemblyAI is prepaid and never expires. Pangram is prepaid credits. YouSNR's own caps reset on the 1st. The rates are in `PRICES` in `correct.py` and in `pangram_settings()`; check them against the price lists, which the details link to.
- **The details sit in the header,** so they scroll away with it, and close once they're out of sight.
- **Where it lives:** the tiles are `templates/meters.css` and `meters.js`, shared by every page. The numbers are public: anyone can see them on the page or at `/api/meters`.

**Live streams**, in the header beside the tiles, says the last 5 minutes of a stream are free and what catching up on more costs, with a link to [/pricing](https://yousnr.com/pricing/). It goes under the tiles where there's no room beside them, and on a phone it's one line. It's `templates/streams.html`, styled in `meters.css`; the price comes from `PRICE_CENTS` and `HOURS` in `catchup.py`.

**Donations.** Under the tiles: "♥ Keep these topped up: Buy Me a Coffee · GitHub Sponsors" (it turns into "Running low" when a tile is red, and stays when the server is offline). When a visitor's Pangram check can't run because the month's checks or Pangram's credits are used up, the card offers the same links. The links are `DONATE` near the top of the "donations" part of `yousnr.py`. `.github/FUNDING.yml` adds the Sponsor button to the GitHub repo.

**In their words** sits at the top of each page: a few fragments of the transcript, joined with …, that are what the video *was*, not what it's about. Claude (Sonnet 5.5 by default) picks them for taste, not importance: the line that lands, the joke, the quirk, the take, even the mistakes, coherent or not. Fragments stay short (usually 2 to 8 words, never over 12, even in dense technical videos: "term … tech … phrase") and searchable: terms of art, names and coined phrases that lead somewhere if you google them, lifted where the speaker shows their own angle or use case rather than the textbook one. It's written about the smart version of the speaker: the wit first (flippant cuts, including ones that stop just short of the punchline so you finish it), and next to it the evidence that carries the argument: the named thing it all turns on, both sides of a comparison's figures, the person and telling detail that prove a point rather than a concept's bare name. Up to 16 fragments and 90 words. The same rules work for any kind of video, from programming to politics, game essays and true crime. When the instructions change, older excerpts are remade in the background after every video has one. The model only says where each fragment is; YouSNR copies the words out of the transcript itself and drops any fragment that isn't there word for word, so everything shown was really said. Each fragment jumps to its moment, and link previews show the fragments instead of the transcript's first line. A new video gets its excerpt the moment its word check finishes (the word check jumps the queue for new videos; with word checks off, straight away), so usually a minute or two after it's added. A page that's open shows it as soon as it's made, without a reload, and its "double-checking words" note then gives the check's result instead (the corrected words come with a reload). The published page gets it about a minute later (YouSNR normally publishes at most every 5 minutes; a new video's excerpt goes sooner, within GitHub Pages' soft limit of 10 builds an hour). Older videos are done in the background, most-viewed first, at most 20 an hour. A typical video costs about 1¢ (about 4¢ per hour of video). Results are in `data/excerpt/ID.json`. Settings in `~/.config/yousnr.env`: `ANTHROPIC_API_KEY` (turns it on), `YOUSNR_EXCERPT_BUDGET` (dollars a month, default 3; spending in `data/_excerpt_usage.json`, not published), `YOUSNR_EXCERPT_MODEL` (default `claude-sonnet-5-5`), `YOUSNR_EXCERPTS_PER_HOUR` (default 20). `yousnr excerpt VIDEO` makes or remakes one now; delete `data/excerpt/ID.json` to have the server redo it. If Claude refuses for a reason that would stop every video (the key, the account's credits, the model) or the month's budget is used up, the server pauses excerpts an hour at a time instead of marking each video failed. While it's paused, `status` prints "In their words PAUSED since …" with Claude's own words, and the header's "What these mean" opens with it (the state is in `data/_excerpt_pause.json`, not published). Claude answering again clears it, and so does a restart once the key works; the videos it missed are then made by themselves. A hand-picked excerpt (`"pinned": true` in its file, saved with `excerpt.pin()`, no limit on its length) is never remade by the server, and `yousnr excerpt` replaces it only with `--force`.

**Share cards.** When someone posts a yousnr.com/ID link on X, Discord, iMessage, WhatsApp or Slack, the preview picture is the video's "In their words" excerpt, set like the page (italic serif, grey … between fragments), with the title, channel and YouSNR under it. Without an excerpt, the preview uses YouTube's thumbnail.
- **Where they live:** `docs/ID/card.png`, 1200×630, about 85 KB, made with Pillow by `card.py` whenever a page is written.
- **When they're redrawn:** only when the excerpt, title or channel change. The page links the card with `?v=`, so sites that cache previews pick up a new one.
- **Fonts:** in `fonts/`, Source Serif Pro Italic (SIL Open Font License) and Roboto (Apache 2.0), with their licenses.
- **Which links get one:** only `yousnr.com/ID` links. `yousnr.com/watch?v=ID` links reach the page through a redirect that link previews don't follow.

**Pangram** asks [Pangram](https://www.pangram.com) whether the transcript reads as AI-written. Each video is checked once, on about 400 words (Pangram charges $0.05 per 100 words, so about $0.20 a video): the stretch of whole sentences that reads most like written prose, scored on few um/uh/you-knows, few stumbles, few questions and sensible sentence lengths, skipping the first 20 seconds and anything that sounds like a sponsor read. That's the text Pangram is built for and where a script written with AI would show; Pangram 4 reads text 512 tokens (about 380 words) at a time, and below about 250 words its verdicts get unreliable, so 400 is the sweet spot. Shorter transcripts are sent whole, and the result is saved in `data/pangram/ID.json` and published with the page, so after that everyone sees it for free: the verdict, the AI-generated / AI-assisted / human shares, the flagged stretches as times you can click, and a link to Pangram's own shareable report. The button only shows when the server has a Pangram key, or the video already has a result. Settings in `~/.config/yousnr.env` (or Windows user environment variables): `PANGRAM_API_KEY`, `YOUSNR_PANGRAM_BUDGET` (dollars a month, default 5, separate from the word-check budget; this month's spending is in `data/_pangram_usage.json`, not published), `YOUSNR_PANGRAM_WORDS` (default 400), `YOUSNR_PANGRAM_MODEL` (default `pangram-4`). One visitor can start 3 checks an hour. Failed checks aren't charged. When YouSNR can't run a check (the month's budget is used up, a visitor hit the hourly limit, Pangram is out of credits or the server is offline), the card offers **Check it yourself on Pangram**: one click copies the same words YouSNR would send and opens Pangram, where the visitor pastes them and uses their own free daily checks (browsers don't let one site fill in another's page, and Pangram has no pre-fill link). That result isn't saved on YouSNR. To check a video again, delete its `data/pangram/ID.json`.

The trick: swap `tube` for `snr` in any YouTube link:

```
youtube.com/watch?v=265-EZJ_aJE   →   yousnr.com/watch?v=265-EZJ_aJE   →   yousnr.com/265-EZJ_aJE/
```

These URL shapes all work: `/ID`, `/watch?v=ID`, `/shorts/ID`, `/embed/ID`, `/live/ID`, `/youtu.be/ID`, and a pasted full URL. A `&t=90s` jumps to that line.

## Start here (Windows)

1. **Install** (once): double-click `install.bat`.
2. **Connect to GitHub** (once). Click this folder's address bar in File Explorer, type `cmd`, press Enter, then run:
   ```
   git init -b main
   git remote add origin https://github.com/UmarPatel77/yousnr.git
   git add -A
   git commit -m "fresh start"
   git push -u origin main --force
   ```
   `--force` replaces what's on GitHub with this folder. GitHub Pages settings stay as they are.
3. **Run the server**: double-click `start-yousnr.bat`, then open http://localhost:8787/watch?v=cPmVLrTA8AU
4. **Go public**: set up the Cloudflare Tunnel (below), then anyone can use `yousnr.com/watch?v=ANY_ID`.
5. **Always on** (optional): `python yousnr.py autostart on` (or double-click `yousnr-on.bat`). No window to keep open; see *Always on* below.

Commands:

| Command | What it does |
|---|---|
| `python yousnr.py add <video>` | add a video, exactly as YouTube's transcript panel shows it (`--show` to watch, `--captions` for the faster caption-file version) |
| `python yousnr.py correct <video> [--full]` | fix likely mistakes with speech recognition (runs automatically for new videos) |
| `python yousnr.py upgrade [--dry-run]` | bring older videos up to the current checking rules (the server also does this in the background; layout-only updates are free) |
| `python yousnr.py speakers <video>` | work out who says what, for the Speakers tab (`--show`, `--name "2=Alex Spiro"`, `--hide`, `--force`, `--fresh`) |
| `python yousnr.py usage` / `bakeoff <video>` | spending this month / compare the engines on your videos |
| `python yousnr.py remove <video>` | delete a video from the site |
| `python yousnr.py forget <video>` | clear a remembered "no captions" result so the next visit tries again (works while the server runs) |
| `python yousnr.py live` | Catch me up: sales, hours owed, and who pressed the button (see "Livestreams") |
| `python yousnr.py catch-up VIDEO` | try Catch me up on a stream that's live now |
| `python yousnr.py serve` | on-demand server + tunnel in this window (what `start-yousnr.bat` runs); close to turn off |
| `python yousnr.py autostart on` / `off` | always on: runs with no window and turns on by itself when you sign in to Windows |
| `python yousnr.py start` / `stop` / `status` | turn the background server on / off now, or see if it's on (`yousnr-on.bat`, `yousnr-off.bat`, `yousnr-status.bat`) |
| `python yousnr.py build` | rebuild all pages after editing `templates/` |
| `python yousnr.py paste <video> [file]` | build from a transcript copied off YouTube |
| `python yousnr.py raw <video>` | save raw caption files to `debug/raw/` for troubleshooting |

## How it works

GitHub Pages only serves static files and can't fetch from YouTube. So transcripts are fetched on **your computer**, saved to `data/<ID>.json`, and turned into plain HTML pages in `docs/`. You then push.

- `docs/<ID>/index.html` is one real page per video (fast, and Google can index it).
- `docs/404.html` doubles as the router. GitHub Pages serves it for any path that doesn't exist, and it reads the URL and redirects to `/<ID>/`. If that ID hasn't been added, it shows a waiting screen and gets the transcript from the server (see *Any video, on demand*).
- `deploy/worker.js` does the same for everything that can't run that page's script, like AI tools and link previews (see *At Cloudflare's edge*).

**Recent** (yousnr.com/recent, linked as "Recent" next to the logo on every page) lists every video on the site, newest first.
- **Each row:** its thumbnail and length, title, channel, how long ago it was added, and its "In their words" line.
- **Search** looks through titles, channels and the "In their words" lines.
- **Built by** `write_indexes()` from `data/_index.json` and the excerpts, so it updates with each new video and each new excerpt. The error screens' "Browse transcripts" link goes here too.

## Adding videos

```bash
pip install youtube-transcript-api yt-dlp playwright

python yousnr.py add https://www.youtube.com/watch?v=265-EZJ_aJE   # one or many; links or IDs (or let `serve` do it)
git add -A && git commit -m "add transcript" && git push
```

`add` gets the transcript exactly as YouTube's *Show transcript* panel shows it: same lines, timestamps and chapter headings, from the same track YouTube picks by default. YouTube only gives that out to a real browser, so `add` opens the video in a hidden Chrome or Edge window (needs `python -m pip install --user playwright`), presses *Show transcript*, and reads the result. If that fails, it falls back to the raw caption file regrouped to roughly match the panel, and says so. Flags: `--show` shows the browser window, `--debug` saves YouTube's replies and a screenshot to `debug/`, `--lang es` picks another language.

**Run `add` from home internet, not a server.** YouTube blocks most cloud and datacenter IPs, and that includes GitHub Actions runners, so automating it in CI won't work without residential proxies. If you get `RequestBlocked`/`IpBlocked` even at home, you've made too many requests: wait, or use the paste fallback.

**Copy-paste (always exact).** On YouTube, open the transcript (*...more → Show transcript*), select everything in the panel, copy it, then run:

```bash
python yousnr.py paste 265-EZJ_aJE
```

It reads your clipboard. Chapter headings come through, and panel labels like "In this video" are skipped. You can also save the text to a file and add the file name at the end.

`python yousnr.py build` regenerates every page. Use it after editing a template in `templates/`.

## Any video, on demand (`serve`)

Run this on a computer at home that stays on:

```bash
python yousnr.py serve
```

or double-click `start-yousnr.bat`, which restarts the server if it ever stops. To run it without a window, see *Always on* below.

Someone opens `yousnr.com/watch?v=ANY_ID`. If that video isn't on the site yet, the page asks your computer, at `api.yousnr.com` through a Cloudflare Tunnel. Your computer fetches the captions from YouTube, groups them the way YouTube's transcript panel does, and sends the page back. That takes a few seconds. Every few minutes it also pushes new pages to GitHub, so after that they're static and instant for everyone, even with your computer off.

Safety limits (top of the server section in `yousnr.py`):
- one YouTube fetch at a time, at least 3 s apart
- 20 new videos per visitor per hour
- if YouTube says "too many requests", new fetches pause for 15 minutes
- at most 8 new videos waiting their turn; slow fetches keep going in the background: the page hears "still working" every 45 s and asks again, because Cloudflare cuts any request after 100 s (the page used to show that as "server is offline")
- videos with no captions are re-checked after 3 hours (30 minutes for uploads from the last two days, since new videos get captions within hours); `forget <video>` clears it at once
- a video that doesn't exist, is private or has no captions is answered in seconds, from what YouTube's own page says, and only that video waits for a re-check (6 hours, or as above). Until Dec 24, 2026 the cloud server took a made-up video ID for "too many requests" and paused every new video for 15 minutes; until Jan 1, 2027, so did a video YouTube was still "processing", like some streams that ended long ago

**Livestreams:** YouTube's own page says whether a video is live, scheduled or only just over, and the server believes it before looking at captions. A stream can have live captions, and a transcript made from those would stop in the middle for good, so nothing is saved until the recording is ready.
- **Still live:** the page says how long it's been going and to come back when it's over (checked again every 10 minutes at most). Past 12 hours it says instead that YouTube may not keep a recording.
- **Scheduled, or ended in the last two days without captions:** says so, checked again after 30 minutes.
- **Over, with no recording:** says so, checked again after 6 hours.
- **The last 5 minutes are free**, for everyone, on the still-live page, 24/7 streams too. Opening the page makes them (about 2 cents, half a minute); everyone on that stream shares them, and they're made again at most every 5 minutes, when someone asks. `YOUSNR_FREE_BUDGET` caps it (dollars a month, default 5), one visitor can start 20 an hour, and it never touches the AssemblyAI money that hours people bought will need.
- **One transcript per stream.** Whoever asks for a part that's there gets it at once, a part that's being made isn't started again, and asking for more only adds what's missing, newest first. So if one person wants the last 30 minutes and another everything, it's one job: the first is done when their part is, and the rest carries on.
- **"Catch me up"** reads what's been said so far in a stream that's still live, for people who paid ($5 for 10 hours of stream; `PRICE_CENTS` and `HOURS` in `catchup.py`, which also set the button and [/pricing](https://yousnr.com/pricing/)). `STRIPE_SECRET_KEY` in `~/.config/yousnr.env` decides:
  - **No key:** not for sale. The button asks who'd want it and charges nothing.
  - **`sk_test_…` (Stripe's test mode):** visitors still see that question. At `yousnr.com/VIDEO/?paytest=1` (with that `/` before the `?`) you can buy with Stripe's test card `4242 4242 4242 4242`. Test purchases can use 4 hours in all, because AssemblyAI charges for them.
  - **`sk_live_…`:** for sale.

  A payment makes a code that holds the hours: the browser keeps it, and it's on the Stripe receipt (turn on *Successful payments* under Stripe's customer emails). YouTube keeps a live stream as pieces of 1 to 5 seconds: the newest 15 minutes to an hour are in the stream's own playlist, and older ones are asked for by number, half an hour at a time, newest first (1 to 4 minutes for every hour, depending on how long the stream's pieces are; asked faster, YouTube cut most streams off with HTTP 401 after about a thousand pieces), and AssemblyAI writes it out ($0.21 an hour). Hours are only taken once the words are there, and never twice for the same part. It goes back up to 12 hours, 24/7 streams too. It doesn't work for music. It stops selling by itself when AssemblyAI runs out or has under $3 left. Refunds are made in Stripe, and end the code within the hour. Who bought what, and what they caught up on (kept 30 days), is in `~/.local/share/yousnr`, outside this public project: back up `credits.json`.
  - **Songs:** speech-to-text writes out the lyrics of whatever a streamer plays. `songs.py` listens to the sound while the words are written, and the page says "♪ Song playing, 2 min" there instead. It uses Google's YAMNet (`models/`), runs on the server for free (an hour of sound in about 10 seconds), and leaves talking over music alone.
  - `yousnr live` shows sales, the hours still owed and what to keep in AssemblyAI for them, and how many people saw the still-live page and pressed the button. The button's totals are public in `/api/health` (`live`). Each visitor counts once per stream, and no addresses are kept (`data/_live_wanted.json`, on the server only).
  - `https://api.yousnr.com/api/live-check/VIDEO` checks that the server can still get a live stream's sound (it has to have been opened on YouSNR first; one at a time, 8 an hour, free). Ask again until it says `done`. It tries the newest minutes, half an hour from the middle, and whether both are on the same clock (`apart`, in seconds). `trouble` is the last thing that went wrong in a real one.
  - `yousnr catch-up VIDEO` tries it on a live stream's last 10 minutes, without Stripe, for about 4 cents.

**How long a new video takes:** https://api.yousnr.com/api/health shows it for the last one (`last_new`), step by step, also if it was turned away. On the cloud server that's about 9 seconds (Dec 2026).

Test locally first: run `serve`, then open http://localhost:8787/watch?v=265-EZJ_aJE.

### Cloudflare Tunnel (free), switched on and off with the server
1. Cloudflare dashboard → **Zero Trust** → **Networks → Tunnels** → **Create a tunnel** → Cloudflared → name it `yousnr`.
2. Install cloudflared: `winget install --id Cloudflare.cloudflared`
3. The dashboard shows an install command like `cloudflared.exe service install eyJhIjoi…`. **Don't run it.** Copy the long token (the part starting `eyJ`) into a new file called `tunnel-token.txt` in this folder. Pasting the whole command also works. Keep this file private: it's in `.gitignore`, so it never gets pushed.
4. **Public hostname** (newer dashboards call it *Published application routes*): subdomain `api`, domain `yousnr.com`, type `HTTP`, URL `localhost:8787` → Save.
5. Double-click `start-yousnr.bat`. The window shows `tunnel: connected, api.yousnr.com is live`. Check https://api.yousnr.com/api/health.

**On/off:** double-click `start-yousnr.bat` to turn it on, and close its window to turn it off (server and tunnel together). Or run it with no window at all (*Always on*, next). While it's off, everything already on yousnr.com still works; new videos show "the transcript server is offline". `python yousnr.py serve --no-tunnel` runs the server for this computer only.

### At Cloudflare's edge: links that work without a browser

GitHub Pages can only answer a new video's link with "404" and a waiting screen, whose script then gets the transcript. A browser runs that script. AI tools (ChatGPT, Claude, Perplexity, anything built on `curl` or `requests`), link previews (Discord, iMessage, Slack) and old browsers don't, so to them every new video was "page not found", even after someone had opened it, until it was published a few minutes later.

`deploy/worker.js` fixes that. It's a Cloudflare Worker that sits in front of yousnr.com. Published pages go straight through it. When GitHub Pages says 404 for a video's address, it asks the server instead:

| Who opens a new video's link | What they get |
|---|---|
| a browser | the waiting screen, as before, but not as a "404"; if the transcript was made in the last few minutes, the page itself |
| an AI tool or script | the page itself. The server holds the line until it's ready (up to 55 s), sending a blank line every 2 s so the other end knows it's still coming (`no-transform` keeps Cloudflare from collecting those) |
| ChatGPT and Perplexity, which give up after a few seconds (`HASTY`), or anyone when there's a long queue | after 3 s: "Open this same address again in about 10 seconds" (status 202, `Retry-After`) |
| a link preview | within 3 s: the video's title, channel and picture |
| a search engine or AI crawler | 404, until someone has read the video. A crawler alone never makes the server fetch anything |

When there's no transcript to give (no captions, music, private, YouTube busy, server off), they get the same words people see, with the right status code (or 200, if the server only found out while holding the line; 404 from then on). Swapped links of every shape (`/shorts/ID`, `/embed/ID`, `/youtu.be/ID`, …) go to `/ID/`. The limits above apply to everyone, per address.

The Worker only passes the question on. Who gets what is decided in `yousnr.py` (*opened without a script*, `/api/open/ID`), so that part updates like everything else. The log names who asked, and who hung up before it was ready.

**Setting it up** (once, free):
1. Cloudflare dashboard → **Workers & Pages** → **Create application** → start from *Hello World* → name it `yousnr` → **Deploy**.
2. **Edit code**, replace everything with `deploy/worker.js`, **Deploy**.
3. On the Worker's **Domains** tab: **Add Route**, zone `yousnr.com`, route `yousnr.com/*` (on the free plan, also failure mode **Fail open**). Switch off its own `workers.dev` address there: nothing uses it.

Running since Dec 24, 2026, with its visitor logs off (`"observability": {"enabled": false}`).

- **What it costs:** every request to yousnr.com counts once. The account is on Cloudflare's paid Workers plan, which covers 10 million requests a month for all its Workers together, then $0.30 per million. (The free plan covers 100,000 a day; past that, *Fail open* means the site works as if the Worker weren't there.)
- **If it breaks,** the site works as if it weren't there. To turn it off, delete the route.
- **If `worker.js` changes,** step 2 has to be done again: merging doesn't update Cloudflare.
- **Try it:** `curl -i https://yousnr.com/NEW_ID/` should answer `200` with the transcript after a few seconds.

### Always on (no window)

```
python yousnr.py autostart on
```

This turns YouSNR on now, in the background, and puts a shortcut in Windows' Startup folder so it turns on by itself every time you sign in. There's no window to keep open. The server, the tunnel, the corrections and the GitHub pushes all keep running, and if the server ever crashes it's started again within seconds.

| | |
|---|---|
| `python yousnr.py status` | on or off, tunnel connected, reachable from the internet, spending this month, last lines of the log |
| `python yousnr.py balances` | what's left in each paid service's account (ElevenLabs reports its credits if its key has the User permission; for AssemblyAI, Claude and Pangram it checks the key and says where the balance is shown), what YouSNR spent on each this month, and whether a service is out of credits |
| `python yousnr.py stop` | turn it off now. It finishes a paid word check that's under way and publishes waiting pages first |
| `python yousnr.py start` | turn it back on now |
| `python yousnr.py autostart off` | stop turning on at sign-in (it's also listed in Task Manager → Startup apps) |

The `.bat` files do the same with a double-click: `yousnr-on.bat` (autostart on), `yousnr-off.bat`, `yousnr-status.bat`.

What it would have printed goes to `yousnr.log` in this folder, with the date and time on each line (renamed to `yousnr.log.old` past 5 MB). Only one YouSNR runs at a time: if the background one is on, `start-yousnr.bat` says so and stops. Process IDs live in `run/`.

**The computer has to stay on and awake.** Sleep or hibernate means it's off: no server, no tunnel, no word checks. Pages already on yousnr.com keep working; new videos show "server offline" until it wakes, and then YouSNR picks up where it left off by itself.

While plugged in, YouSNR stops Windows from sleeping on its own (the screen can still turn off). On battery it doesn't interfere, so a laptop never runs itself flat. To keep a laptop running with the lid closed while plugged in, and never sleep or hibernate on its own while plugged in:

```
powercfg /setacvalueindex SCHEME_CURRENT SUB_BUTTONS LIDACTION 0
powercfg /setactive SCHEME_CURRENT
powercfg /change standby-timeout-ac 0
powercfg /change hibernate-timeout-ac 0
```

Choosing Sleep or Hibernate yourself still works. If the laptop has a battery charge limit (often called Conservation mode, Battery Health Charging or similar, in the maker's app), turn it on so being plugged in all the time doesn't wear the battery.

After a restart (Windows updates), YouSNR comes back when you sign in. Settings → Accounts → Sign-in options → *Use my sign-in info to automatically finish setting up after an update* lets Windows sign back in by itself after update restarts. For a dedicated mini PC, also turn on the BIOS setting *Restore on AC power loss* (or *Power On after power failure*) so it starts again after a power cut.

Your API keys are read from your Windows user settings (what `setx` saved), so the background version finds them even if you set them after signing in.

### On a free cloud server instead (Oracle Cloud + Cloudflare WARP)

So your laptop can sleep (running since Oct 24, 2026: 2 cores / 12 GB, Ubuntu 24.04, `ssh yousnr`). Oracle's Always Free tier gives you a small ARM server for free (2 cores, 12 GB since June 2026). YouTube blocks data-centre addresses, so the server sends **only its YouTube traffic** through Cloudflare's free WARP (proxy mode). Everything else (SSH, GitHub, the speech APIs, the tunnel) goes direct. Whether YouTube lets WARP through can change at any time: `check-youtube` tells you.

What works through WARP (Oct 2026): the transcript panel in the browser, and yt-dlp audio for word checks over **IPv4** (`YOUSNR_PROXY_IPV4=1`). Plain requests to the watch page and the caption file are still blocked, so titles and lengths come from the browser instead. Now and then YouTube's bot check ("Sign in to confirm you're not a bot") refuses an audio download anyway. YouSNR then tries yt-dlp's other YouTube clients (`android_vr`, `web_safari`, `mweb`, `tv_simply`, `web_embedded`), then reconnects WARP for a new address (at most every 20 minutes, never during a fetch; proxy mode, so SSH isn't touched) and tries once more. If it's still refused, that video's word check is tried again in about an hour.

**Only one place runs YouSNR at a time.** Both would answer api.yousnr.com and push to GitHub. Turn the laptop's off before turning the server's on.

1. **Server.** Sign up at oracle.com/cloud/free (home region: Canada Southeast (Toronto); it can't be changed later). Then Compute → Instances → Create instance: image *Canonical Ubuntu 24.04*, shape *Ampere VM.Standard.A1.Flex* with 2 OCPUs and 12 GB, *Generate a key pair for me* → **Save private key**. Create, then copy the *Public IP address*. "Out of capacity" means try again later.
2. **Connect** from PowerShell: `ssh -i <the .key file> ubuntu@<public IP>`
3. **Set up** (about 10 minutes):
   ```
   git clone https://github.com/UmarPatel77/yousnr.git ~/yousnr
   bash ~/yousnr/deploy/oracle-setup.sh
   ```
   It installs everything, connects WARP in proxy mode, runs `check-youtube`, and prints a deploy key.
4. **GitHub deploy key:** repo → Settings → Deploy keys → Add deploy key, paste the key it printed, tick *Allow write access*. This key can push to this repo only.
5. **API keys:** `nano ~/.config/yousnr.env` and paste them after the `=` signs (private file, outside the project).
6. **Switch over.** On the laptop: `python yousnr.py stop` and `python yousnr.py autostart off`. Then copy the tunnel token and this month's spending to the server:
   ```
   scp -i <key> tunnel-token.txt ubuntu@<IP>:yousnr/
   scp -i <key> data/_usage.json data/_views.json ubuntu@<IP>:yousnr/data/
   ```
   On the server: `source ~/.bashrc`, `yousnr autostart on`, `yousnr status`.

On the server, `yousnr` is a shortcut for `python yousnr.py` (with the right Python). `yousnr status | stop | start | check-youtube` work as on Windows; the log is `~/yousnr/yousnr.log`.

**Updates deploy themselves.** Merge a change into `main` on GitHub, from a pull request or a push, and about 2 minutes later the server updates itself.
- **How:** a timer (`yousnr-autodeploy.timer`) runs `deploy/autodeploy.sh` every 2 minutes. When `main` has new code, not just the transcripts and pages the server pushes itself, it runs `deploy/update.sh`.
- **What `update.sh` does:** turns YouSNR off (it finishes what it's doing), pulls, updates Playwright and its Chromium, yt-dlp and the other packages, rebuilds and publishes the pages, and turns YouSNR back on, even if a step fails.
- **If an update fails,** that version isn't retried; the next one is.
- **Pause:** `touch ~/yousnr/.hold`. Resume: `rm ~/yousnr/.hold`.
- **See what it did:** `journalctl -u yousnr-autodeploy -n 50`. `yousnr status` shows whether it's on.
- **By hand:** `ssh yousnr "bash ~/yousnr/deploy/update.sh"` does the same thing, and only one update runs at a time. Running it now and then picks up new Playwright and yt-dlp versions even without a code change.
- **The timer** is set up by `deploy/autodeploy-install.sh`, which `update.sh` runs every time.
- **Anyone who can merge into `main` can change what the server runs,** so keep two-factor login on the GitHub account.

**Browser sandbox.** Chromium's sandbox keeps a web page that exploits a browser bug shut away from the server's files and keys (API keys, deploy key, tunnel token). Playwright turns it off unless asked; YouSNR asks. On Ubuntu 23.10+ Playwright's own Chromium also needs an AppArmor rule before it can sandbox itself: `bash ~/yousnr/deploy/browser-sandbox.sh` adds it and tests it (setup and updates run it for you). `yousnr status` shows `browser sandbox: on` or `OFF` and why; the log shows `opened chromium, sandboxed`. `YOUSNR_BROWSER_SANDBOX` in `~/.config/yousnr.env`: `on` (default: if the sandbox can't start, run without it and warn), `required` (never run without it), `off`. Playwright's Chromium is a pre-release build that can be weeks behind Chrome's security fixes, which is one more reason to keep the sandbox on. The browser only ever opens youtube.com watch pages for 11-character video IDs.

**If YouTube blocks WARP** (`check-youtube` fails steps 1–4): get a new WARP address with `warp-cli disconnect; warp-cli registration delete; bash ~/yousnr/deploy/oracle-setup.sh` (the setup puts WARP back in proxy mode before connecting, so SSH keeps working). If that keeps failing, a paid residential proxy works the same way: put its address in `YOUSNR_PROXY` in `~/.config/yousnr.env` (e.g. `http://user:pass@host:port`), or go back to the laptop (`python yousnr.py autostart on`).

**Oracle may reclaim idle free servers** (very low CPU, network and memory over 7 days). If you get that email, upgrade the account to Pay As You Go: Always Free resources stay free.

### When YouTube rate-limits you
YouTube sometimes refuses plain caption downloads from a home connection ("429 Too Many Requests"), sometimes for hours. When that happens, the script opens the video in a hidden Chrome or Edge, turns CC on, and keeps the caption file the player loads. Real browsers keep getting captions during these blocks. Needs `python -m pip install --user playwright`. After one refusal it uses the player for the next hour without retrying the direct download.

`python yousnr.py remove <id>` deletes a video from the site, for example one saved from a bad paste.

### Corrections (speech recognition on top of YouTube's text)
YouTube's transcript is the starting point; YouSNR then fixes words it most likely got wrong, keeping YouTube's lines, timestamps and chapters. Corrected words have a faint highlight (hover to see YouTube's word), and the **YouTube's original** switch shows YouTube's exact text.

- **Every new video (selective, a few cents):** lines where YouTube's two recognizers disagree (transcript panel vs. caption file), plus risky words (unusual acronyms, rare words, names not in the title/description), are cut from the audio and sent to **ElevenLabs Scribe v3** (Scribe v2 if ElevenLabs refuses v3) and **AssemblyAI Universal-3.5 Pro**, with key terms taken from the title, description and chapters. A word changes only when at least two sources agree on the change and they outweigh the sources that back YouTube. One engine's slip is never enough.
- **Bleeps:** YouTube's auto-transcripts replace swear words with `[ __ ]`. Those lines are always checked first, and the word the engines hear is put back. YouTube gets no vote there, since it never knew the word, so one engine is enough, and the more accurate one wins if they disagree.
- **Popular videos (full):** after `YOUSNR_FULL_AT_VIEWS` views (default 20), the whole audio goes to both engines and the same vote runs over every word.
- **"In their words" follows:** when a check changes a word the excerpt quotes (a full re-transcription, a re-check with newer rules, or a check that ends while Claude is still picking), the excerpt takes the new word too, and so do its share card and its line on /recent. It's free, as no new AI call is made. Hand-picked excerpts keep their fragments and take the new words.
- **An account that runs out of credits:** when a service refuses a check for lack of credits, word checks carry on with the other one and try the empty one again every 3 hours, so a top-up or a new billing month brings it back by itself (`correct` run by hand tries it straight away). Until then, one service alone can only fill in bleeped words, as every other change needs two sources. The page header shows it as a red "out of credits" tile, its "What these mean" panel says since when, and `status` and `balances` print it (the state is in `data/_engines.json`, not published).
- **ElevenLabs' account:** through the API, Scribe costs $0.20 an hour, billed to the second. The free plan covers about 5 hours a month, which YouSNR uses up in about 10 days; after that ElevenLabs draws on a prepaid Pay As You Go balance if there is one (Subscription > ElevenAPI > Add credits, $5 minimum, lasts 12 months), or a paid plan (Starter, $6 a month, covers 30 hours). Give the key **Speech to Text** and **User** access and nothing else: User lets YouSNR read the credits left and the renewal date. ElevenLabs turns credits into dollars at a rate that depends on the plan and on how they were bought ($5 of Pay As You Go on Free gave 13,736), so YouSNR measures what each check really costs (the account's credit count before and after, or ElevenLabs' own figure when it sends one) and the header shows the account as hours of speech to text left, from the median of the last 30 checks (`data/_stt_rates.json`, not published). Until a check has been measured it shows credits.
- **Budget:** `YOUSNR_MONTHLY_BUDGET` (USD, default 5). Work that would go over it is skipped. `python yousnr.py usage` shows spending. With both services running, YouSNR checks about 15 hours of audio a month at $0.51 an hour by its own count, so 10 covers a month.

Setup (once): put the keys in your Windows account, never in this folder, then open a new window:
```
setx ELEVENLABS_API_KEY "..."
setx ASSEMBLYAI_API_KEY "..."
winget install DenoLand.Deno            # helps yt-dlp download YouTube audio
python -m pip install --user -U -r requirements.txt
```
Commands: `python yousnr.py correct <video> [--full]`, `python yousnr.py bakeoff <video> [--minutes 5]` (compares the engines with YouTube on a stretch of a video), `python yousnr.py usage`. `add --no-correct` skips corrections. Optional settings: `setx YOUSNR_MONTHLY_BUDGET 10`, `setx YOUSNR_FULL_AT_VIEWS 50`, `setx YOUSNR_PRIMARY assemblyai`.

### Upgrades for older videos
Each improvement to the checking rules gets a version (v1 first check, v2 restore bleeped words, v3 keep tags like `[music]` in place and split a fix that spans two lines; v3 is free because it only lays out the saved fixes again). Every video remembers which version it was checked with. When the rules improve, the server upgrades older videos in the background:
- **Only what changed is paid for.** A rule says which videos it affects; v2 only touches videos with `[ __ ]`, and only those lines. Earlier fixes are kept. Videos a rule doesn't affect get their version updated for free.
- **Videos being read go first.** When someone opens an outdated page, it jumps the queue.
- **The rest go slowly:** `YOUSNR_UPGRADES_PER_HOUR` (default 6), most-viewed first.
- **The budget is respected.** When the monthly budget runs out, upgrades pause until the 1st of next month.

`python yousnr.py upgrade --dry-run` shows how many videos need what, and the estimated cost. `python yousnr.py upgrade [--limit N]` runs them now.

### No music videos
YouSNR is for talking, so songs are skipped. Visitors see "Music videos aren't on YouSNR", the server remembers it for 30 days, and `add --allow-music` overrides it for one video.
- **Skipped straight away:** official music videos, songs ("Art Tracks") and auto-generated "- Topic" artist channels. YouTube's flag is certain for these.
- **Decided by the transcript:** videos in the "Music" category, other videos YouTube Music knows, and videos that credit a song. These are also where session breakdowns, interviews, lessons and reactions on music channels live, so their transcript is fetched and read (`song_like`). It counts as a song when it has:
  - hardly any words (an instrumental);
  - mostly sung lines (♪);
  - a chorus: runs of five words that come back 40+ words later make up 15% of it, or 6% for a video under 8 minutes whose title doesn't say it's talk (talk on the site stays under 4%; captions that write each line twice don't count);
  - a song's title ("Official Audio", "Lyrics", "ft.", "Remix" …) on a video under 12 minutes, unless the title says it's talk ("Breakdown", "Session", "Interview", "Tutorial" …).
- **Podcasts YouTube Music flags** are talk, and kept.

Videos skipped under older music rules (`MUSIC_RULES`) get looked at again the next time someone asks for them.

### Where the text comes from

**Dubbed videos.** Many videos now have extra audio tracks (YouTube's auto-dubs or the creator's own), and YouTube picks which one to play, and which transcript to show, partly from where it thinks the viewer is. Through a VPN that guess can be wrong (an English video once came back with its Arabic dub's transcript). So YouSNR pins the region (`YOUSNR_YT_REGION`, default `US`) and English interface, switches the player to the **original** audio track, and checks the transcript's language against it. If YouTube still hands over a dubbed-language transcript, it uses the original-language captions instead, and if those can't be fetched it fails rather than publish the wrong language.
By default YouSNR reads **YouTube's own transcript panel** ("Show transcript" → *In this video* → Transcript). It opens the video in a hidden Chrome window (YouSNR's own profile, see `signin`), clicks *Show transcript*, and keeps YouTube's reply (`youtubei/v1/get_panel`): the same lines, timestamps and chapter headings you see on YouTube. If one of YouTube's buttons can't be clicked, it goes on to the next way of opening the transcript, and `last_new` in `/api/health` says why. YouTube numbers the lines of a transcript: if some are missing from its reply (or a line lasts far too long for its words), it's asked again on the spot, and `last_new` says so. A video whose only "words" are the ones YouTube hears in background music ("Hey, hey. Heat.") is turned away like a song. It uses a normal window parked off-screen, tries again giving YouTube's page 15 seconds to settle if that fails, then a fully hidden one. (Until Dec 24, 2026 every video waited 20 seconds here for something on YouTube's page that never shows.)

One exception to "the same lines": styled captions (outlined, coloured or moving, like MrBeast's) hold every caption two or more times in a row, once for each of its shadows, and YouTube's panel shows all the copies. YouSNR keeps each caption once.

Since 2026 the panel often shows a newer transcription than the downloadable caption file (different words, different line breaks), so the panel is the only exact source.

If the panel can't be read, it falls back to the caption file, glued into ~100-character lines the way the old panel did (`PANEL_MIN_CHARS`). If YouTube rate-limits caption downloads, it gets them through the video player instead, and as a last resort through yt-dlp (which gets past the cloud-server block over WARP's IPv4). If YouTube shows the video but none of these give its transcript, only that video waits 30 minutes before the next try ("YouTube didn't give us this transcript"); new videos keep working. A real "slow down" from YouTube (the browser itself turned away, or 429 Too Many Requests) still pauses all new videos for 15 minutes. `--captions` skips the panel and uses the caption file only, which is faster.

## One-time setup

### 1. GitHub
1. Create a repo (e.g. `yousnr`) and push this folder to it.
2. Go to **Settings → Pages → Build and deployment**, choose *Deploy from a branch*, then `main` / `/docs`.
3. Under **Custom domain**, enter `yousnr.com`. The `docs/CNAME` file already says this.

### 2. Cloudflare DNS for yousnr.com
Add these records, and set the proxy to **DNS only (grey cloud)** for now so GitHub can issue the HTTPS certificate:

| Type  | Name  | Content |
|-------|-------|---------|
| A     | @     | 185.199.108.153 |
| A     | @     | 185.199.109.153 |
| A     | @     | 185.199.110.153 |
| A     | @     | 185.199.111.153 |
| CNAME | www   | `<your-github-username>.github.io` |

Wait until GitHub Pages shows the domain as verified, then tick **Enforce HTTPS**. After that you can switch the records to proxied (orange cloud) if you want. If you do, set Cloudflare **SSL/TLS → Full**, never Flexible, or you'll get a redirect loop.

### 3. Point yoursnr.com at yousnr.com (second domain)
In the **yoursnr.com** zone on Cloudflare:
1. Add DNS record `A @ 192.0.2.1` with **Proxied (orange cloud)**, plus the same for `www`. The address is a placeholder: Cloudflare answers the request itself, so it never goes there.
2. Go to **Rules → Redirect Rules → Create rule**, choose *All incoming requests*, then:
   - Type: *Dynamic*
   - Expression: `concat("https://yousnr.com", http.request.uri.path)`
   - Status code: 301
   - Preserve query string: on

Now `yoursnr.com/watch?v=ID` → `yousnr.com/watch?v=ID` → transcript.

### 4. m.yousnr.com (phone links: `m.youtube.com` → `m.yousnr.com`)
In the **yousnr.com** zone on Cloudflare:
1. DNS record `CNAME m yousnr.com`, **Proxied (orange cloud)**.
2. **Rules → Redirect Rules → Create rule**, *Wildcard pattern*: request URL `http*://m.yousnr.com/*`, target URL `https://yousnr.com/${2}`, status 301, preserve query string on.

`yousnr.be/ID` (for `youtu.be/ID`) has its own zone on Cloudflare, which sends it, `www.` and `m.` to `yousnr.com/watch?v=ID`.

## How YouTube's timestamps work (0:00, 0:06, 0:12…)

They are **not** fixed 6-second steps. Each line in YouTube's transcript panel is one caption cue from the video's caption track, and the timestamp is when that cue starts:

- **Auto-generated captions** are split by YouTube's speech recognizer into chunks of roughly one or two caption lines of text. At a steady talking pace that comes out to about 4–7 seconds each, which is why a fast, even talker shows near-regular 0:06, 0:12, 0:18. Pauses, music and slower speech make the gaps uneven.
- **Creator-uploaded captions** use whatever timing the creator set.
- The displayed time is **rounded down** to the whole second (a cue at 6.9 s shows `0:06`). It's `m:ss` below an hour and `h:mm:ss` after.
- **Chapter headings** are inserted before the first line that starts at or after each chapter's start time.

This site uses the same cue start times from the same caption track and formats them the same way, so the lines and stamps line up with YouTube's panel. The panel's own backend occasionally merges or splits a cue differently, so expect rare small differences.
