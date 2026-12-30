# Services
Beyond the dashboard, Gaming Status exposes six Home Assistant services (**Developer Tools → Actions**, or callable from automations/scripts). Five are for cleaning up a player's stored game history after the fact — useful when a data source ever misreports a game's name (e.g. `DOOM Eternal In the menu` instead of `DOOM Eternal`) or when you simply want to remove a game's history entirely, or to fix individual sessions. The sixth, [`add_screen_time`](#extra-screen-time), gives a player more screen time today.

The five history services also update the long-term [play history](play-history.md).

If a player, platform, game, or session isn't found, the action stops with an error that says which one, and nothing is changed. In an automation, an error stops the rest of the actions unless you turn on **Continue on error**.

**`gaming_status.rename_game`**
Renames a game across a player's stored history (recent sessions, daily/weekly breakdowns, and archived per-day totals), merging its playtime into an existing name if one already matches. Does **not** rename a currently in-progress session — the fix applies once that session ends naturally.

| Field | Required | Description |
| --- | --- | --- |
| `player` | Yes | The player's configured name, e.g. `Player1` |
| `platform` | No | Limit the rename to one platform (`steam`, `xbox`, `playstation`, `playnite`, `gsa`, `discord`). Omit to apply across all of the player's platforms |
| `old_name` | Yes | The exact game name currently stored, e.g. `DOOM Eternal In the menu` |
| `new_name` | Yes | The name to rename it to, e.g. `DOOM Eternal` |

**`gaming_status.delete_game`**
Permanently purges every trace of a named game from a player's stored history — every recorded session, today's live totals, every archived day's contribution to daily/weekly breakdowns, and any recorded achievement/trophy unlocks for that game. **This cannot be undone.**

| Field | Required | Description |
| --- | --- | --- |
| `player` | Yes | The player's configured name, e.g. `Player1` |
| `platform` | No | Limit the deletion to one platform. Omit to purge across all of the player's platforms |
| `game` | Yes | The exact game name to delete |

**`gaming_status.delete_session`**
Permanently removes one or more recorded sessions of a game, correcting only their contribution to daily/weekly/lifetime totals. It works for any session in the [play history](play-history.md), not just the 20 in that sensor's `recent_sessions` list.

If you delete the most recent session while nothing is playing, the sensor falls back to the session before it: the last played game, "Last seen" time, duration, and artwork all switch to that earlier session. Artwork that session didn't record is fetched again.

| Field | Required | Description |
| --- | --- | --- |
| `player` | Yes | The player's configured name |
| `platform` | No | Limit the search to one platform. Omit to search all of the player's platforms |
| `game` | Yes | The session's game name |
| `start_time` | Yes | The session's `start_time`, as shown in `recent_sessions`, or a list of them to delete several (needs Gaming Status 2026.12.17 or later). If some aren't found, the rest are still deleted, and the error says how many were missing. The date and time to the minute also work, such as `2026-11-03 19:42`, so you can use the start time the Year Calendar card shows for a day |

**`gaming_status.add_session`**
Manually inserts a completed session (e.g. to backfill play that was never tracked), updating totals the same way a tracked session would.

| Field | Required | Description |
| --- | --- | --- |
| `player` | Yes | The player's configured name |
| `platform` | Yes | Exactly one platform to add the session to, e.g. `steam` |
| `game` | Yes | The game name |
| `start_time` | Yes | When the session started, such as `2026-11-03 19:42`. It's in Home Assistant's time zone unless you add another |
| `end_time` | Yes | When the session ended, written the same way (must be after `start_time`) |

**`gaming_status.reassign_session`**
Moves one recorded session to another player (and/or platform), correcting totals on both ends — useful when the wrong account was signed in on a shared console or app.

| Field | Required | Description |
| --- | --- | --- |
| `from_player` | Yes | The player the session is currently attributed to |
| `from_platform` | No | Limit the search to one of `from_player`'s platforms |
| `game` | Yes | The session's game name |
| `start_time` | Yes | The session's `start_time`, written the same way as for `delete_session` |
| `to_player` | Yes | The player to move the session to |
| `to_platform` | Yes | Exactly one platform on `to_player` to move it onto |

The rename and delete services can also be triggered from a dashboard using the [Game Management card](https://adamjthompson.github.io/Gaming-Status-Cards/cards/game-management/), which provides player/platform/game dropdowns populated from real data instead of requiring you to type exact names.

## Extra Screen Time

**`gaming_status.add_screen_time`**
Adds minutes to a player's screen time limit for today only. See [Extra Screen Time](../configuration/parental-controls.md#extra-screen-time). The player's screen time limit has to be on.

| Field | Required | Description |
| --- | --- | --- |
| `player` | Yes | The player's configured name |
| `minutes` | Yes | How many minutes to add, on top of any already added today. A negative number takes time back |

For example, to give a player 30 more minutes:

```yaml
action: gaming_status.add_screen_time
data:
  player: Theo
  minutes: 30
```
