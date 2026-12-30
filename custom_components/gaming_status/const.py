"""Constants for Gaming Status."""

DOMAIN = "gaming_status"
CONF_STEAMGRIDDB_API_KEY = "steamgriddb_api_key"
# The single-value keys from before more than one bot was supported. Still
# read when the list keys below are missing, and still written (first item
# only) so rolling back to an older version keeps tracking with one bot.
CONF_DISCORD_TOKEN = "discord_bot_token"
CONF_DISCORD_SERVER = "discord_server_id"
CONF_DISCORD_TOKENS = "discord_bot_tokens"
CONF_DISCORD_SERVERS = "discord_server_ids"

# Bus events fired by notifier.py when a session starts/ends (see
# device_trigger.py for the matching automation-UI triggers).
EVENT_SESSION_STARTED = f"{DOMAIN}_session_started"
EVENT_SESSION_ENDED = f"{DOMAIN}_session_ended"
EVENT_SESSION_SWITCHED = f"{DOMAIN}_session_switched"
# Parental-control and achievement events (notifier.py / sensor.py).
EVENT_SCREEN_TIME_EXCEEDED = f"{DOMAIN}_screen_time_exceeded"
EVENT_SCREEN_TIME_WARNING = f"{DOMAIN}_screen_time_warning"
EVENT_CURFEW_EXCEEDED = f"{DOMAIN}_curfew_exceeded"
EVENT_RATING_EXCEEDED = f"{DOMAIN}_rating_exceeded"
EVENT_ACHIEVEMENT_UNLOCKED = f"{DOMAIN}_achievement_unlocked"
# Two or more players in the same game (play_together.py). About a group, so
# it belongs to the hub device rather than one player's.
EVENT_PLAYING_TOGETHER = f"{DOMAIN}_playing_together"
# An unlock older than this when first seen is history being filled in
# (tracking just enabled, library backfill), not a fresh unlock -- no event.
ACHIEVEMENT_EVENT_MAX_AGE_MINUTES = 60

# --- Default values ---
DEFAULT_RESET_HISTORY = False
DEFAULT_GRACE_PERIOD_SECONDS = 300
DEFAULT_AWAY_GRACE_PERIOD_SECONDS = 600
DEFAULT_GAME_TRANSITION_GRACE_SECONDS = 120
DEFAULT_MIN_SESSION_DURATION = 300
DEFAULT_MASTER_HANDOFF_GRACE_SECONDS = 300
# 0 = disabled, matching how MASTER_HANDOFF_GRACE/SAME_GAME_PREFIX_WORDS
# already use 0 as their off switch. Off by default so an existing install
# sees no change: this delays every genuine session start by the configured
# number of seconds, which is only worth paying if a source actually
# flickers (see PersistentStatusSensor's pending-confirmation logic).
DEFAULT_SESSION_START_CONFIRM_SECONDS = 0
# Xbox's own confirmation window, used in place of the global one above for
# Xbox sensors only. 0 = off (Xbox then follows the global setting). Off by
# default so no install's Xbox sessions are delayed unless it opts in.
DEFAULT_XBOX_SESSION_START_CONFIRM_SECONDS = 0
# Opt-in. Discards an Xbox session that ends with Xbox's own "Last online"
# time still older than the session's start, when nothing during it showed
# that it was real: the game reports were bad presence data (see
# PersistentStatusSensor._is_xbox_ghost_session).
DEFAULT_XBOX_GHOST_SESSION_CHECK = False
# 0 = disabled, same convention as above. Off by default so an existing
# install sees no change: while on, a genuine same-game session started on a
# lower-priority platform right after a higher-priority one went offline is
# held back until this window passes (see _recently_ended_elsewhere).
DEFAULT_POST_SESSION_SUPPRESSION_SECONDS = 0
# Per player, off unless set: Discord and Gaming Status Agent come before
# Xbox for a game played on a PC (see PersistentStatusSensor._yields_to).
PLAYER_PC_OVER_XBOX = "pc_over_xbox"

# How long the notifier holds a "finished playing" notification before
# actually sending it, in case the same game restarts on a different
# platform in the meantime (e.g. a brief outage on one platform's own HA
# integration handing off to another that's tracking the same game) --
# comfortably covers PersistentStatusSensor's own ~30s recheck cycle with a
# safety margin. Not user-configurable (fixed, unlike the *_GRACE_SECONDS
# settings above) -- same_game_prefix_words already provides a way to widen
# or disable the same-game matching this suppression relies on.
SAME_GAME_HANDOFF_WINDOW_SECONDS = 45

# A parental curfew lasts from its set time until this hour the next morning
# (local time), so playing after midnight still counts as past curfew.
CURFEW_END_HOUR = 6

# Max number of completed sessions retained per sensor for the "recent_sessions" history log
MAX_RECENT_SESSIONS = 20

# How many games "all_time_top_games" lists. More than the Leaderboard card
# shows (20), so a game that several players each play a little still counts.
MAX_ALL_TIME_TOP_GAMES = 50

