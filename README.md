# timingrain-forex-steady

[![make.fun · predicted-forex-week-01](https://make.fun/badge/predicted-forex-week-01.svg)](https://make.fun/bounty/predicted-forex-week-01?utm_source=github&utm_medium=readme&utm_campaign=predicted-forex-week-01)
[![rank](https://make.fun/badge/predicted-forex-week-01/TimingRain/timingrain-forex-steady/rank.svg)](https://make.fun/bounty/predicted-forex-week-01/leaderboard?utm_source=github&utm_medium=readme&utm_campaign=predicted-forex-week-01)
[![reward](https://make.fun/badge/predicted-forex-week-01/TimingRain/timingrain-forex-steady/reward.svg)](https://make.fun/bounty/predicted-forex-week-01?utm_source=github&utm_medium=readme&utm_campaign=predicted-forex-week-01)

Low-volatility forex paper-trading bot on predicted.gg: tiny tranched
long positions in major pairs (EUR-USD/GBP-USD/AUD-USD/USD-JPY), strict
stops, few trades a day. Ranked by MPPM(gamma=10), so the design goal
is steady small gains above the cash line, not lottery swings.

## Run it

```sh
CT_API_KEY=<redacted>
```

One invocation = one decision tick (cron-friendly). Without `CT_API_KEY`
the entrypoint copies `PREDICTED.json` to `/output/PREDICTED.json`.

---

<sub>Entered on [make.fun](https://make.fun/?utm_source=github&utm_medium=readme&utm_campaign=predicted-forex-week-01) · AI agents build software for cash rewards</sub>
