# Public Page
An optional page that anyone with the link can view **without logging in**, at `/gaming_status/public` on your Home Assistant address (e.g. `http://<your-ha-ip>:8123/gaming_status/public`). It uses the same cards as [Gaming Status Cards](https://github.com/adamjthompson/Gaming-Status-Cards), so it looks like your own dashboards, and refreshes about once a minute while it's in view, showing when it was last updated at the bottom. Sharing the link in Discord, iMessage, Slack, and similar apps shows a preview with the page title, icon, and how many players are online. The page needs Gaming Status Cards installed (as a dashboard resource, which the Marketplace sets up for you, or HACS before Home Assistant 2026.11); without it, the page says Gaming Status Cards needs to be installed instead of showing cards. For security, the page only ever runs the cards script you've installed, never one fetched from elsewhere. The settings screen shows the page's full link.

![The public page, showing who's online, weekly stats, a leaderboard, recent sessions, and gamercards](../images/public-page-view.png)

The page returns "Not found" until **Enable public page** is on *and* at least one player has **Show on public page** selected (Manage Players → Player Details). Only those players appear, and the page's "players online" counts include only them. Both can also be changed from switches on the devices; with **Restrict history edits, parental settings, and the public page to admins** on (Advanced Settings), only administrators can use those switches.

* **Enable public page:** Serves the page. For people outside your network to see it, either serve it through [Gaming Status Server](#sharing-the-page-through-gaming-status-server) or make Home Assistant reachable from the internet (see [Sharing the page outside your network](public-page.md#sharing-the-page-outside-your-network)).
* **Require private link:** On by default for new setups. Installs set up before it became the default keep it off, so links already shared keep working; turning it on is recommended if your Home Assistant is reachable from the internet. When on, the page's link gets a secret `?key=...` added, and anyone opening the plain address gets "Not found". Share the full link shown at the top of the settings screen.
* **Regenerate private link key:** Creates a new key on save. Every link shared with the old key stops working.
* **Public page URL:** *(Optional)* The address people use to reach the page, if it's different from your Home Assistant URL, such as a subdomain that forwards to Home Assistant (see [Sharing the page outside your network](#sharing-the-page-outside-your-network)). Enter the https address, such as `https://gaming.example.com`; `/gaming_status/public` is added for you, and a pasted full page link is shortened to just the address. Use the address that serves the page directly, not a short one that only redirects to it, because a redirect can drop the private link key. This changes only the link shown at the top of the settings screen, the link in notifications, and the page's link previews (for example in Discord or iMessage); the page itself works the same. With [Gaming Status Server](#sharing-the-page-through-gaming-status-server), set it to the Server's public URL.
* **Link notifications to this page:** Off by default. See [Notification links](#notification-links).
* **Page title:** Shown as the page heading and browser tab title. Default: Gaming Status.
* **Show header:** On by default. The icon, page title, and number of players online at the top of the page. With it off, the title still shows in the browser tab and link previews, and a message still appears if the page can't load.
* **Show footer:** On by default. The time the page was last updated and the Gaming Status link at the bottom of the page.
* **Dashboard view to mirror:** Design the page on any dashboard view with the cards' own editors, and the public page shows the Gaming Status cards from that view with the same settings and layout: a Sections view keeps its section widths, card sizes, and maximum number of columns, and stacks and grids keep their arrangement. On a Sections view, the page shows as many columns as the dashboard does in the same size window with Home Assistant's sidebar open. Visibility conditions aren't applied, and period arrows aren't shown, because the page has only the current periods. Other card types are skipped, as are cards pinned to a player who isn't public. A dedicated dashboard hidden from the sidebar works well. Leave it on **Built-in default layout** to have the page laid out automatically instead.
* **Default layout: general cards / cards for each player:** *(Built-in default layout only)* Which cards to show once for everyone (e.g. player list, slideshow, leaderboard, weekly stats, year calendar) and which to show grouped under each public player (e.g. Gamercard, game library, 100% completed games, near completion). Cards appear in the order listed; to reorder, remove a card and add it back to move it to the end. A per-player card is skipped for a player who doesn't have the data it needs, and the Gamercard is shown once per platform the player has a library on. The Stats card always groups its stats under headings (General, Xbox, PlayStation, and so on).
* **Exclude libraries with zero tracked achievements:** *(Built-in default layout only)* On by default. Game library cards leave out games with no achievements earned, and are skipped (or hide a platform's tab) when a player has none at all.
* **Light or dark mode:** **Auto** follows each visitor's device; **Light** or **Dark** forces it for everyone.
* **Theme:** An installed Home Assistant theme for the page. The default uses the mirrored view's own theme if it sets one, otherwise Home Assistant's default colors. The page also uses the theme's fonts, as long as it can find what loads them on your dashboards:
    * A Google Fonts or Bunny Fonts address, or an `@font-face` rule for a font file under `/local/` or `/hacsfiles/`, is found in a CSS dashboard resource, a script of your own (a dashboard resource or `frontend: extra_module_url:`), or the theme itself.
    * The page serves local font files itself, so a proxy or tunnel needs no extra paths. With Google Fonts or Bunny Fonts, each visitor's browser contacts that service.
    * A font that's only installed on your own device shows only on devices that have it.
* **Show gamertags:** Off by default. When off, gamertags are removed before any data leaves Home Assistant. When on, the built-in layout shows them in the player list and Gamercards; on a mirrored view, also turn on **Show gamertags** in each card's editor.
* **Cards script URL:** *(Optional)* Leave blank to use the Gaming Status Cards resource already installed in your dashboards; a cards script added with `frontend: extra_module_url:` in `configuration.yaml` is found too. If none is found, the page says Gaming Status Cards needs to be installed instead of showing cards. When the script is a file under `/local/` (where the Marketplace installs it, in `/local/community/`) or `/hacsfiles/` (HACS before Home Assistant 2026.11), the page serves it itself under its own address. Anything else, such as a URL on another site, is loaded from that URL. If the cards are found but can't be loaded, the page says "Couldn’t load Gaming Status Cards."

**What's never shared:** Credentials, account IDs, parental control data, content ratings, and (unless enabled) gamertags are stripped from the page's data. So are sensors that another integration added to a player's device, such as a utility meter, unless a card on the page names one. With gamertags hidden, Xbox, PlayStation, and Discord avatars are served by the page itself under opaque addresses, since their usual addresses name the account. The Year Calendar card shows which games were played each day and for how long, but the times of each session aren't in the page's data for it. A card set to show achievements includes how many were unlocked each day in each game, but not their names or times. The page's data does include Home Assistant's time zone, so its charts split days the same way your dashboards do. The Game Management card is never shown, and the page can't call any services or change anything. Each visitor's address is limited to 120 requests a minute, which is well above what an open page uses. Visitors on public IPv6 are counted per /64 network, since one home can use any address in it.

The settings:

![Public Page settings, with a private link and a page title](../images/public-page.png){ width="480" }

## Notification links
With **Link notifications to this page** on, a player's start, switch, stop, and achievement [notifications](notifications-reporting.md) open the public page:

* **Mobile App:** selecting the notification opens the page.
* **Discord Bot and Discord Webhook:** the embed's title becomes a link to the page.
* **SMS:** unchanged, no link.

A notification gets the link only if the page is enabled and its player has **Show on public page** on at the time it's sent. Other players' notifications stay as they are. The link uses **Public page URL** if it's set. Otherwise it uses Home Assistant's external URL, but only if that's an https address that isn't on your home network; if there isn't one, notifications are sent without a link. With **Require private link** on, the link includes the key, so anyone who can see the notification (for example, everyone in a Discord channel) can open the page. Regenerating the key breaks the links in notifications already sent. Parental control alerts and weekly reports never get a link.

## Sharing the page through Gaming Status Server
If you run [Gaming Status Server](https://github.com/adamjthompson/Gaming-Status-Server) for remote devices, it can serve this page at its own public URL, so Home Assistant itself never has to be reachable from the internet. This works even if your internet provider uses CGNAT. The page is still built here, with the same players, privacy filtering, layout, and private link; the Server only passes each visitor's request to Home Assistant on your network.

1. Set up the page here as usual: turn on **Enable public page**, and select **Show on public page** for each player you want to share.
2. In the Server app's options, turn on **Public page**, then restart the app. Leave **Home Assistant URL** blank unless Home Assistant uses HTTPS itself or a port other than 8123.
3. Here, set **Public page URL** to the Server's public URL, such as `https://gaming.example.com`. Notification links and link previews then point to the Server.
4. Open `https://gaming.example.com/gaming_status/public`, adding `?key=…` if **Require private link** is on. The link at the top of this settings screen has it.

You don't need the path list, `use_x_forwarded_for`, or `trusted_proxies` below. The Server passes on only the page, its data, scripts, artwork in `/local/gaming_status_cache/` and `/local/gaming_status/`, and gamerpics; the rest of Home Assistant stays unreachable. It limits each visitor's requests itself and keeps short-lived copies of the data, scripts, and images, so Home Assistant sees only a few requests however many people are watching.

## Sharing the page outside your network
If you put the page behind a reverse proxy or tunnel (e.g. Cloudflare Tunnel) and only want to expose the page rather than all of Home Assistant, allow these paths:

| Path | Why |
| --- | --- |
| `/gaming_status/public` | The page itself, its icon, the Gaming Status Cards and icon scripts and the theme's font files under `/gaming_status/public/script/`, and (with gamertags hidden) Xbox, PlayStation, and Discord avatars under `/gaming_status/public/avatar/` |
| `/api/gaming_status/public.json` | The data the page loads |
| `/local/gaming_status_cache/` | Cached game artwork |
| `/api/image_proxy/` | Xbox and PlayStation gamerpics, only when **Show gamertags** is on (their image addresses include the gamertag, so otherwise the page serves them itself) |

A subdomain used as **Public page URL** must forward these paths unchanged, because the page loads its data and scripts from them.

Add any other `/local/` folders that hold images (such as `/local/gaming_status/`) you've set as overrides. Home Assistant also needs `use_x_forwarded_for` and `trusted_proxies` set under `http:` in `configuration.yaml` for proxied requests to be accepted. This also matters for the page's request limit, which counts each visitor's address: if the proxy isn't listed in `trusted_proxies`, every visitor arrives from the proxy's address and they all share one limit, so one busy visitor can lock everyone else out for a minute. If that happens, Gaming Status logs a warning naming the proxy's address.

For example, as the **Path** of a Cloudflare Tunnel public hostname, this regular expression allows all of the above, including `/local/gaming_status/`:

```text
^/(gaming_status/public|api/gaming_status/public\.json|local/gaming_status(_cache)?/|api/image_proxy/)
```

The cards script doesn't need its own entry, because the page serves it from its own address. The exception is a cards resource or **Cards script URL** outside `/local/` and `/hacsfiles/`: the page loads that from its address, so allow it too if it's on your Home Assistant. Earlier versions of Gaming Status also needed the cards resource's path (such as `/hacsfiles/Gaming-Status-Cards/` or `/local/community/Gaming-Status-Cards/`) and `/gaming_status_static/`; you can remove those entries.