# Max number of achievement/trophy unlocks retained per sensor for the
# "recent_achievements" history log -- higher than MAX_RECENT_SESSIONS since
# a single game completion can unlock a dozen+ achievements at once, and
# that burst shouldn't evict another platform's/game's older history.
MAX_RECENT_ACHIEVEMENT_UNLOCKS = 30
# When a sub/master sensor merges recent_achievements across multiple
# platform sensors for one player, each platform present is guaranteed at
# least this many of its own most-recent entries in the final capped list,
# so a much-more-active platform (e.g. Xbox) can't fully starve a quieter
# one (e.g. PlayStation, untouched for months) out of every slot. The
# remaining budget up to MAX_RECENT_ACHIEVEMENT_UNLOCKS is still filled by
# pure global recency.
MASTER_RECENT_ACHIEVEMENTS_RESERVED_PER_PLATFORM = 5

# Discord's own documented, fixed application_id for its Xbox account-
# connection integration (https://docs.discord.food/resources/presence,
# mirroring Discord's official API docs) -- every game relayed through
# Discord's Xbox Connection reports this exact ID, never the game's own
# individual Discord Rich Presence application_id. A reliable, timing-
# independent signal that a reported activity is a stale console relay,
# not a native PC report.
DISCORD_XBOX_CONNECTION_APP_ID = "622174530214821906"

# --- Library-wide achievement discovery (delta detection + paced backfill) ---
# Per-cycle cap on NEW per-title achievement/trophy detail lookups a single
# backfill tick may issue for one player, per platform. Xbox's client-side
# limiter (pythonxbox's AchievementsProvider: ~100/15s burst, 300/300s
# sustained) fails OPEN immediately on overrun (raises, caller just retries
# next tick) and is only lightly shared with the real-time path (Xbox has no
# recurring mid-session recheck today), so a slightly higher budget is safe.
XBOX_LIBRARY_BACKFILL_BUDGET_PER_CYCLE = 8
# Xbox titles per backfill tick whose displayImage stand-in gets swapped for
# SteamGridDB art. Up to 5 SGDB calls each on the shared 2/sec limiter, so
# 30 is ~75s of pacing per tick -- a ~4000-title library converges in about
# a day and a half without the burst that got it 429'd inside one scan.
XBOX_LIBRARY_ART_BACKFILL_BUDGET_PER_CYCLE = 30
# PSN's per-title detail call costs 2 requests each (5 titles = 10 requests/
# tick/player), kept lower than Xbox's because PSN's shared RateLimiter
# BLOCKS/WAITS under contention rather than failing open -- an oversized
# budget here doesn't just risk a 429, it adds real latency to every other
# PSN caller sharing the bucket, including a different player's real-time
# recheck while they're actively playing something right now.
PSN_LIBRARY_BACKFILL_BUDGET_PER_CYCLE = 5

# Steam has no free delta signal (no last-played cursor like Xbox/PSN) --
# its achievement endpoint has to be called for a game to know whether
# anything changed, so a full scan previously hit EVERY owned game back to
# back, once per scan interval. For a large library that's a burst of
# hundreds of authenticated Steam Web API calls in under a minute -- a
# traffic pattern that can trigger Valve-side anti-abuse throttling on the
# key independent of total daily volume, and since this integration reuses
# the SAME key as Home Assistant's own steam_online integration by default
# (see resolve_steam_credentials), that throttling can knock steam_online
# itself offline too. _scan_steam instead refreshes a rotating, capped
# slice of the owned-games list each cycle (round-robin via a persisted
# offset) -- every game still gets refreshed eventually, just spread across
# multiple scan cycles instead of one burst.
#
# The Steam rate limiter bucket is shared across every tracked player on
# the install (see utils._get_rate_limiter), so a fixed per-player budget
# would make the AGGREGATE burst grow with player count. Scaling the
# per-player budget down as more Steam-tracked players are configured
# keeps the total burst across the whole install roughly constant instead.
TARGET_AGGREGATE_STEAM_SCAN_BUDGET = 40
MIN_STEAM_SCAN_BUDGET_PER_PLAYER = 10

# Independent of the user-configurable OPT_LIBRARY_SCAN_INTERVAL_HOURS
# (1-24h) -- backfill progress must not be held hostage to a user
# deliberately setting a long interval to minimize steady-state API volume.
LIBRARY_BACKFILL_TICK_INTERVAL_SECONDS = 900
LIBRARY_BACKFILL_INITIAL_DELAY_SECONDS = 60
# Stagger between players within one shared tick, so multiple players'
# coordinators don't simultaneously hammer the same shared rate-limited
# bucket (PSN's especially, since it blocks rather than failing open).
LIBRARY_BACKFILL_STAGGER_SECONDS = 15
# A title whose per-title detail fetch keeps failing (private/delisted
# title, a legacy schema our client can't parse, etc.) would otherwise
# retry forever, occupying its slot in every future cycle's budget and
# starving every other still-pending title queued behind it. After this
# many failed attempts, _backfill_platform gives up on that one title
# (marks it done with whatever summary data the bulk scan already has)
# so the pass can actually reach completion instead of stalling forever.
LIBRARY_BACKFILL_MAX_ATTEMPTS = 5
# A platform's library scan is stopped (and falls back to its last known
# games) once this long passes without it finishing another game. Measured
# from the last game rather than from the start, because a first scan of a
# large library legitimately takes longer than this (~2.5s of SteamGridDB
# artwork lookups per new game) -- only a scan that has stopped moving
# trips it. Without it, one stuck call froze every platform's library for
# that player until a restart: the platforms are saved together, and the
# next scan is only scheduled once the current one finishes.
LIBRARY_PLATFORM_SCAN_STALL_TIMEOUT_SECONDS = 900

