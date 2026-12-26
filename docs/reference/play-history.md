# Play History
Gaming Status keeps a permanent record of every finished session and every achievement or trophy it sees, for long-term stats such as the [monthly and yearly recaps](../configuration/notifications-reporting.md#monthly-and-yearly-recaps) and the longer time windows on your dashboard cards.

The sensors themselves keep only the last 20 sessions and about 8 days of daily totals for each platform. The play history has no limit, and it doesn't make the sensors or Home Assistant's own database any bigger.

There's nothing to turn on. The first time Gaming Status starts with this feature, it adds the sessions and achievements your sensors still have. **Play from before that can't be recovered**, so the record is only complete from that day on.

## What's Saved

| | Saved for each one |
| --- | --- |
| **Sessions** | Player, platform, gamertag, game, start time, end time, and duration |
| **Achievements and trophies** | Player, platform, console, game, name, description, tier, icon link, and unlock time |

* A session is saved when it ends. Sessions shorter than your [minimum session duration](../configuration/global-settings.md) aren't saved.
* Platforms report only a game's most recent unlocks, so if many achievements unlock within a few minutes, some can be missing. An unlock the platform gives no time for is saved, but recaps can't count it.
* [Friends' players](../configuration/sharing-with-friends.md) aren't saved. Their history stays in their own Home Assistant.

## On Your Dashboard
The Weekly Activity, Platforms, and Leaderboard cards in [Gaming Status Cards](https://github.com/adamjthompson/Gaming-Status-Cards) can show a **Week**, **Month**, **Year**, or **All Time**. Everything past a week needs Gaming Status 2026.12.13 or later. Choose one under **Time Window** in the card's editor, or turn on **Range Picker** to let anyone viewing the dashboard switch between them. Turn on **Period Arrows** to go back to earlier weeks, months, and years.

The **Year Calendar** card shows a year of days, shaded by hours played. Select a day to list its sessions. It needs Gaming Status 2026.12.14 or later.

* With the card's **Rolling** setting on, **Month** is the past 4 weeks, and **Year** is the past 12 months, including this one. With it off, they start on the 1st of the month and on January 1.
* A session that crosses midnight counts toward both days.
* The session you're playing now is included in the hours. It counts toward the longest session once it ends.
* **All Time** uses your sensors' lifetime totals where it can, because they go back further than the play history. The Weekly Activity chart, and the Leaderboard's longest session and most different games, only have the play history.
* Play from before the play history started can be missing from the longer windows.
* A dashboard user sees only the players whose sensors they have access to.

## Where It's Kept
Everything is in one file, `gaming_status_history.db`, in Home Assistant's config folder (next to `configuration.yaml`). It stays on your Home Assistant and is included in Home Assistant's backups. Expect less than 1 MB per player per year (1,500 sessions and 500 achievements take about 0.6 MB).

If the file can't be written, for example because the disk is full, tracking continues and the changes are saved with the next one that works. If the file is damaged, it's renamed and a new one is started, and the log says so.

## Editing and Deleting

| If you... | The play history... |
| --- | --- |
| [Rename or delete a game](services.md) | Changes too, for all years. Only games with the same name are affected, ignoring capitalization and punctuation |
| [Add, delete, or reassign a session](services.md) | Changes too |
| Use **Reset History** | Deletes every player's sessions, but not achievements |
| Use a player's **Clear achievement/trophy history** | Deletes that player's achievements on every platform |
| Remove a player | Keeps that player's history. If you add a player with the same name, they get it back |
| Remove Gaming Status | Stays in the config folder. Delete the file yourself if you don't want it |
