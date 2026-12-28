# Nintendo Switch Tracking

Gaming Status can track what a player is playing on a Nintendo Switch or Nintendo Switch 2. Nintendo has no Home Assistant integration, so this uses a companion Home Assistant app, **[Gaming Status Nintendo](https://github.com/adamjthompson/Gaming-Status-Nintendo)**. The app reads Nintendo Switch Online friend presence and publishes it to Home Assistant over MQTT.

## How it works

Nintendo doesn't share your own online status with you, only with your friends. So the app signs in with a **second Nintendo Account** that is friends with every player you want to track. About once a minute it reads those friends' presence and publishes one sensor per friend, `sensor.nintendo_<nickname>`. Gaming Status reads that sensor like it reads the Xbox or PlayStation integration's.

| Nintendo shows the player as | The `sensor.nintendo_*` state | Gaming Status |
| --- | --- | --- |
| Playing a game (alone or online) | The game's title | Playing that game |
| Console on, no game open | `Online` | Offline (not in a game) |
| Offline | `Offline` | Offline |
| App stopped or signed out | `unavailable` | Offline after the grace period |

Updates arrive about a minute after a game starts or stops. Achievements, content ratings, and the library scan aren't available for Nintendo.

!!! warning "Unofficial, and uses a third-party service"
    The app uses Nintendo's Nintendo Switch Online app API, which isn't public and isn't meant for other apps. Signing in also needs a token from a third-party service ([nxapi-znca-api](https://github.com/samuelthomas2774/nxapi-znca-api)). The app sends that service the secondary account's Nintendo id_token, and the service can see the account's data. That's one reason to use a separate account rather than your own. Nintendo can change the API at any time, which stops tracking until the app is updated.

## What you need

* An MQTT broker (such as the Mosquitto broker app) and Home Assistant's MQTT integration.
* Home Assistant OS or Supervised, to install the app. With Home Assistant Container or Core, run the app's Docker image yourself (see the app's documentation).
* A second Nintendo Account for the app. It must be linked to a Nintendo Switch user at least once, so it has a Nintendo Switch Online profile and can have friends.

## Setup

1. **Create the secondary Nintendo Account** at [accounts.nintendo.com](https://accounts.nintendo.com). On any Switch, add a new user and link it to this account.
2. **Make it friends with each player.** Send a friend request from that new user (or from the Nintendo Switch app, signed in as the secondary account) to each player, and accept it on their side.
3. **Check who can see each player's status.** On each player's Switch, under **System Settings → Users → [player] → Display Online Status To**, choose **Friends**. If it's set to **Best Friends**, mark the secondary account as a best friend instead.
4. **Install Gaming Status Nintendo** from its repository, start it, and open its web UI. Read the notice about the third-party service and accept it. Then sign in with the **secondary** account, following the app's instructions.
5. **Choose who to track.** The app lists the secondary account's friends; select each player. A `sensor.nintendo_*` sensor appears for each within a minute.
6. In Gaming Status, open **Configure → Global Settings** and select **Nintendo** under **Platforms to Track**. (First-time setup selects it for you if the app's sensors already exist.)
7. Open **Manage Players**, edit each player and pick their sensor in the **Nintendo sensor** field.

Each player then gets a `sensor.gaming_status_<player>_nintendo` sensor, and Nintendo games show on their Master sensor.

## Notes

* **One secondary account covers the household.** It can be friends with every player you track.
* **If Nintendo signs the account out,** tracking stops until you sign in again. An issue in **Settings → Repairs** tells you when that happens, and clears by itself once you've signed in. This needs a Gaming Status Nintendo release newer than 0.1.8.
* **Switch or Switch 2:** the Nintendo sensor's `console` attribute is `Nintendo Switch` or `Nintendo Switch 2` when Nintendo reports which console it was.
* **Artwork:** Gaming Status uses SteamGridDB artwork when it has the game, and otherwise Nintendo's own game icon.
* **Your own template sensor works too.** The Nintendo slot accepts any sensor whose state is the game title, `Online`, or `Offline`. If it has a `presence_state` attribute, Gaming Status uses that instead of the state to decide whether the player is in a game.