# ZOMBIE ATTRIBUTE CLEANUP
ZOMBIE_ATTRIBUTES = ["grace_period_active", "xbox_last_seen_game", "debug_sync"]

PLATFORM_CONFIG = {
    "playnite": {
        "icon": "gaming-status:playnite",
        "name_suffix": "Playnite",
        "group": "PC",
    },
    "gsa": {
        "icon": "mdi:gamepad-square",
        "name_suffix": "GSA",
        "group": "PC",
    },
    "custom": {"icon": "mdi:gamepad-square", "name_suffix": "Custom", "group": "PC"},
    "steam": {"icon": "mdi:steam", "name_suffix": "Steam", "group": "PC"},
    "xbox": {
        "icon": "mdi:microsoft-xbox",
        "name_suffix": "Xbox",
        "idle_states": ["Home", "Xbox App", "Online", "Microsoft Store"],
        "group": "Xbox",
    },
    "playstation": {
        "icon": "mdi:sony-playstation",
        "name_suffix": "PlayStation",
        "group": "PlayStation",
    },
    # Fed by the Gaming Status Nintendo app, which reads a friend's presence
    # from the Nintendo Switch Online app API through a secondary Nintendo
    # account and publishes it over MQTT as sensor.nintendo_<friend>.
    "nintendo": {
        "icon": "mdi:nintendo-switch",
        "name_suffix": "Nintendo",
        "group": "Nintendo",
    },
    "discord": {
        "icon": "gaming-status:discord",
        "name_suffix": "Discord",
        "group": "PC",
    },
}

# Object-id prefix of the sensors the Gaming Status Nintendo app publishes
# (sensor.nintendo_<friend>), used to filter the Nintendo slot's dropdown.
NINTENDO_SENSOR_PREFIX = "nintendo_"

PLATFORM_PRIORITY = [
    "gsa",
    "custom",
    "steam",
    "xbox",
    "playstation",
    "nintendo",
    "playnite",
    "discord",
]
PLAYER_PLATFORMS = [
    "gsa",
    "custom",
    "steam",
    "xbox",
    "playstation",
    "nintendo",
    "playnite",
    "discord",
]

# Gaming Status Agent reports which PC launcher a game came from in its
# "Launcher" attribute (Epic, Steam, GOG, Battle.net, Xbox, Ubisoft, EA,
# Amazon Games, Playnite, RetroArch, PCSX2, RPCS3, Custom). That value is surfaced as the platform
# label; launchers with a recognizable icon get it, the rest fall back to
# the gsa platform icon.
# Launchers the Agent can optionally detect in place of the native Steam /
# Xbox integrations. Games on these are attributed to that native platform,
# and the Agent yields to the native sensor when both see the same game.
GSA_NATIVE_LAUNCHERS = ("steam", "xbox")

# "gaming-status:" icons are brand logos MDI lacks, from the integration's
# own icon set (see frontend_icons.py).
GSA_LAUNCHER_ICONS = {
    "steam": "mdi:steam",
    "xbox": "mdi:microsoft-xbox",
    "playnite": "gaming-status:playnite",
    "epic": "gaming-status:epic",
    "ubisoft": "gaming-status:ubisoft",
    "battle.net": "gaming-status:battlenet",
    "gog": "gaming-status:gog",
    "riot games": "gaming-status:riot",
    "ea": "gaming-status:ea",
    "amazon games": "gaming-status:amazongames",
    "roblox": "gaming-status:roblox",
    "rockstar games": "gaming-status:rockstar",
    "lutris": "gaming-status:lutris",
    "retroarch": "gaming-status:retroarch",
    "dolphin": "gaming-status:dolphin",
    # Emulators with no logo that's free to use share a classic controller.
    **dict.fromkeys(
        (
            "pcsx2",
            "rpcs3",
            "duckstation",
            "ppsspp",
            "cemu",
            "xemu",
            "xenia",
            "melonds",
            "mgba",
            "azahar",
            "flycast",
            "vita3k",
            "shadps4",
        ),
        "mdi:controller-classic",
    ),
    "minecraft": "mdi:minecraft",
}

