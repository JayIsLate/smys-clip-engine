# SMYS Clip Engine

A social cut-down assistant for Show Me Your Stack, a multi-camera interview show. It takes an episode's raw footage and transcript, finds the moments worth posting, lets you pick the ones you want, and hands back clean clip excerpts and finished Instagram carousels.

Two models do the looking and one person does the choosing. Claude reads the transcript, Gemini watches the footage, and nothing is cut until you tick it.

## What it does

### 1. Takes in the episode

- **Syncs the cameras:** every camera and the lav audio are cross-correlated against the master camera, so the whole episode runs on one timeline
- **Builds a clean audio track:** a master-aligned mix, lav preferred
- **Transcribes with word timings:** faster-whisper, running locally
- **Makes proxies:** 720p copies of each camera in master time. The 50 GB camera originals never leave the drive

### 2. Finds the moments

Two editors work the same episode in different ways:

| Editor | What it gets | What it does |
|---|---|---|
| Claude (first editor) | The delivered transcript, the timed transcript and the show's house rules | Writes the cut sheet: which moments, where they start and end, and why |
| Gemini (second editor) | The proxy video, in short segments | Watches the footage and proposes moments from what it sees and hears |

The two lists are merged. A moment both editors picked is tagged as agreed, and Gemini's extras show up as unticked runner-ups.

### 3. You pick

A local web app shows every moment with its quote, timing and the reason it was picked. Tick the ones you want. Ticking writes straight to the cut sheet.

### 4. Clips

Each ticked moment is cut from the master camera as a clean excerpt: full resolution, synced audio, a half-second handle each side, no captions, no crops. It is the base footage, ready to finish in an editor.

A captioned 9:16 and 16:9 renderer is still in the code. I switched to clean excerpts because finishing by hand was faster than correcting automated framing.

### 5. Carousels

Builds 1080×1350 Instagram carousels from the video itself:

- **Conversation carousels:** Claude plans an exchange, and each line is paired with a frame of the person saying it
- **Quote carousels:** single lines over a frame or a behind-the-scenes photo
- **Frame picking:** Gemini chooses from candidate frames around each line, then takes a strict second look (eyes open, right person, sharp) and re-picks anything that fails
- **Framing:** local face detection sizes every head the same across cameras and keeps captions off faces
- **Two versions of every slide:** plain text and highlighted, with the highlight colour changeable before export
- **Colour:** slides carry the episode's grade, so they match the finished video

## How it's built

- **The drive is the database.** Every episode is a folder, and every decision is a JSON file in it (`episode.json`, `cut_sheet.json`, `quotes.json`). The app only reads and writes those files, so the command line and the app always agree.
- **Everything is resumable.** Each command works for a set number of seconds, saves its place and exits. Run it again and it carries on. Nothing is redone, which matters when one camera file is an hour of 4K.
- **One style file.** Fonts, colours, layouts, encode settings and model choices live in `_toolkit/styles/smys.json`. Change it once and every later episode picks it up.
- **Models are editors, not owners.** Their output is a proposal in a file you can read and change. The cutting itself is plain FFmpeg.

## Quick start (Mac)

```bash
# 1. Clone the repo
git clone https://github.com/JayIsLate/smys-clip-engine.git
cd smys-clip-engine

# 2. Install FFmpeg
brew install ffmpeg

# 3. Add your API keys
cp .env.example .env    # then fill in ANTHROPIC_API_KEY and GEMINI_API_KEY

# 4. Run the app
./SMYS.command
```

The first run sets up a private Python environment and downloads the speech model. The app then opens at **http://127.0.0.1:8765**.

## Usage

1. **New episode:** `python3 _toolkit/smys.py new 03 Guest "Guest Name"`, then drop camera files, lav audio and the transcript into `episodes/03_Guest/in/`
2. **Analyze** syncs, transcribes, builds proxies and runs both editors
3. **Moments:** tick the ones you want
4. **Clips:** render the excerpts
5. **Carousel:** plan, review and render the slides
6. **Deliver:** everything lands in the episode's `clips/` and `carousel/` folders

Every button runs a `smys.py` command, so the whole flow also works from the terminal.

## What's not in this repo

Footage, transcripts, the show's logo, colour LUTs and sound effects stay on the production drive. Add your own logo at `_toolkit/logo_white.png`; without it the carousels render with no wordmark.

## Requirements

- macOS (Apple silicon recommended)
- Python 3.10+
- FFmpeg
- An Anthropic API key and a Gemini API key

## Stack

Python · FastAPI · faster-whisper · FFmpeg · OpenCV (YuNet) · Pillow · NumPy · Claude API · Gemini API · plain HTML and JavaScript
