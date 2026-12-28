# Voice Assistants (Assist)
Gaming Status adds four questions you can ask Home Assistant's Assist:

| Question | Example answer |
| --- | --- |
| Who's playing games? | "Maya is playing "ELDEN RING" on Steam, and Theo is playing "Halo" on Xbox." |
| What is *player* playing? | "Adam is playing "ELDEN RING" on Steam." or "Adam isn't playing anything right now. The last game was "Halo"." |
| How long has *player* played? | "Adam has played 2 hours and 15 minutes today and 9 hours this week." |
| How much did *player* play *period*? | "Maya played for 41 hours and 5 minutes last month, in 23 sessions. The top games were "Hades" (18 hours), "ELDEN RING" (12 hours and 30 minutes), and "Celeste" (6 hours)." |
| How long did *player* play *game* *period*? | "Maya played "Hades" for 18 hours last month." |

The last two are one question, with or without a game. The period can be today, yesterday, this or last week, this or last month, this or last year, or all time. Weeks start on Sunday. The answers come from the [play history](play-history.md), so they don't include friends' players, and they say when the history began if some play may be missing.

**AI-powered assistants** (OpenAI, Google Gemini, Anthropic Claude, Ollama, and others set to control Home Assistant): these work automatically, once at least one player's master sensor is exposed to the assistant (**Settings → Voice assistants → Expose**). Ask in your own words.

Every assistant, the built-in one included, only answers about players whose master sensor is exposed to it (**Settings → Voice assistants → Expose**). With none exposed, it says so instead of answering. Questions from a script or automation calling the intent directly, without an assistant, can ask about any player.

**Home Assistant's built-in assistant** only understands sentences it has been taught. Create `custom_sentences/en/gaming_status.yaml` in your Home Assistant config folder with the following, then restart:

```yaml
language: "en"
intents:
  GamingStatusWhoIsPlaying:
    data:
      - sentences:
          - "who is (playing [video] games|gaming)"
          - "who's (playing [video] games|gaming)"
          - "is anyone (playing [video] games|gaming)"
  GamingStatusWhatIsPlaying:
    data:
      - sentences:
          - "what is {player} playing"
          - "what's {player} playing"
          - "what game is {player} playing"
  GamingStatusPlayTime:
    data:
      - sentences:
          - "how long has {player} (played|been playing|been gaming) [today|this week]"
          - "how much has {player} played [today|this week]"
  GamingStatusPlaySummary:
    data:
      - sentences:
          - "(how much|how long) did {player} play {period}"
          - "what did {player} play {period}"
          - "(how much|how long) did {player} play {game} {period}"
lists:
  player:
    wildcard: true
  game:
    wildcard: true
  period:
    values:
      - today
      - yesterday
      - this week
      - last week
      - this month
      - last month
      - this year
      - last year
      - in: "(in total|of all time|all time)"
        out: "all time"
```

Player names are matched without regard to capitalization, so "what is adam playing" works for a player named Adam.