# Epic has no presence sensor of its own: its games arrive through the Agent
# (Launcher "Epic"), and its achievements come from the player's public Epic
# profile, keyed by a per-player account ID stored alongside (not as) a
# platform slot -- the same pattern as "ps3". "epic" is a "Platforms to
# Track" toggle (it gates the Epic account field and everything using it),
# but deliberately not in PLAYER_PLATFORMS/PLATFORM_CONFIG, which would make
# it a status sensor; players store the ID under PLAYER_EPIC_ACCOUNT_ID, so
# the many `player_data.get(platform)` loops over enabled platforms skip it.
PLAYER_EPIC_ACCOUNT_ID = "epic_account_id"
GSA_LAUNCHER_EPIC = "epic"
# Optional Agent attribute carrying the running Epic game's CatalogNamespace,
# which equals the sandboxId Epic's achievement queries use. When absent the
# game is matched to the profile by title.
GSA_ATTR_EPIC_SANDBOX_ID = "Epic Sandbox ID"
# Ubisoft, like Epic, is a "Platforms to Track" toggle without a status
# sensor. Its data comes from Gaming Status Agent, which reads Ubisoft
# Connect's local cache and publishes it over MQTT (see ubisoft_feed.py):
# the running game's ID, and the topic base the library/icons live under.
GSA_LAUNCHER_UBISOFT = "ubisoft"
GSA_ATTR_UBISOFT_GAME_ID = "Ubisoft Game ID"
GSA_ATTR_UBISOFT_TOPIC = "Ubisoft Topic"
# GOG works like Epic: no status sensor (its games arrive through the Agent,
# Launcher "GOG"), with achievements and the library read from the player's
# public GOG profile, keyed by their GOG username.
PLAYER_GOG_USERNAME = "gog_username"
GSA_LAUNCHER_GOG = "gog"
# Optional Agent attribute carrying the running GOG game's product ID (the
# registry key GOG Galaxy installs it under), which is the game id GOG's
# profile pages use. When absent the game is matched by title.
GSA_ATTR_GOG_GAME_ID = "GOG Game ID"
# Optional Agent attribute naming the system an emulator (RetroArch, PCSX2,
# RPCS3) is running the game for, e.g. "Super Nintendo". Shown as the
# sensor's "console" attribute; "None" when not an emulated game.
GSA_ATTR_CONSOLE = "Console"
LIBRARY_ONLY_PLATFORM_CONFIG = {
    "epic": {"icon": "gaming-status:epic", "name_suffix": "Epic"},
    "ubisoft": {"icon": "gaming-status:ubisoft", "name_suffix": "Ubisoft"},
    "gog": {"icon": "gaming-status:gog", "name_suffix": "GOG"},
}

# ---------------------------------------------------------------------------
# Menu option identifiers
# ---------------------------------------------------------------------------
MENU_GLOBAL_SETTINGS = "global_settings"
MENU_MANAGE_PLAYERS = "manage_players"
MENU_NOTIFICATIONS = "notifications"
MENU_PARENTAL = "parental_controls"
MENU_CUSTOM_ARTWORK = "custom_artwork"
MENU_OVERRIDES = "overrides_exclusions"
MENU_ACHIEVEMENTS_RATINGS = "achievements_ratings"
MENU_ADVANCED = "advanced"
MENU_PUBLIC_PAGE = "public_page"
MENU_SHARED_PLAYERS = "shared_players"

# ---------------------------------------------------------------------------
# Option keys
# ---------------------------------------------------------------------------
OPT_RESET_HISTORY = "reset_history"
OPT_REMOVE_DISABLED_SENSORS = "remove_disabled_sensors"
DEFAULT_REMOVE_DISABLED_SENSORS = False
OPT_GRACE_PERIOD = "grace_period_seconds"
OPT_AWAY_GRACE_PERIOD = "away_grace_period_seconds"
OPT_TRANSITION_GRACE = "game_transition_grace_seconds"
OPT_MIN_SESSION = "min_session_duration"
OPT_SAME_GAME_PREFIX_WORDS = "same_game_prefix_words"
DEFAULT_SAME_GAME_PREFIX_WORDS = 2
# On by default (and switched on for existing installs by the 4.3 migration):
# non-admin users, such as a child's account, can't edit play history, lift
# parental limits or change the public page unless an admin turns this off.
OPT_RESTRICT_HISTORY_EDITS = "restrict_history_edits"
DEFAULT_RESTRICT_HISTORY_EDITS = True
OPT_MASTER_HANDOFF_GRACE = "master_handoff_grace_seconds"
OPT_SESSION_START_CONFIRM = "session_start_confirm_seconds"
OPT_XBOX_SESSION_START_CONFIRM = "xbox_session_start_confirm_seconds"
OPT_XBOX_GHOST_SESSION_CHECK = "xbox_ghost_session_check"
OPT_POST_SESSION_SUPPRESSION = "post_session_suppression_seconds"

OPT_ENABLED_PLATFORMS = "enabled_platforms"
DEFAULT_ENABLED_PLATFORMS = [
    "steam",
    "xbox",
    "playstation",
    "epic",
    "ubisoft",
    "gog",
    "discord",
    "gsa",
    "custom",
    "playnite",
]

OPT_ENABLE_PS3_TRACKING = "enable_ps3_tracking"
DEFAULT_ENABLE_PS3_TRACKING = False
OPT_ENABLE_NOTIFICATIONS = "enable_notifications"
DEFAULT_ENABLE_NOTIFICATIONS = False
OPT_ENABLE_PARENTAL = "enable_parental"
DEFAULT_ENABLE_PARENTAL = False

