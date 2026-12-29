# Troubleshooting & FAQ
Below are some of the possible issues you may encounter and their fixes.

---

## Checking whether Gaming Status can reach its services
Go to **Settings → System → Repairs → ⋮ → System information** and scroll to **Gaming Status**. It shows whether Home Assistant can reach the Steam, PlayStation, Xbox, and SteamGridDB servers, whether your SteamGridDB API key is working, the result of the last library scans, whether any service has asked Gaming Status to slow down, the number of open repair issues, and (if you use Discord tracking) whether the Discord bot is connected, or how many are connected when there's more than one. These checks only run when you open that page.

## Reporting a problem
When opening a [GitHub issue](https://github.com/adamjthompson/Gaming-Status/issues), please attach the integration's diagnostics: **Settings → Devices & services → Gaming Status → ⋮ → Download diagnostics**. The file contains your settings, each Gaming Status sensor's current state, library scan results, and API rate-limit status. API keys, the NPSSO cookie, the Discord token, account IDs, and notification targets are replaced with `**REDACTED**`, but gamertags and game names are kept. Look it over before posting if you'd rather not share those.

## Settings → Repairs says my PlayStation NPSSO cookie expired
PlayStation Network NPSSO cookies expire after a while, and when that happens PlayStation trophies, ratings, and library scans stop updating. Sign in at [playstation.com](https://www.playstation.com), then open [this link](https://ca.account.sony.com/api/v1/ssocookie) in the same browser and copy the `npsso` value. Paste it into the official PlayStation Network integration (**⋮ → Reconfigure**), or into **PSN NPSSO Override** under Gaming Status → Configure → Advanced Settings if you use one. The repair clears itself as soon as you save the new cookie, and Gaming Status starts using it right away, with no reload or restart needed. If PlayStation rejects the new cookie too, the repair comes back.

## My game is being tracked by more than one platform at the same time
This generally happens if you're using Discord for tracking along with other services. Sometimes, game titles are reported differently, resulting in a game being tracked by more than one service simultaneously. For example, Xbox may track the title as "DOOM Eternal" while Discord tracks it as "DOOM Eternal (BATTLEMODE)". The solution is to add a game title override under [**Overrides & Exclusions**](../configuration/overrides-exclusions.md) to normalize the name. This would look like "DOOM Eternal (BATTLEMODE) = DOOM Eternal". Once the names match, the prioritization of trackers will take effect, with Xbox tracking the game and Discord stepping out of the way.

## My sensor always says "Offline" even when I'm playing!
One possibility is the privacy settings of your account. Your online status and game activity must be viewable by the public in order to be properly reported by the Gaming Status integration. Instructions for changing the necessary settings is included below:

### PlayStation Network (PSN)
*Please remember that only the <ins>official</ins> PlayStation Integration will work properly with Gaming Status; if you have the HACS version installed, uninstall or disable it and install the official integration.* If your PSN sensor reports as "Offline" while you are gaming, your PSN privacy settings are likely restricting API access.

**On your PS5 Console:**

- Go to Settings > Users and Accounts > Privacy.
- Select View and Customize Your Privacy Settings.
- Scroll down to your activity and locate the option for "Who can see your online status and what you're currently playing".
- Change this setting to Anyone.

*Note on Hidden Games: In the same Privacy menu, check the "Hide your games from other players" setting. Any game toggled to be hidden in this list will refuse to broadcast its title to Home Assistant.*

### Steam
Steam separates your overall profile visibility from your gaming activity. If "Game details" are restricted, Home Assistant will see you as online but will not know what game you are playing and report you as "Offline".

**Global Privacy Settings:**

- Go to your Steam Profile in the desktop client or web browser.
- Select Edit Profile, then navigate to the Privacy Settings tab.
- Ensure My profile is set to Public.
- Ensure Game details is set to Public. This specific setting controls whether you are seen as "in-game" and broadcasts the title of the software you are running.

**Per-Game Privacy:**
Steam allows you to mark individual games as private. If a specific game is not showing up, right-click the game in your Steam Library, select the gear icon on the game details page, and go to Privacy to ensure it is not marked as a private game.

**Keep the Now playing sensor enabled:**
Each Steam account in the official Steam integration has a **Now playing** sensor as well as the account sensor you pick for the player. Home Assistant is removing the game details from the account sensor, which it may do from 2027.2. Once they're gone, Gaming Status reads the game from the Now playing sensor instead. It's enabled by default. If you've disabled it, Steam games will show as "Offline" after that change. To turn it back on, go to **Settings → Devices & services → Steam**, open the player's device, and enable **Now playing**. You don't need to select it anywhere in Gaming Status, because it's found automatically on the same device.

### Xbox / Microsoft
Xbox possesses highly granular privacy controls that explicitly separate your online status from your game history. Both must be publicly visible for the integration to function properly.

**Via Web Browser (Recommended):**

- Sign in to Xbox.com and select your gamerpic in the top-right corner of the page.
- Select "..." (More options) > Xbox settings > Privacy & online safety > Privacy.
- Under the "Others can" section, find "Others can see if you're online" and set it to Everyone.
- Find "Others can see your game and app history" and set it to Everyone.
- Scroll to the bottom and select Submit to save your changes.

**Via Xbox Console:**

- Press the Xbox button to open the guide, then go to Profile & system > Settings.
- Navigate to Account > Privacy & online safety > Xbox privacy > View details & customize.
- Select Online status & history.
- Ensure both "Others can see if you're online" and "Others can see your game and app history" are set to allow visibility.

**For PC Gamers:**

- If you are playing non-Xbox games on a Windows PC, open the Game Bar by pressing the Windows key + G.
- Go to the Xbox Social widget, select Xbox Social Options in the title bar, then select Account.
- Under "Others can see your PC game activity", ensure this is set to Allow so that Microsoft can collect your PC game activity and determine what you are playing.

#### Xbox shows sessions that didn't happen, or loses ones that did
Every sensor in the Xbox integration comes from the same presence data, so when it's wrong, they're all wrong together. See **Xbox Session Start Confirmation** and **Xbox Ghost Session Check** in [Global Settings](../configuration/global-settings.md), and [Discord and the Agent before Xbox](pc-tracking.md#discord-and-the-agent-before-xbox) for PC games.

Gaming Status can also log what Xbox's own records say about each session: when the game was last played, and its total minutes played. It logs them when an Xbox session starts, when it ends, and 15 and 60 minutes later. This is only for finding out how reliable those records are. It doesn't change what's tracked. To turn it on until the next restart, run this action in **Developer Tools → Actions**:

```yaml
action: logger.set_level
data:
  custom_components.gaming_status.xbox_evidence: info
```

To keep it on, add this to `configuration.yaml` and restart Home Assistant:

```yaml
logger:
  logs:
    custom_components.gaming_status.xbox_evidence: info
```

Then search the full log for `Xbox evidence`.

### Discord
Discord requires specific settings to be enabled on both your local client and the specific server where your Home Assistant bot resides. If your status is not updating, Discord is likely refusing to broadcast your Rich Presence data.

**Bot Connection:**
If a tracking bot can't connect, for example because the internet was down when Home Assistant started, Gaming Status keeps trying, waiting up to 15 minutes between attempts. If Discord rejects the bot's token, or **Presence Intent** or **Server Members Intent** is turned off, an issue under **Settings → System → Repairs** says which bot it is and how to fix it. Gaming Status tries that bot again every hour, or right away when you reload it.

**Client Activity Privacy:**

- Open Discord and select the gear icon (User Settings) in the bottom left.
- Navigate to Activity Privacy under the Activity Settings section.
- Ensure Display current activity as a status message is toggled ON. This is the master switch that allows Discord to broadcast what game you are playing.

**Server-Specific Privacy:**
Even if your global activity is enabled, Discord allows you to hide your status from specific servers. If your bot is on a server where your activity is hidden, it will not be able to track your games.

- Open the Discord server where your Home Assistant bot is located.
- Select the Server Name at the top left of the screen to open the dropdown menu.
- Select Privacy Settings.
- Ensure Activity Status is toggled ON to allow your gaming activity to be visible within that specific server.

*Note on Custom Games: If you manually added a non-supported game to Discord via the "Registered Games" menu, ensure the eye icon next to the game is not crossed out. If it is crossed out, Discord will hide that specific game from your status.*

## The game cover art is missing or incorrect.
The integration searches SteamGridDB for high-quality cover art based on the name of the game. If a publisher names a game weirdly on Xbox (like *"Call of Duty®: HQ - Cross-Gen Bundle"*), the search will fail.

- **The Fix:** Use the **Game Title Overrides** in the Advanced Settings section to map that messy title to a clean one (e.g., `Call of Duty®: HQ - Cross-Gen Bundle = Call of Duty`). The integration will instantly find the right art!

## My gamerpic / avatar is blank or broken.
Sometimes, official APIs (especially PlayStation) fail to pass the avatar image URL to Home Assistant. 

- **The Fix (Local Override):** You can force your own profile picture! Create a folder inside your Home Assistant `www` directory called `gaming_status`. Drop a `.png` or `.jpg` image in there using the format: `[platform]_[profile_name]_avatar.jpg`. 
- *Example:* If your profile name is "Player One" and you want an Xbox avatar, name the file `xbox_player_one_avatar.jpg` and the integration will automatically use it!

## My Epic / GOG / other PC game isn't triggering.
PC games outside Steam and Xbox are tracked by [Gaming Status Agent](https://github.com/adamjthompson/Gaming-Status-Agent).

- **Check the Agent first:** Right-click its tray icon and choose **Run Diagnostics**. It shows what it currently detects and why, and which launchers are switched on under **Platforms**.
- **Check the sensor:** In Home Assistant, `sensor.gsa_<profile name>` should show the game title and a `Launcher` attribute. If it doesn't exist, check the Agent's MQTT settings and that the MQTT integration is set up.
- **Check the player:** Make sure **Gaming Status Agent** is an enabled platform and that the player's **Gaming Status Agent Sensors** field includes that `sensor.gsa_*` sensor. With several computers, check the player's `sensor.gaming_status_<player>_gsa` sensor's `active_machine` attribute: while another of their computers is still in a game, that one is followed until its game ends.

## My Epic achievements aren't showing.
Epic achievements come from the player's public Epic profile (see [Epic Games Achievements](../getting-started/prerequisites.md#epic-games-achievements)).

- **The game may not use Epic achievements:** Many Epic games have none at all (for example, Marvel's Guardians of the Galaxy). In the Epic Games launcher, a game with Epic achievements has an **Achievements** section on its page.
- **The profile or its achievements may be private:** Both must be public. Re-saving the player's Epic account under Manage Players reports a private profile.
- **No achievements unlocked yet:** A game only appears on a public profile after its first unlock, so the current-game counts start showing after that first achievement (within the recheck interval).
- **The game must come from Gaming Status Agent:** Epic online status and live Epic achievements only apply when the Agent reports the game with the `Epic` launcher. Epic games seen only through Discord aren't covered. The Epic library sensor works without the Agent, but its unlocks only reach the achievement history when the player has an Agent sensor.
- **Renamed titles:** Without the Agent's Epic game ID, the game is matched to the profile by its title. A Title Override changes only what's displayed, so it doesn't affect this.

## My GOG achievements aren't showing.
GOG achievements come from the player's public GOG profile (see [GOG Achievements](../getting-started/prerequisites.md#gog-achievements)).

- **The game must be played through GOG Galaxy:** GOG only records achievements and playtime for games run through Galaxy. A game started from its own shortcut without Galaxy has nothing to show.
- **The game may not have GOG achievements:** Many GOG games, especially older ones, have none.
- **The profile or its games may be private:** Both must be public. Re-saving the player's GOG profile under Manage Players reports a private profile.
- **The game must come from Gaming Status Agent:** Live GOG achievements only apply when the Agent reports the game with the `GOG` launcher. The GOG library sensor works without the Agent, but its unlocks only reach the achievement history when the player has an Agent sensor.
- **Renamed titles:** Without the Agent's GOG game ID (older Agents), the game is matched to the profile by its title. A Title Override changes only what's displayed, so it doesn't affect this.

## My Ubisoft achievements aren't showing.
Ubisoft achievements come from Gaming Status Agent (see [Ubisoft Achievements](../getting-started/prerequisites.md#ubisoft-achievements)).

- **Check the Agent:** Right-click its tray icon, choose **Run Diagnostics**, and look at the **UBISOFT ACHIEVEMENTS & LIBRARY** section. It lists the games with achievement data it found, when it last scanned and published, and any read errors. If it says *Off*, select Ubisoft and **Send Ubisoft achievements and library to Home Assistant** under the Agent's **Platforms**.
- **Check the sensor:** `sensor.gsa_<profile name>` should have a `Ubisoft Topic` attribute. If it's missing or `None`, the Agent is too old or the option is off.
- **Only games played on that PC** have Ubisoft achievement data, and only games launched from Ubisoft Connect get the live current-game counts.
- **Diagnostics:** Gaming Status's own diagnostics download has a `ubisoft_feeds` section showing whether it's receiving the Agent's data.

## My Game Library hasn't updated in days.
The Library sensors show achievement counts, so they only change on the device page when a player earns something new. A library with no new achievements looks unchanged even though it's being scanned on schedule.

- **Check Last Synced:** On the player's device page, open **Diagnostic** and look at **Game Library Last Synced**. If it's within your Library Scan Interval, scans are running normally.
- **Check for errors:** The same sensor's `platform_errors` attribute names any platform whose last scan failed, and why. A platform that failed keeps its last known games until a scan succeeds.
- **Scan now:** Select the player's **Game Library Refresh** button to run a scan straight away.
- **If Last Synced stops moving:** Download the diagnostics (see [Reporting a problem](#reporting-a-problem)) and look at `library_scans` for that player's `last_exception`, then open an issue with it attached.

## I changed a game's title, but the old name is still showing.
The Master Sensor caches history and states to prevent drop-outs. If things look stuck, simply restart Home Assistant to flush the cache and force it to rebuild from the current live data.
