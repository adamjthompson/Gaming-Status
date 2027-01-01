# Parental Controls
Set automated rules based on accumulated playtime, time of day, or game content rating.

![Parental Controls, with a list for choosing a player](../images/parental.png){ width="480" }

![One player's screen time, curfew, and content rating rules](../images/parental-player.png){ width="480" }

* **Enable Parental Controls:** Turns screen time limits, curfews, and rating rules on or off for every player. Each player's rules are kept while it's off.
* **Player settings:** Choose **Edit: <name>** to configure a player's rules, or leave it on **Save and return to main menu** to just save the toggles.
* **Enable Native Content Ratings:** Shown on the main Parental Controls screen, below the player picker — see [Content Ratings](../getting-started/prerequisites.md#content-ratings). This is what actually turns the rating pipeline on; Content Rating Limit below only appears on a player's screen once this is selected and saved, since there'd be nothing for the rule to compare against otherwise.
* **Screen Time:** Set distinct weekday and weekend daily minute limits.
* **Add extra time buttons to the limit notification:** *(Screen Time only, shown once you have a notification method)* Adds **+15**, **+30**, and **+60** minute buttons to **Mobile App** notifications. Off by default. See [Extra Screen Time](#extra-screen-time).
* **Curfew:** Set distinct weekday and weekend cutoff times (e.g., 22:00). A curfew lasts until 6:00 the next morning, so playing after midnight still counts, and each night follows the rule for the evening it started (Friday night uses the weekday time, Sunday night the weekend time). A time before 6:00 (e.g., 00:30) is an after-midnight curfew for that night.
* **Content Rating Limit:** Set a maximum allowed age rating (e.g., "Ages 13+"). Ratings are looked up automatically from Steam/Xbox/PlayStation's own native rating data and cached indefinitely once found for a game. If a lookup fails, it's tried again after about 5 minutes while the game is running. If the player's active game rating exceeds the configured age, a notification is sent the moment that game starts — switching to a *different* over-the-limit game always sends a fresh notification, but the same game won't spam you again while it keeps running. The notification-method picker for this rule appears alongside **Enable content rating limit** as soon as **Enable Native Content Ratings** is enabled.
* **Reminder Frequency:** *(Screen Time and Curfew only)* Set how often to repeat the notification(s).
* **Notifications:** When a limit is reached, you can automatically send a notification using any of your configured methods.

## On a Dashboard

The [Parental Controls card](https://adamjthompson.github.io/Gaming-Status-Cards/cards/parental-controls/) shows each player's time left, curfew, and rating limit, with buttons for giving more time and a section for changing the rules. It's part of Gaming Status Cards 2026.12.11 and later.

![Parental Controls card with three players and buttons for adding time](../images/parental-card.png)

## Extra Screen Time

Give a player more time for today without changing their normal limit. The extra minutes are added to today's limit and end at midnight. Restarting Home Assistant doesn't lose them. Curfews and rating rules don't change.

There are four ways to do it, and all of them need the player's **Screen time limit** to be on:

* **On a dashboard:** select an amount on the [Parental Controls card](https://adamjthompson.github.io/Gaming-Status-Cards/cards/parental-controls/).
* **On the player's device page:** set **Screen time extra today** to the number of minutes, or to 0 to take them all back.
* **In an automation or script:** use the [`gaming_status.add_screen_time`](../reference/services.md) action. Each call adds to what's already there. For example, add 30 minutes when homework is checked off.
* **From the limit notification:** select **+15**, **+30**, or **+60** on a phone. Turn on **Add extra time buttons to the limit notification** for that player first. A button works only on the day it was sent, and only on a phone signed in to Home Assistant as an administrator, so a child can't use one on their own phone.

If the player was already over the limit, they aren't any more, and a new notification is sent when the new limit is reached. **Restrict history edits, parental settings, and the public page to admins** ([Advanced Settings](advanced-settings.md)) covers the first three ways as well.