OPT_PLAYERS = "players"

OPT_ENDPOINTS = "notification_endpoints"
OPT_WEEKLY_REPORT = "weekly_report"
OPT_PLAY_RECAP = "play_recap"
OPT_NOTIFY_ARTWORK = "notify_artwork"
# A list of notification endpoint IDs; empty is off.
OPT_PLAY_TOGETHER_DESTINATIONS = "play_together_destinations"

OPT_PARENTAL = "parental_controls"

OPT_TITLE_OVERRIDES = "game_title_overrides"
OPT_TITLE_CLEANUPS = "title_cleanups"
OPT_GLOBAL_EXCLUSIONS = "global_exclusions"
OPT_USE_CACHE = "use_local_cache"
DEFAULT_USE_CACHE = True
OPT_EXTRACT_COLOR = "extract_colors"
DEFAULT_EXTRACT_COLOR = True
OPT_CACHE_MAX_FILES = "cache_max_files"
DEFAULT_CACHE_MAX_FILES = 200
OPT_CACHE_MAX_DAYS = "cache_max_days"
DEFAULT_CACHE_MAX_DAYS = 30

OPT_CUSTOM_GRID = "custom_grid"
OPT_CUSTOM_HERO = "custom_hero"
OPT_CUSTOM_LOGO = "custom_logo"
OPT_CUSTOM_ICON = "custom_icon"
OPT_CUSTOM_COLORS = "custom_colors"

OPT_DISCORD_COLORS = "discord_colors"

DISCORD_COLOR_DEFAULT = "default"
DISCORD_COLOR_PLATFORM = "platform"
DISCORD_COLOR_GAME = "game"
DISCORD_COLOR_CUSTOM = "custom"

# Notification endpoint types (the stored "type" value is the label itself,
# so these strings can never be renamed without migrating saved endpoints).
ENDPOINT_TYPE_MOBILE_APP = "Mobile App"
ENDPOINT_TYPE_DISCORD = "Discord"
ENDPOINT_TYPE_SMS = "SMS"
# Posts straight to a Discord webhook URL instead of through a notify.*
# service, so it needs no Discord bot or HA Discord integration.
ENDPOINT_TYPE_DISCORD_WEBHOOK = "Discord Webhook"
ENDPOINT_TYPES = [
    ENDPOINT_TYPE_MOBILE_APP,
    ENDPOINT_TYPE_DISCORD,
    ENDPOINT_TYPE_DISCORD_WEBHOOK,
    ENDPOINT_TYPE_SMS,
]
# Dropdown labels where they differ from the stored value. "Discord" is
# shown as "Discord Bot" to tell it apart from Discord Webhook, while saved
# endpoints keep their original "Discord" value.
ENDPOINT_TYPE_LABELS = {ENDPOINT_TYPE_DISCORD: "Discord Bot"}
# Both Discord types render the same Markdown embed content.
DISCORD_ENDPOINT_TYPES = (ENDPOINT_TYPE_DISCORD, ENDPOINT_TYPE_DISCORD_WEBHOOK)

# Extra keys a Discord Webhook endpoint stores alongside name/type.
EP_WEBHOOK_URL = "webhook_url"
EP_WEBHOOK_USERNAME = "webhook_username"
EP_WEBHOOK_AVATAR_URL = "webhook_avatar_url"
# Opt-in (off by default): edit the session's "started playing" message into
# the "finished" one instead of posting a second message.
EP_EDIT_SESSION_MESSAGES = "edit_session_messages"
# Opt-in (off by default), only used with EP_EDIT_SESSION_MESSAGES: an embed
# timestamp that's refreshed on each edit, so a finished session shows when
# it ended (the message's own time stays the time it was first posted).
EP_EDIT_TIMESTAMP = "edit_timestamp"

WEBHOOK_TIMEOUT_SECONDS = 15
# A tracked "started playing" message older than this is assumed orphaned
# (its session never produced a stop) and is forgotten on load.
WEBHOOK_MESSAGE_MAX_AGE_DAYS = 7
# Discord allows ~5 requests per 2 seconds per webhook.
WEBHOOK_RATE_LIMIT_CAPACITY = 5
WEBHOOK_RATE_LIMIT_PER_SECOND = 2.5
# On a 429, wait and retry once only if Discord asks for this long or less.
WEBHOOK_MAX_RETRY_WAIT_SECONDS = 10

# ---------------------------------------------------------------------------
# Content/age rating thresholds (parental "ratings" rule)
# ---------------------------------------------------------------------------
# Stored value is a board-agnostic numeric age floor, not an ESRB letter, so
# the same options keep working unchanged if PEGI/other boards are added later.
RATING_THRESHOLD_OPTIONS = [
    (0, "Ages 3+ (Everyone)"),
    (10, "Ages 10+ (Everyone 10+)"),
    (13, "Ages 13+ (Teen)"),
    (17, "Ages 17+ (Mature)"),
    (18, "Ages 18+ (Adults Only)"),
]

