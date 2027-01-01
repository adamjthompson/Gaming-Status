# Sharing with Friends
With [Gaming Status Server](https://github.com/adamjthompson/Gaming-Status-Server), you can share your players with friends and add their players to your Home Assistant. Both of you need Gaming Status Server and Gaming Status 2026.12.11 or later. It works both ways, and only one of you needs a public URL for the Server, so it works even if the other's internet provider uses CGNAT.

You choose everything in the Server's web UI, under **Friends**: which of your players each friend gets (different friends can get different players), whether to include gamertags, and which of a friend's players to add here, with or without their game libraries. A player a friend has just started sharing is marked **New** and isn't added until you select it. The Server's documentation explains how to invite a friend.

Gaming Status needs no setup for this, as long as it shares the Server's MQTT broker.

## What your friends get
For each player you share, Gaming Status sends what it shows for them: the player's master sensor (current game, play history, recent sessions, and achievements), each platform's sensor, and, if your friend chose to include them, the game library sensors. It's filtered the same way as the [Public Page](public-page.md): credentials, account IDs, and parental control data are never sent. Gamertags are removed unless you turn on **Share gamertags** for that friend in the Server.

Only players you've shared with at least one friend are sent, and only to the friends you chose. Your friends' players are never passed on to your other friends.

A sensor is sent again only when it changes, so a large game library isn't sent again after Home Assistant restarts. A library's artwork is named by where it came from, such as SteamGridDB, and custom artwork in a library isn't sent.

## Your friends' players here
Each of a friend's players appears as a device named after the player, such as **Sam**, with the model **Shared player**. It's connected via a device for that friend, such as **Alex**, with the model **Friend's Gaming Status Server**. See [Devices](../reference/devices.md#friends-devices). Its sensors are named like your own players', such as **Sam Gaming Status** and **Sam Steam Library**, and their entity IDs include the friend: `sensor.gaming_status_shared_alex_sam_master` and `sensor.gaming_status_shared_alex_sam_library_steam`. Each has the same attributes as on your friend's Home Assistant, plus `shared_from`, the friend's name. Gaming Status Cards show them like your own players, with a small friends icon after the name (see [Gaming Status Cards](https://github.com/adamjthompson/Gaming-Status-Cards)). Diagnostic sensors, such as when a game library last synced, aren't shared.

* They're read-only, and their history comes from your friend's Home Assistant, so the recorder doesn't store their attributes.
* While your friend's Server isn't connected, their sensors show as unavailable.
* They count toward **Players Online** and **Anyone Gaming**, like your own players.
* Their sessions fire the same `gaming_status_session_started`, `_switched`, and `_ended` events as your own players, and their new achievements fire `gaming_status_achievement_unlocked`, so automations work with them. The events name the player with their friend, for example **Sam (Alex)**, so two friends' players named Sam stay apart, and achievement events add `shared_from`. See [Events](../reference/events.md#friends-players).
* Parental controls never apply to them, and they're left out of the weekly report.
* They never appear on your public page.
* **Artwork:** for each image, Gaming Status uses your own cached artwork for the same game if you have it, so nothing is downloaded. Otherwise it downloads the image from where your friend's Gaming Status got it, such as SteamGridDB. Custom artwork and avatars, which have no public source, come from your friend's Server. Images are saved once each in `www/gaming_status_cache/shared/`, separately from your own artwork, and deleted once none of your friends' players use them (see [Size limits](#size-limits)). An update waits up to 10 seconds for its images, then goes ahead with the image's original address, or without the image. Game libraries can have thousands of images, so theirs aren't downloaded: a library uses your own cached artwork for a game if you have it, or the image's original address.
* When your friend stops sharing a player, or either of you removes the other as a friend, that player's device and sensors are removed.

## Notifications for friends' players
Under **Configure → Friends' Players**, select one of your friends' players to choose its notifications: when it starts or stops gaming, when it unlocks an achievement or trophy, and when it plays the same game as one of your own players (if **Send Playing Together Notifications** is on). The choices are the same as for your own players, under **Manage Players**, and the notification artwork works the same way. Your friend's Gaming Status tracks their achievements, so achievement notifications work even with **Achievement/Trophy Tracking** off here.

Notifications name a friend's player as you'd name your own, such as "Sam started playing". Turn on **Include Friend's Name** for that player to make it "Sam (Alex) started playing".

The notification fields and **Include Friend's Name** appear only when **Enable Notifications & Reporting** is on and you've added at least one notification under **Notifications & Reporting**. Until then, the screen asks you to do that first.

The menu item appears once a friend shares a player with you. Nothing is sent for a friend's player until you choose where. If your friend stops sharing a player, its settings are kept for 30 days, in case they share it again.

## Is a friend's Server connected?
Each friend gets a device named after them, such as **Alex**, with a connectivity sensor named **Alex Server**, such as `binary_sensor.gaming_status_friend_alex`. It shows **Connected** or **Disconnected**, even when that friend shares no players with you. Its `friend` attribute is the friend's name, and its `players` attribute lists the players you've added from them. Use it on a dashboard or in an automation, for example to be told when a friend's Server has been disconnected for a day. The Server's web UI also shows each friend as **Online** or **Offline**.

## Size limits
Gaming Status keeps what it sends small enough for the MQTT broker, and limits what it downloads for friends' players:

* **Sensors:** a shared sensor is at most 1,000,000 bytes. If one is larger, its largest attributes are shortened until it fits, keeping the newest entries.
* **Sent images:** custom artwork and avatars sent to friends are at most 512 KiB each, with at most 20 for each sensor. Larger ones aren't sent. Images with a public source, such as SteamGridDB, aren't sent at all: your friend's Gaming Status downloads them.
* **Retries:** if the MQTT broker doesn't take a message, for example while it's disconnected, Gaming Status tries again every 30 seconds. It logs one warning until it succeeds.
* **Downloads:** Gaming Status downloads at most 500 images a day for each friend's players, each at most 2 MiB, and saves at most 256 MiB for each friend. After that, images use their original address. An image that's too large is tried again after a day, and one that couldn't be downloaded after 15 minutes.
* **Achievements:** at most 100 new achievements an hour are announced for each friend's player.
* **Clean-up:** images that none of your friends' players use are deleted, usually within about two hours. When Gaming Status starts, it also deletes friends' images more than 30 days old.
