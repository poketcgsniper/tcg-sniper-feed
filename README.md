# TCG Sniper feed

The data feed behind the Pokémon TCG Sniper iPhone widget.

Every hour a GitHub Action (`.github/workflows/feed.yml`) runs `feed.py`, which uses the same code as the daily
newsletter (`newsletter.py`) to work out:

- **Market movers:** the biggest % and $ gains and drops over 3 days, the best 7-day and 30-day risers, and 20 more movers
  (worked out once per day, when tcgcsv.com publishes new TCGplayer prices)
- **Deal radar:** live TCGplayer listings (MP or better, sellers rated 98%+ with 500+ sales) at or under 33.3% of the
  Near Mint market price, checked every hour

The result is published to the `data` branch as `widget.json`, which the widget reads.
This repo holds no emails or passwords, and sends no email.

- Run it now: **Actions → Widget feed (hourly) → Run workflow**
