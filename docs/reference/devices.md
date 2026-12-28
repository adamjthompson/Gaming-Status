# Devices

Every player gets their own Home Assistant **Device** (Settings → Devices & Services → Gaming Status → Devices), named after the player and grouping *all* of their entities together — platform sensors, the Master and PC sub-master sensors, Game Library sensors, and their Game Library Refresh button all live under one device page, instead of a flat list of unrelated entities. The device's "model" field lists whichever platforms that player has configured (e.g. "Steam + Xbox").

![A player's device page, with sensors, a refresh button, and settings](../images/device-page.png)

The two entities that aren't tied to any single player — **Players Online** and **Anyone Gaming** — are grouped under a separate, shared **Gaming Status** hub device instead.

Deleting a player from Manage Players removes their entire device (and everything on it) in one go.

## Friends' devices
With [Sharing with Friends](../configuration/sharing-with-friends.md), each friend gets a device named after them, such as **Alex**, with the model **Friend's Gaming Status Server**. It holds that friend's connectivity sensor, **Alex Server**.

Each of a friend's players gets a device named after the player, such as **Sam**, with the model **Shared player**. It's connected via the friend's device, so its page shows **Connected via Alex**. It holds that player's read-only sensors. When your friend stops sharing the player, or either of you removes the other as a friend, the player's device is removed.
