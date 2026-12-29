# PC Tracking & Discord Setup
To provide the most accurate PC tracking possible, this integration can monitor Steam, Discord, Playnite, and Gaming Status Agent simultaneously and output the result as one "PC" sensor. 

**Setting up Discord Tracking:**
Because Home Assistant does not natively track Rich Presence, this integration features a built-in Discord tracker. To use it, you must create a bot in the Developer Portal to read your server's statuses.

1. Go to the [Discord Developer Portal](https://discord.com/developers/applications) and log in.
2. Select **New Application** in the top right corner and give your bot a name (e.g., "Home Assistant Tracker").
3. On the left menu, select **Bot**. Scroll down to the **Privileged Gateway Intents** section.
4. **CRITICAL:** You must turn on **Presence Intent** and **Server Members Intent**. Without these, the integration cannot see what games you are playing. Save your changes.
5. Scroll up and select **Reset Token**. Copy this newly generated Bot Token to a safe place. 
6. On the left menu, select **OAuth2**, then **URL Generator**. Under Scopes, select **bot**. 
7. Copy the generated URL at the bottom, paste it into your browser, and authorize the bot to join your personal Discord server. 
8. Open your Discord app, right-click your server icon, and select **Copy Server ID** *(Note: This requires Developer Mode to be enabled in Discord's advanced settings).*
9. Finally, in Home Assistant, add the **Gaming Status** integration and select **Discord** in the platforms list — first-time setup then shows a dedicated Discord step for your Bot Token and Server ID. (If already installed, enable Discord under Global Settings and enter them under Advanced.) The integration will automatically fetch a list of your server members so you can easily assign them to your players from a dropdown menu!
10. *Smart Application ID Filtering:* Once set up, the integration automatically ignores custom text statuses (like 'Eating dinner' or listening to Spotify). It strictly requires a verified Discord `application_id` to trigger, guaranteeing only legitimate gaming sessions are captured. Activities relayed by Discord's own Xbox account connection are treated as stale console relays and ignored when the player also has a native Xbox sensor (which is more timely); without one, the relay is still used.
11. *Automation event:* Every presence update for a tracked member fires a `gaming_status_discord_<member_id>` event with `{user_id, state, app_id, avatar_url, display_name}` (`state` is the game name, `Online`, or `Offline`; `display_name` is the permanent username).

**Tracking players in more than one server:**

A bot can only see players who share a server with it, but players don't need to join your server just to be tracked.

* **One bot, several servers:** Repeat step 7 for each server, using the same URL. Then add each server's ID under **Discord Server IDs** in [Advanced Settings](../configuration/advanced-settings.md) so its members appear in the player screen's dropdown.
* **Several bots:** If each server has its own bot, add every bot's token under **Discord Bot Tokens** in Advanced Settings, along with each server's ID. Each bot needs **Presence Intent** and **Server Members Intent** turned on (step 4).

A player who isn't in any listed server can still be added by entering their Discord user ID in the player's Discord field. To send notifications to each server without a bot, add a [Discord Webhook](../configuration/notifications-reporting.md#discord-webhook-settings) notification for a channel in each server, and choose the right one for each player.

**Setting up Playnite Tracking:**
Playnite is an incredible open-source library manager that can track games across almost any PC launcher or emulator. To link it to Gaming Status, it utilizes MQTT.

1. Ensure you have an MQTT Broker (like Mosquitto) installed and configured in Home Assistant.
2. Open Playnite on your PC, navigate to the Add-ons menu, and install an MQTT broadcasting add-on (e.g., *MQTT Client*).
3. Configure the add-on in Playnite with your Home Assistant MQTT broker IP address, username, and password.
4. In Home Assistant, ensure the MQTT integration detects and creates this binary sensor.
5. Go to the Gaming Status configuration, select Playnite as an Enabled Platform, and assign that new `binary_sensor` to your player! *By default, it may be named `binary_sensor.desktop_playnite_playnite_playing_game`.*

**Setting up Gaming Status Agent Tracking:**
[Gaming Status Agent](https://github.com/adamjthompson/Gaming-Status-Agent) is a companion Windows tray app that detects what you're playing and which launcher it came from, then publishes it to Home Assistant over MQTT. Home Assistant discovers the sensor automatically, so no YAML is needed. It is the way to track standalone PC games that have no native Home Assistant integration (Epic, GOG, Battle.net, Ubisoft, EA, Amazon Games, RetroArch, and so on). Games it can't detect on its own can be matched by executable or window title under its **Custom Games** menu; those report their launcher as `Custom`.

1. Ensure you have an MQTT Broker (like Mosquitto) installed and the MQTT integration configured in Home Assistant.
2. Download and run Gaming Status Agent on the PC. Right-click its tray icon, open **MQTT Settings**, and enter your broker's address and credentials.
3. Under **Platforms**, choose which launchers to track. Under **Gamertags**, optionally enter your account name for each launcher (otherwise your Windows account name is used).
4. In Home Assistant, confirm the MQTT integration has created `sensor.gsa_<profile name>` (e.g. `sensor.gsa_adam`).
5. Go to the Gaming Status configuration, select **Gaming Status Agent** as an Enabled Platform, and pick the `sensor.gsa_*` sensor for your player from the dropdown.

**More than one computer:** a player who games on several computers (for example a desktop and a Steam Deck running the Agent's Decky plugin, or a desktop and a laptop) can have all of their Agent sensors in the **Gaming Status Agent Sensors** field. Give each computer its own device name in the Agent, so each one has its own `sensor.gsa_*` sensor. The player still has one Gaming Status Agent sensor (`sensor.gaming_status_<player>_gsa`), fed by whichever computer is in a game, so playtime, history, and achievements all stay in one place. If two computers are in a game at the same time, the one that started first is followed until its game ends. The sensor's `active_machine` attribute shows which computer it's following. Ubisoft data comes from whichever of the computers sends it (only the Windows Agent does).

**Away from home:** with [Gaming Status Server](https://github.com/adamjthompson/Gaming-Status-Server), the Agent can report from anywhere, even if your internet provider uses CGNAT. It pairs with an invite instead of broker settings, and its sensor is the same `sensor.gsa_*` sensor described here. When Gaming Status 2026.12.11 or later and the Server share an MQTT broker, they also work together:

* **Players in invites:** the Server's invite form lists your Gaming Status players. When an invite names one, the device's sensor is added to that player's **Gaming Status Agent Sensors** once you've approved the device and its sensor appears. Choosing **New player…** in the invite creates the player. If the sensor already belongs to someone else, or the player was removed in the meantime, nothing changes and a Repairs issue explains why.
* **Approval alerts:** while devices are waiting for your approval in the Server, **Settings → Repairs** lists them, with a link that opens the Server's web UI. Select the issue, then **Submit**, to approve all of them at once. Devices that pair later aren't included. The issue clears once none are waiting. The Server also adds a **Devices waiting for approval** sensor you can use in your own automations.
* **Revoked devices:** if you revoke a device in the Server with **Also remove** selected, Gaming Status takes its sensor off the player that used it. That player's play history is kept.

The Agent's sensor reports the following, which Gaming Status reads directly:

| Attribute | Used for |
| --- | --- |
| `Game Title` | The current game, or `Offline` |
| `Launcher` | Launcher Name or None. Shown as the platform (`active_platform`) on the PC and Master sensors and recorded on each session, so a game played through Epic shows as "Epic" rather than a generic PC entry. Steam and Xbox games are attributed to Steam and Xbox (see below) |
| `Profile Name` | Shown as the player's `gamertag` for this sensor, and recorded on each session. While idle or offline the Agent sends its Device Name here instead, so the last game's gamertag is kept. For Epic, GOG, and Ubisoft games, the account name from that platform's [Full Game Library Scan](../configuration/achievements-ratings.md) is used instead when there is one |
| `Ubisoft Game ID` | *(Windows Agent)* The running Ubisoft game's ID, matched to its entry in the Ubisoft library (any store copy) for live achievement counts |
| `Ubisoft Topic` | *(Windows Agent)* Where the Agent publishes the [Ubisoft library and achievement icons](../getting-started/prerequisites.md#ubisoft-achievements) over MQTT; Gaming Status subscribes to it. `None` when the Agent's Ubisoft achievements option is off |
| `Epic Sandbox ID` | *(Windows Agent)* The running Epic game's catalog ID. Lets [Epic achievements](../getting-started/prerequisites.md#epic-games-achievements) find the game exactly, so a game shows its achievement total from the start rather than only after its first unlock. Without it (older or Linux Agents), the game is matched by title |
| `GOG Game ID` | The running GOG game's product ID. Lets [GOG achievements](../getting-started/prerequisites.md#gog-achievements) find the game exactly. Without it (older Agents), the game is matched by title |
| `Console` | The system an [emulator](https://adamjthompson.github.io/Gaming-Status-Agent/using/emulators/) is running the game for, e.g. `Super Nintendo`. Shown as the sensor's `console` attribute. `None` for games that aren't emulated |

**Steam and Xbox games from the Agent:** the Agent's Steam and Xbox detection is optional and off by default. It's meant for people who want to track those platforms without installing the Steam or Xbox integrations in Home Assistant. Games it reports on those launchers are treated as Steam or Xbox games, not GSA: they show as Steam or Xbox and are recorded on sessions with `platform_key` `steam` or `xbox`. If the native Steam or Xbox sensor is also set up and reports the same game, the Agent steps aside so that sensor's gamertag, achievements, and ratings are used.

The Agent can also report Playnite games, which the priority rules below keep from being counted twice.

**Custom sensors:** For PCs that can't run Gaming Status Agent (e.g. Linux), enable the **Custom** platform and select any sensor whose state is the game title, such as a HASS.Agent or template sensor. See [Tracking PC Games with a Custom Sensor](#tracking-pc-games-with-a-custom-sensor) below. Custom entries that an earlier update moved into the Gaming Status Agent slot are moved back automatically, along with their history.

**The PC Sub-Master Priority Logic:**
If a player launches a game, it is very common for multiple trackers (like Discord, Playnite, and Steam) to detect it simultaneously. To prevent double-counting your playtime hours and sending duplicate push notifications, the `sensor.gaming_status_XXXXX_pc` sensor uses strict **Smart Platform Yielding**. 

Within the PC sensor, platforms are prioritized in this order: **Playnite > Gaming Status Agent > Custom > Steam > Discord**. The one exception is a Steam or Xbox game reported by Gaming Status Agent, which yields to the native Steam or Xbox sensor (unless [the Agent comes before Xbox](#discord-and-the-agent-before-xbox) for that player).

* *Example:* If a player launches a Steam game, Discord will likely detect it first and claim the dashboard. Seconds later, when Steam wakes up and detects the same game, Discord will instantly pause its timer and yield control to Steam. 
* *Result:* You get the lightning-fast notifications of Discord, but the pristine, deduplicated analytics of Steam!

Separately, each platform sensor yields its playtime timer to any higher-priority platform tracking the same game, using the global order **Gaming Status Agent > Custom > Steam > Xbox > PlayStation > Playnite > Discord** (the same order the Master sensor checks platforms in). The same GSA Steam/Xbox exception applies.

### Discord and the Agent before Xbox
Xbox presence can be unreliable for some players on a PC: it can drop a game that's still running, or show one hours after the PC was shut down. Discord and Gaming Status Agent see the game running on the PC itself.

Turn on **Use Discord and Gaming Status Agent before Xbox for PC games** under a player's **Player Details** to put them ahead of Xbox. The order for that player's PC games is then **Gaming Status Agent > Discord > Xbox**:

* It applies while both report the same game. For Discord, Xbox also has to show that the game is on a Windows PC (the `platform` attribute of the Xbox integration's **Now playing** sensor, so keep that sensor enabled).
* Console games stay with Xbox. So do PC games that neither Discord nor the Agent reports, for example while Discord is closed.
* Sessions Discord tracks are recorded under Discord instead of Xbox. Games the Agent finds through the Xbox launcher are still recorded as Xbox. Neither one updates Xbox achievements while you play, but the Xbox library scan still finds them.
* If Discord is closed in the middle of a game, Xbox takes over once Discord's offline grace period has run out. The minutes in between aren't counted.
* Xbox can show a game for a few minutes after it has closed. Set **Post-Session Suppression** in [Global Settings](../configuration/global-settings.md) to 300 seconds to keep that from starting another session.

It doesn't stop Xbox from starting a session while the PC is off, because nothing else is reporting a game then. Use **Xbox Session Start Confirmation** and **Xbox Ghost Session Check** in [Global Settings](../configuration/global-settings.md) for that.

### Platform hops
A "finished playing" notification is held for about 45 seconds before sending; if the same game starts on another platform in that window (e.g. one platform's integration briefly drops while another keeps tracking), the end/start notification pair is skipped.

## Tracking PC Games with a Custom Sensor
If Gaming Status Agent isn't an option (for example on a Linux PC), enable the **Custom** platform and point the player's Custom slot at any sensor whose state is the game title. A state of `on`/`1`/`true`/`playing` reports "Unknown Custom Game"; `off`/`0`/`false`/`offline`/`unavailable` reports offline. Custom and Gaming Status Agent can be used together; when both report the same game, Gaming Status Agent wins.

A common setup is a **HASS.Agent** (Windows) or other companion-app "process active" sensor per game, combined into one "PC Funnel" template sensor:

```yaml
- sensor:
    - name: "Username Active PC Game"
      unique_id: username_active_pc_game
      icon: mdi:desktop-tower
      state: >
        {# Format -> "your_pc_sensor_entity_id": "Clean Dashboard Name" #}
        {% set pc_games = {
          "sensor.pc_name_genshin_impact_status": "Genshin Impact",
          "sensor.pc_name_wonderlands_status": "Tiny Tina's Wonderlands"
        } %}
        {% set active = namespace(game='Offline') %}
        {% for entity_id, game_name in pc_games.items() %}
          {% set state_val = states(entity_id) %}
          {% if state_val in ['on', 'true'] or (state_val | int(default=-1)) > 0 %}
            {% set active.game = game_name %}
          {% endif %}
        {% endfor %}
        {{ active.game }}
```

Then select `sensor.username_active_pc_game` as that player's Custom sensor. Custom sensors have no avatar of their own; add `custom_username_avatar.png` as described in [Custom User Avatars](../configuration/manage-players.md#custom-user-avatars).