# Manual per-game rating overrides (Advanced Settings), for games the rating
# provider has no data for. Free-text entry uses these short ESRB-style codes,
# which get resolved to the same board-agnostic age floor used everywhere else.
OPT_RATING_OVERRIDES = "rating_overrides"
RATING_OVERRIDE_CODES = {"E": 0, "E10": 10, "T": 13, "M": 17, "AO": 18}

# ---------------------------------------------------------------------------
# Native platform achievement/trophy/rating enrichment (current game only,
# never a full library -- see steam_client.py/psn_client.py). Two
# independent opt-in toggles, both off by default: existing installs must
# not start any new API traffic (especially a brand-new PSN OAuth session)
# just from updating Gaming Status.
#
# Split into two because the cost/purpose differs: native ratings are free
# for Steam (public store API, no credential) and Xbox (reads an
# already-tracked sibling entity's attribute, no credential) and only
# genuinely costs anything for PSN (opens the same kind of authenticated
# session achievement tracking needs) -- while achievement/trophy tracking
# always needs a resolved credential and periodic recheck polling for every
# platform. A user who only wants Parental Controls' Content Rating Limit
# shouldn't have to opt into achievement polling (and vice versa).
# ---------------------------------------------------------------------------
OPT_ENABLE_NATIVE_RATINGS = "enable_native_ratings"
DEFAULT_ENABLE_NATIVE_RATINGS = False

OPT_ENABLE_ACHIEVEMENT_TRACKING = "enable_achievement_tracking"
DEFAULT_ENABLE_ACHIEVEMENT_TRACKING = False

# Manual override credentials -- only used when the matching official
# integration (steam_online/playstation_network) isn't installed/configured,
# or the user explicitly wants a different credential than the one already
# in use there. Stored in entry.data like the other API keys.
CONF_STEAM_ACHIEVEMENTS_API_KEY_OVERRIDE = "steam_achievements_api_key_override"
CONF_PSN_NPSSO_OVERRIDE = "psn_npsso_override"

OPT_ACHIEVEMENT_RECHECK_SECONDS = "achievement_recheck_seconds"
DEFAULT_ACHIEVEMENT_RECHECK_SECONDS = 900
MIN_ACHIEVEMENT_RECHECK_SECONDS = 300

# Full-library scan (every game ever played, not just the current one) --
# a much heavier, separately opt-in feature nested under achievement
# tracking above, since it reuses the same resolved credentials but adds
# its own scheduled scan + new sensors. Off by default, same reasoning.
OPT_ENABLE_LIBRARY_SCAN = "enable_library_scan"
DEFAULT_ENABLE_LIBRARY_SCAN = False
OPT_LIBRARY_SCAN_INTERVAL_HOURS = "library_scan_interval_hours"
DEFAULT_LIBRARY_SCAN_INTERVAL_HOURS = 12
MIN_LIBRARY_SCAN_INTERVAL_HOURS = 1
MAX_LIBRARY_SCAN_INTERVAL_HOURS = 24

# Achievement Store Overrides (a player's Achievement Tracking section): which
# store a game's achievements belong to, for a game whose achievements appear
# under a store the player doesn't own it on -- e.g. a GOG game that uses Epic
# Online Services also shows up on the player's Epic profile. One
# "Game = Store" per line, saved in the player's data under this key as a
# list of {"game", "store"}. Empty by default, so nothing changes unless a
# line is added. See utils.achievement_store_override.
PLAYER_ACHIEVEMENT_STORE_OVERRIDES = "achievement_store_overrides"
# Store key -> the platform label unlocks are recorded with. The keys are
# also the library-scan platforms a game is removed from when overridden to
# a different store.
ACHIEVEMENT_STORE_LABELS = {
    "steam": "Steam",
    "xbox": "Xbox",
    "playstation": "PlayStation",
    "epic": "Epic",
    "gog": "GOG",
    "ubisoft": "Ubisoft",
}
# Accepted spellings for the store, matched case-insensitively.
ACHIEVEMENT_STORE_ALIASES = {
    **{key: key for key in ACHIEVEMENT_STORE_LABELS},
    "psn": "playstation",
    "epic games": "epic",
    "gog galaxy": "gog",
    "ubisoft connect": "ubisoft",
}

# HA core's official steam_online integration stores the raw Steam Web API
# key at entry.data[homeassistant.const.CONF_API_KEY] -- safe to import
# directly since CONF_API_KEY is a generic core constant. Its own domain,
# though, is only ever referenced as a literal string (never imported),
# since "import homeassistant.components.steam_online" would fail hard if
# that integration isn't installed at all.
HA_STEAM_ONLINE_DOMAIN = "steam_online"

# steam_online's own image base URL and file names, as used for the account
# sensor's game_image_header / game_image_main attributes. Those attributes
# (with game, game_id, game_icon, last_online and level) are deprecated and
# can be removed in HA 2027.2 (home-assistant/core#183307); once they are
# gone, Gaming Status rebuilds the same two URLs from the Now playing
# sensor's app_id so the cover art it picks doesn't change.
HA_STEAM_STORE_ASSET_URL = (
    "https://shared.fastly.steamstatic.com/store_item_assets/steam/apps/"
)
HA_STEAM_HEADER_IMAGE_FILE = "header.jpg"
HA_STEAM_MAIN_IMAGE_FILE = "capsule_616x353.jpg"

