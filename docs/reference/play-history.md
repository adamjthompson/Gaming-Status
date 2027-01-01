# Play History
Gaming Status keeps a permanent record of every finished session and every achievement or trophy it sees, for long-term stats such as the [monthly and yearly recaps](../configuration/notifications-reporting.md#monthly-and-yearly-recaps) and the longer time windows on your dashboard cards.

The sensors themselves keep only the last 20 sessions and about 8 days of daily totals for each platform. The play history has no limit, and it doesn't make the sensors or Home Assistant's own database any bigger.

There's nothing to turn on. The first time Gaming Status starts with this feature, it adds the sessions your sensors still have. **Sessions from before that can't be recovered**, so playtime is only complete from that day on. Older achievements [fill in by themselves](#older-achievements).

## What's Saved

| | Saved for each one |
| --- | --- |
| **Sessions** | Player, platform, gamertag, game, start time, end time, and duration |
| **Achievements and trophies** | Player, platform, console, game, name, description, tier, icon link, and unlock time |

* A session is saved when it ends. Sessions shorter than your [minimum session duration](../configuration/global-settings.md) aren't saved.
* An unlock the platform gives no time for is saved, but charts and recaps can't count it.
* If a game has two achievements with the same name, they count as one.
* [Friends' players](../configuration/sharing-with-friends.md) aren't saved. Their history stays in their own Home Assistant.

### Older Achievements
Platforms remember when you unlocked each achievement, so Gaming Status 2026.12.14 or later also saves the ones from before you installed it. This happens in the background, and doesn't send notifications or fire events for old unlocks.

| Platform | How older achievements are added |
| --- | --- |
| **Steam** | Up to 40 games in each library scan, with recently played games first |
| **Xbox** | Up to 8 games every 15 minutes |
| **PlayStation** | Up to 5 games every 15 minutes |
| **Epic Games** | Up to 5 games in each library scan |
| **GOG** | Up to 10 games in each library scan |
| **Ubisoft** | Not available. Only a game's 10 most recent unlocks are reported |

* This needs [Enable Full Game Library Scan](../configuration/achievements-ratings.md) to be on. Without it, a game's older achievements are added the next time you play it.
* A large library can take several days.
* The platform has to let Gaming Status see your achievements. Some old Xbox 360 achievements have no unlock time.

## On Your Dashboard
The Weekly Activity, Platforms, and Leaderboard cards in [Gaming Status Cards](https://github.com/adamjthompson/Gaming-Status-Cards) can show a **Week**, **Month**, **Year**, or **All Time**. Everything past a week needs Gaming Status 2026.12.13 or later. Choose one under **Time Window** in the card's editor, or turn on **Range Picker** to let anyone viewing the dashboard switch between them. Turn on **Period Arrows** to go back to earlier weeks, months, and years.

The **Year Calendar** card shows a year of days, shaded by hours played. Select a day to list its sessions. It needs Gaming Status 2026.12.14 or later.

The Weekly Activity and Year Calendar cards can also show **achievements** instead of playtime. Choose **Achievements** under **Show** in the card's editor. On the calendar, select a day to list what was unlocked. This needs Gaming Status 2026.12.14 or later.

On the Leaderboard, Recent Activity, Completion Tracker, and Library cards, select a game to see everything saved about it for that player: total time, sessions, longest session, first and last session, playtime by month, and achievements. See [Game Details](https://adamjthompson.github.io/Gaming-Status-Cards/features/game-details/).

* With the card's **Rolling** setting on, **Month** is the past 4 weeks, and **Year** is the past 12 months, including this one. With it off, they start on the 1st of the month and on January 1.
* A session that crosses midnight counts toward both days.
* The session you're playing now is included in the hours. It counts toward the longest session once it ends.
* **All Time** uses your sensors' lifetime totals where it can, because they go back further than the play history. The Weekly Activity chart, and the Leaderboard's longest session and most different games, only have the play history.
* Play from before the play history started can be missing from the longer windows. Achievements can go back further.
* A dashboard user sees only the players whose sensors they have access to.

## Where It's Kept
Everything is in one file, `gaming_status_history.db`, in Home Assistant's config folder (next to `configuration.yaml`). It stays on your Home Assistant and is included in Home Assistant's backups. Expect less than 1 MB per player per year (1,500 sessions and 500 achievements take about 0.6 MB).

If the file can't be written, for example because the disk is full, tracking continues and the changes are saved with the next one that works.

If the file is damaged, for example after a power failure, Gaming Status starts a new one and copies over every session and achievement it can still read. An issue in **Settings → Repairs** says how many were kept and what the damaged file was renamed to. Keep that file if you want to try recovering the rest yourself, or restore `gaming_status_history.db` from a backup. Otherwise you can delete it.

## Editing and Deleting

| If you... | The play history... |
| --- | --- |
| [Rename or delete a game](services.md) | Changes too, for all years. A deleted game's old achievements don't come back. Only games with the same name are affected, ignoring capitalization and punctuation |
| [Add, delete, or reassign a session](services.md) | Changes too |
| Use **Reset History** | Deletes every player's sessions, but not achievements |
| Use a player's **Clear achievement/trophy history** | Deletes that player's achievements on every platform. Ones unlocked before then don't come back |
| Remove a player | Keeps that player's history. If you add a player with the same name, they get it back |
| Remove Gaming Status | Stays in the config folder. Delete the file yourself if you don't want it |
