# Notifications & Reporting
Manage where your gaming alerts and weekly reports are sent.

The integration features a powerful, built-in notification engine. You can automatically broadcast when specific players start or finish gaming sessions directly to Discord, via SMS, or straight to your Home Assistant Companion App, without needing external tools like Node-RED or complex YAML automations.

The engine uses native Home Assistant memory to prevent duplicate alerts during rapid game-switching and gives the backend time to fetch high-resolution hero art before broadcasting.

**Example Discord Notifications**

![Three example Discord messages: a player starting a game, unlocking an achievement, and finishing a game](../images/discord.png){ width="480" }

*An illustration of the messages, with made-up players.*

## Options

![Notifications & Reporting, with its two checkboxes and the menu](../images/notifications.png){ width="480" }

* **Enable Notifications & Reporting:** Turns session alerts, weekly summaries, and recaps on or off. Your notification methods and settings are kept while it's off. To flip it without opening another screen, leave the menu dropdown on **Save and return to main menu** and submit.
* **Notification Artwork:** Choose which fetched artwork type (Cover, Hero, Logo, Icon, or No Artwork) attaches to your notifications. Default: Cover.
* **Add Notification:** Map a friendly name (e.g., "Dad's Phone") to an existing Home Assistant `notify.` service, or to a Discord webhook. It fully supports standard mobile app notifications, Discord (through a bot or a webhook), and SMS.
* **Discord Notification Colors:** Customize the embed colors for Discord Bot and Discord Webhook alerts (Default, Platform Colors, Game Color, or Custom Hex). Custom Hex has a separate color per event: started playing (default `#00FF00`), finished playing (`#FF0000`), parental alerts (`#0000FF`), the Rich weekly report and the recaps (`#F1C40F`), and achievement/trophy unlocks (`#9B59B6`). Achievement/trophy notifications use purple (`#9B59B6`) in Default mode, and follow the game or platform color in the Game Color and Platform Colors modes.
* **Weekly Report:** Send a summary of everyone's weekly playtime to your selected notification methods on a specific day and time (off by default; default time 09:00). Toggle **Enabled**, pick the **Day** and **Time**, and choose the destinations.
    * **Report Style:** **Simple** (a plain, unranked line per player — the original format, unchanged) or **Rich** (players ranked by hours with their top game(s) for the week, a real Discord embed with artwork for Discord Bot and Discord Webhook destinations, and a sorted plain-text version for Mobile App/SMS destinations).
    * **Players to Include:** *(Rich style only)* Leave blank to include every tracked player, or pick specific players to limit the report to just them.
    * **Include players with zero hours:** *(Rich style only)* Off by default, matching the original behavior — players with no logged hours last week are left off the report.
    * **Include artwork:** *(Rich style only)* On by default — attaches the top-ranked player's top game artwork to Discord embeds.
    * **Show each player's top game(s):** *(Rich style only)* On by default. Each player's line becomes a header (e.g. `1. Maya (45h 36m)`) followed by one indented line per game, e.g.:
        ```
        1. Maya (45h 36m)
           - Far Far West (22h 3m)
           - Genshin Impact (16h 18m)
           - ULTRAKILL (14h 24m)
        ```
    * **Number of Top Games to Show:** *(Rich style only, shown when the option above is on)* How many of each player's top games to list, 1-5 (default: 1).
    * **Show rank numbers / Show total summary line:** *(Rich style only)* Both on by default, matching the original Rich format — turn either off to trim the report down.
    ![Weekly Report settings, with the Rich style](../images/weekly-report.png){ width="480" }

