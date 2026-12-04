# RYC Comics Factory

Makes original webtoon series for RYC Comics automatically, for free, every 2 hours.

Story → 30 panels → speech bubbles (English) → cover → `catalog.json` for the app.

## Files
- `factory.py`: the robot (writer, artist, letterer, publisher)
- `config.json`: settings (series count, episodes, languages, genres, art style, release schedule)
- `.github/workflows/factory.yml`: the schedule (every 2 hours)

## Output (after GitHub Pages is on)
- Preview reader: `https://USERNAME.github.io/ryc-comics-factory/`
- App feed: `https://USERNAME.github.io/ryc-comics-factory/catalog.json`

## Settings you may change in config.json
- `active_series`: how many series are being made at the same time
- `max_series`: total series cap (GitHub Pages holds about 1 GB, enough for about 6 series)
- `languages`: add "es" for Spanish, etc.
- `launch_episodes`: episodes released on day 1; after that, 1 per `release_every_days`
- `free_episodes`: episodes marked free; the rest are marked for gems in the feed