# HA core's official playstation_network integration stores the NPSSO at
# entry.data["npsso"] -- confirmed live against HA core's dev branch source
# (homeassistant/components/playstation_network/const.py: CONF_NPSSO =
# "npsso"). Kept as a literal (not imported) for the same reason as above --
# this domain may not be installed at all.
HA_PLAYSTATION_NETWORK_DOMAIN = "playstation_network"
HA_PSN_NPSSO_KEY = "npsso"

# HA core's official xbox integration is OAuth2-based (config_entry_oauth2_flow),
# with the token stored at entry.data["token"] (standard shape). Reused via the
# public config_entry_oauth2_flow.async_get_config_entry_implementation() +
# OAuth2Session() helpers -- the same ones the xbox component calls on itself --
# never entry.runtime_data. Kept as a literal for the same "may not be
# installed" reason as the other HA_*_DOMAIN constants above.
HA_XBOX_DOMAIN = "xbox"

# Steam Web API -- official, static key, no OAuth.
STEAM_API_BASE = "https://api.steampowered.com"
STEAM_STORE_API_BASE = "https://store.steampowered.com/api"

# Epic public-profile achievements -- unofficial, undocumented GraphQL used by
# the Epic Games Store website. No sign-in: it only works for profiles set to
# public. Full query text is sent (Epic's persisted-query hashes are not
# accepted on this host). store.epicgames.com/graphql is Cloudflare-gated and
# deliberately not used.
EPIC_GRAPHQL_URL = "https://website.graphql.epicgames.com/graphql"
EPIC_LOCALE = "en-US"
# Achievement definitions (names, descriptions, icons) rarely change.
EPIC_DEFINITIONS_CACHE_SECONDS = 24 * 3600
# Library scan: games whose unlock count rose since the last scan get their
# individual unlocks fetched (for achievement history), at most this many
# per scan; the rest catch up on later scans.
EPIC_LIBRARY_DETAIL_BUDGET = 5

# GOG public-profile data -- unofficial, undocumented endpoints behind
# gog.com's own profile pages. No sign-in: only works while the profile and
# its games are public. The games list is JSON; a game's achievements are
# embedded as JSON in its (HTML) profile page.
GOG_PROFILE_BASE = "https://www.gog.com/u"
# How long the current-game lookup reuses one read of the games list.
GOG_LIBRARY_CACHE_SECONDS = 30 * 60
# Library scan: played games whose achievement percentage changed since the
# last scan (or whose counts aren't known yet) get their achievement page
# read, at most this many per scan; the rest catch up on later scans.
GOG_LIBRARY_DETAIL_BUDGET = 10

# PSN Trophy/Catalog API -- unofficial but stable, community-documented
# (https://andshrew.github.io/PlayStation-Trophies/#/APIv2). Base URLs
# confirmed live against psnawp_api's own endpoints.py (the library HA
# core's official playstation_network integration itself depends on).
PSN_AUTH_BASE = "https://ca.account.sony.com/api/authz/v3/oauth"
PSN_TROPHY_API_BASE = "https://m.np.playstation.com/api/trophy/v1"
PSN_CATALOG_API_BASE = "https://m.np.playstation.com/api/catalog/v2/titles"
PSN_PRESENCE_API_BASE = "https://m.np.playstation.com/api/userProfile/v2/internal/users"
PSN_PROFILE_BASE = "https://m.np.playstation.com/api/userProfile/v1/internal/users"
PSN_LEGACY_PROFILE_BASE = (
    "https://us-prof.np.community.playstation.net/userProfile/v1/users"
)
PSN_OAUTH_CLIENT_ID = "09515159-7237-4370-9b40-3806e67c0891"
PSN_OAUTH_BASIC_AUTH_HEADER = (
    "Basic MDk1MTUxNTktNzIzNy00MzcwLTliNDAtMzgwNmU2N2MwODkxOnVjUGprYTV0bnRCMktxc1A="
)
PSN_OAUTH_SCOPE = "psn:mobile.v2.core psn:clientapp"
PSN_OAUTH_REDIRECT_URI = "com.scee.psxandroid.scecompcall://redirect"

RATE_LIMIT_ACQUIRE_TIMEOUT_SECONDS = 20
STEAM_RATE_LIMIT_CAPACITY = 20
STEAM_RATE_LIMIT_PER_SECOND = 4
PSN_RATE_LIMIT_CAPACITY = 15
PSN_RATE_LIMIT_PER_SECOND = 250 / 900  # ~250/15min effective ceiling
# Epic publishes no limits for this endpoint; stay well under anything a
# website visitor would generate.
EPIC_RATE_LIMIT_CAPACITY = 5
EPIC_RATE_LIMIT_PER_SECOND = 0.5
# GOG publishes no limits either; same website-visitor pace as Epic.
GOG_RATE_LIMIT_CAPACITY = 5
GOG_RATE_LIMIT_PER_SECOND = 0.5