* **Monthly & Yearly Recaps:** Send a summary of the month or year that just ended. See [Monthly and Yearly Recaps](#monthly-and-yearly-recaps).
* **Send Playing Together Notifications:** Send a notification when players are in the same game. See [Playing Together](#playing-together).

Session and achievement notifications can also open your [public page](public-page.md#notification-links) when selected, for players shown on it. Turn this on with **Link notifications to this page** in the Public Page settings.

## Monthly and Yearly Recaps

![Monthly & Yearly Recap Settings](../images/recaps.png){ width="480" }

A recap shows each player's total time, number of games, top games, longest session, busiest day, most-played platform, and number of achievements, with the most-played player first:

```
🎮 2026 Gaming Wrapped

Maya: 412h 5m in 38 games
   - Genshin Impact (120h 3m)
   - Hades (64h 40m)
   - ULTRAKILL (51h 12m)
Longest session: Hades, 6h 2m on March 3
Busiest day: July 4 (9h 10m)
Most played on: Steam (300h 15m)
Achievements and trophies: 214
```

Select **Monthly & Yearly Recap Settings** from the notification menu to set them up. Both are off by default.

* **Send a monthly recap:** Sent on the 1st of each month for the month before.
* **Send a yearly recap (Gaming Wrapped):** Sent on January 1 for the year before.
* **Send time:** Default 09:00. If Home Assistant is off at that time, the recap is sent at the same time on the next day it's running, up to the 7th.
* **Number of top games to show:** 1-5 for each player (default: 3).
* **Include artwork:** On by default. Attaches artwork of the top game of the player with the most hours.
* **Players to include:** Leave blank to include every tracked player.
* **Notification method:** Where the recaps are sent.

To see one before then, press **Send Monthly Recap Now** or **Send Yearly Recap Now** on the Gaming Status hub device. It sends the current month or year so far. Each button appears once that recap is turned on.

Recaps come from the [play history](../reference/play-history.md), which starts when you first install a version that has it. A recap for a month or year that began earlier says so, because some play may be missing.

## Playing Together

Get a notification when two or more players are in the same game, such as "Maya and Theo are both playing Hades". It's off by default. To set it up:

1. Turn on **Send Playing Together Notifications** under **Notifications & Reporting**.
2. Under **Manage Players**, open each player's **Player Details** and choose their **Playing Together Notification(s)**. The field appears once you've added a notification method.

Each notification goes to every method chosen for anyone in the group. A method chosen for several of them gets it once. For example, if Maya uses a phone and Theo uses a Discord channel, both get a notification when Maya and Theo play the same game, and only the phone gets one when Maya plays with Juno, who has none chosen.

* It's sent once the players have been in the same game for a minute, and again when someone else joins.
* At least one of them has to be your own player. [Friends' players](sharing-with-friends.md) count too, and can have [methods of their own](sharing-with-friends.md#notifications-for-friends-players).
* It means the same game, not the same match. No platform reports who's in a match together.
* If the group breaks up and gets back together within 10 minutes, it isn't sent again.

To do something else when it happens, use the **Playing together** [trigger](../reference/events.md#triggers) in an automation. It works without a notification method.

## Prerequisites
This feature leverages Home Assistant's native notification engine. **It does not create the connection to Discord or your SMS provider for you.** Before configuring this feature, you must already have your desired notification service set up and working in Home Assistant. The only exception is the **Discord Webhook** type, which posts to Discord directly.

* **For Discord Bot:** You must install and configure the official [Discord Integration](https://www.home-assistant.io/integrations/discord/).
* **For Discord Webhook:** Nothing to install. You only need permission to create a webhook in the Discord channel (see [Discord Webhook Settings](#discord-webhook-settings)).
* **For SMS:** You must install an SMS integration (such as [Twilio](https://www.home-assistant.io/integrations/twilio/) or [ClickSend](https://www.home-assistant.io/integrations/clicksend/)).
* **For Mobile:** You must have the Home Assistant Companion App installed on your iOS or Android device.

Once your service is working and you can successfully call it from the Home Assistant Developer Tools, you can plug that exact service name into the Gaming Status integration!

## How to Configure Notifications

With Gaming Status, you can set up global notification destinations (like a specific phone or Discord channel) and assign them to individual players. 

**Step 1: Create a Notification**

1. In Home Assistant, navigate to **Settings** > **Devices & Services**.
2. Select the **Configure** button on the Gaming Status card.
3. Select **Notifications** from the main menu and select **Submit**.
4. Select **➕ Add New Notification** and select **Submit**. 
5. Enter a name, choose the notification type, and select **Submit**.
6. Fill out that type's settings on the next screen (see [Destination Settings](#destination-settings)) and submit to save. You can add as many methods as you need.

**Step 2: Assign to a Player**

1. From the main Gaming Status configuration menu, select **Manage Players**.
2. Select the player you want to edit and proceed to their **Player Details** screen.
3. Under **Session Start Notifications** and **Session End Notifications**, simply select the endpoints you created from the dropdown lists.
   * **Achievement/Trophy Notification(s)** appears below those two once **Enable Achievement/Trophy Tracking** is on (under [Achievements & Ratings](achievements-ratings.md)). Each unlock sends its own notification with the achievement's icon (or the game's artwork if no icon is available), worded like *"Player1 unlocked an achievement in Grand Theft Auto V (Steam)"* (*"a trophy"* on PlayStation), followed by the achievement's name and description, e.g. *"Catch-A-Ride - Collect 10 personal vehicles."*
   * **Playing Together Notification(s)** appears once **Send Playing Together Notifications** is on. See [Playing Together](#playing-together).
   * Unlocks arrive when Gaming Status next checks for them (every **Achievement/Trophy Recheck Interval**, 15 minutes by default), not the instant they happen. Only unlocks from the last hour notify, so turning tracking on or a library scan filling in older history won't flood you.
4. Select **Submit**. *(Home Assistant will automatically reload the integration in the background to apply your new routes!)*

## Destination Settings

Adding or editing a notification takes two screens. The first has its name and type. The second has the settings for that type.

**First screen**

* **Name:** A friendly identifier for this notification method (e.g., "Player1's iPhone" or "Family Discord").
* **Notification Type:**
    * `Discord Bot`: Sends a rich embed message complete with the game's title, session duration, and the selected artwork, through the official Discord integration's bot. This is the bot set up in the Discord integration, not the bots under [Advanced Settings](advanced-settings.md), which are only used for game tracking.
    * `Discord Webhook`: Sends the same embed straight to one Discord channel through a webhook, with no bot or Discord integration needed. The second screen asks for the webhook's details. See [Discord Webhook Settings](#discord-webhook-settings).
    * `Mobile App`: Sends a Rich Notification directly to your iOS/Android Home Assistant app, featuring the game's art directly on your lock screen!
    * `SMS`: Sends a clean, text-only alert suitable for standard mobile text messages.
* **Delete this notification:** *(Editing only)* Select this, then select **Submit**, to delete the notification. Players stop sending to it.

When editing, you can change the type to any other type, including to or from Discord Webhook. The second screen then asks for the new type's settings, and the old type's settings are removed when you save.

**Second screen (Mobile App, Discord Bot, and SMS)**

* **Notifier:** A dynamic dropdown containing all available Home Assistant notify services (e.g., `notify.mobile_app_player1s_iphone`, `notify.discord_bot`, or `notify.twilio`). Required.
* **Target ID:** The routing ID for the message. Only shown for Discord Bot and SMS.
    * *For Discord Bot:* Paste a Server Channel ID to post publicly to a group, or a specific User ID to send a private Direct Message.
    * *For SMS:* Paste the target phone number.
    * *For Mobile App:* Mobile notifications are routed entirely by the Notifier service name, so the box is hidden. A Mobile App notification saved with a Target ID before this screen hid it still shows the box, so you can clear it.

**Second screen (Discord Webhook)**

The webhook's URL, sender name and avatar, and message editing settings. See [Discord Webhook Settings](#discord-webhook-settings).

## Discord Webhook Settings

A Discord webhook posts to one channel without a bot. It can't send Direct Messages; use **Discord Bot** for those. You need permission to manage webhooks in that channel.

**Create the webhook in Discord**

1. Open the channel's settings (the gear icon next to the channel name).
2. Select **Integrations** > **Webhooks**, then **New Webhook** (or **Create Webhook**).
3. Optionally give it a name and avatar, then select **Copy Webhook URL**.

Keep the URL private: anyone who has it can post to that channel. Gaming Status hides it in diagnostics downloads.

**Webhook settings**

* **Webhook URL:** The URL you copied. Gaming Status checks it with Discord when you submit.
* **Sender name:** *(Optional)* The name the messages appear under. Leave blank to use the name set on the webhook in Discord.
* **Sender avatar URL:** *(Optional)* An `https://` image URL for the messages' avatar. Leave blank to use the webhook's own avatar.
* **Edit messages instead of posting new ones:** *(Off by default)* Each session leaves one message instead of two. The **started playing** message is posted as usual, and when the session ends that same message is edited to show the finished session and how long it lasted.
    * This applies when the webhook is in the player's **Session Start Notifications** and **Session End Notifications** lists. Achievement, parental and weekly report notifications are always new messages.
    * When a player switches games, the previous game's message is edited to show how long it was played, and a new **started playing** message is posted for the new game.
    * A switch within 90 seconds of a session starting (for example, a launcher opening the game) doesn't send a notification, as with every notification type. The **started playing** message then belongs to the new game, and is edited when that game ends.
    * Discord doesn't send a notification for an edited message, so only session starts alert anyone.
    * Editing keeps working after Home Assistant restarts. If the message was deleted in Discord, a new **finished** message is posted instead.
* **Enable edit timestamp:** *(Off by default, only used when editing messages is on)* Adds a time at the bottom of each session message that updates when the message is edited, so a finished session shows what time it ended. Discord shows it in each reader's own time zone. The time next to the sender's name always stays the time the message was first posted, which is when the session started.

**Discord Bot or Discord Webhook?**

* Use **Discord Webhook** for the simplest setup, a custom sender name and avatar, or the option to edit messages.
* Use **Discord Bot** (the official Discord integration) to send private Direct Messages to a user, or to reach several channels from one notification service. A webhook only ever posts to the channel it was created in.