# SteamGridDB pacing for the full-library scan's remote-URL-only art lookup
# (utils.fetch_game_grid_urls_remote), since a library scan can mean
# hundreds of lookups in one pass.
STEAMGRIDDB_RATE_LIMIT_CAPACITY = 5
STEAMGRIDDB_RATE_LIMIT_PER_SECOND = 2
# Block applied to the shared SteamGridDB limiter on a 429 that carries no
# Retry-After header.
STEAMGRIDDB_DEFAULT_RETRY_AFTER_SECONDS = 60
# How long the Xbox art backfill (deferrable, unlike scans) sits out after
# any SteamGridDB 429.
STEAMGRIDDB_BACKFILL_COOLDOWN_SECONDS = 1800

# ---------------------------------------------------------------------------
# Public (no-login) status page -- see public_page.py. Which players appear
# is a per-player opt-in (Player Details > "Show on public page"); these
# options control whether the page is served at all and what it shows.
# ---------------------------------------------------------------------------
OPT_PUBLIC_PAGE_ENABLED = "public_page_enabled"
OPT_PUBLIC_PAGE_TITLE = "public_page_title"
DEFAULT_PUBLIC_PAGE_TITLE = "Gaming Status"
# The page's own heading (icon, title, and players online) and its last line
# (when it was updated, and the Gaming Status link).
OPT_PUBLIC_PAGE_SHOW_HEADER = "public_page_show_header"
OPT_PUBLIC_PAGE_SHOW_FOOTER = "public_page_show_footer"
# Dashboard view the public page mirrors, stored as "<dashboard url_path>|
# <view path or index>" (url_path empty for the default Overview dashboard).
# Unset = the built-in default layout below.
OPT_PUBLIC_PAGE_SOURCE_VIEW = "public_page_source_view"
PUBLIC_PAGE_DEFAULT_LAYOUT = "__default__"
# Cards the built-in default layout shows: general cards once (all public
# players), per-player cards grouped under each public player.
OPT_PUBLIC_PAGE_GENERAL_CARDS = "public_page_general_cards"
DEFAULT_PUBLIC_PAGE_GENERAL_CARDS = [
    "gaming-status-card",
    "gaming-status-weekly-activity-card",
    "gaming-status-leaderboard-card",
    "gaming-status-recent-sessions-card",
    "gaming-status-recent-achievements-card",
]
OPT_PUBLIC_PAGE_PLAYER_CARDS = "public_page_player_cards"
DEFAULT_PUBLIC_PAGE_PLAYER_CARDS = ["gaming-status-library-card"]
# Default layout only: the Library card leaves out games with no
# achievements earned, and is skipped for a player with none at all.
OPT_PUBLIC_PAGE_HIDE_ZERO_ACHIEVEMENTS = "public_page_hide_zero_achievements"
DEFAULT_PUBLIC_PAGE_HIDE_ZERO_ACHIEVEMENTS = True
OPT_PUBLIC_PAGE_SHOW_GAMERTAGS = "public_page_show_gamertags"
OPT_PUBLIC_PAGE_CARDS_URL = "public_page_cards_url"
# "auto" follows the visitor's device; "light"/"dark" force one for everyone.
OPT_PUBLIC_PAGE_THEME_MODE = "public_page_theme_mode"
DEFAULT_PUBLIC_PAGE_THEME_MODE = "auto"
PUBLIC_PAGE_THEME_MODES = ("auto", "light", "dark")
# An installed Home Assistant theme, or the default below: the mirrored
# view's own theme if it sets one, else Home Assistant's default colors.
OPT_PUBLIC_PAGE_THEME = "public_page_theme"
PUBLIC_PAGE_THEME_DEFAULT = "__default__"
# Private link: every public URL then needs ?key=<OPT_PUBLIC_PAGE_KEY> (404
# otherwise), so the page can't be found by probing its fixed path. On by
# default for new setups; config entries from before version 4.2 were migrated
# to an explicit False so links they already shared keep working.
# Regenerating the key revokes every link handed out with the old one.
OPT_PUBLIC_PAGE_REQUIRE_KEY = "public_page_require_key"
DEFAULT_PUBLIC_PAGE_REQUIRE_KEY = True
OPT_PUBLIC_PAGE_KEY = "public_page_key"
OPT_PUBLIC_PAGE_REGENERATE_KEY = "public_page_regenerate_key"
# Optional origin people reach the page at (e.g. https://gaming.example.com,
# a subdomain reverse-proxied to HA), stored with no trailing "/". The page
# path is appended, since the page loads its JSON/scripts by absolute path.
# Empty = HA's own external URL. Used for notification links and the link
# shown in options; the page itself is unaffected.
OPT_PUBLIC_PAGE_BASE_URL = "public_page_base_url"
# Opt-in: start/switch/stop/achievement notifications for players shown on
# the page link to it (Mobile App tap, Discord embed title). Off by default
# so existing notifications are unchanged.
OPT_NOTIFY_LINK_PUBLIC_PAGE = "notify_link_public_page"
