# How It Fits Together

Gaming Status is made up of five projects. Only the **Gaming Status** integration is required. The others add dashboards or new places to track games from, so you install only the ones you need.

In the chart below, the shaded boxes with a thick blue border are the Gaming Status projects. Gaming Status for Decky is part of the Agent. The boxes with a dotted outline are things you may already have, or that Gaming Status works with.

```mermaid
---
config:
  flowchart:
    nodeSpacing: 18
    rankSpacing: 40
    padding: 10
---
flowchart TD
  official["Steam, Xbox, & PlayStation"]
  discord["Discord"]
  gs["Gaming Status"]
  cards["Gaming Status Cards"]
  mqtt["MQTT broker"]
  nintendo["Gaming Status Nintendo<br/><i>Nintendo Switch / Switch 2</i>"]
  server["Gaming Status Server"]
  agent["Gaming Status Agent<br/><i>Windows or Linux PC</i>"]
  decky["Gaming Status for Decky<br/><i>Steam Deck</i>"]
  friends["Friends' Servers"]
  visitors["Public Page"]
  others["Other Platforms<br/><i>Epic, GOG, emulators, etc.</i>"]

  official --- gs
  discord --- gs
  gs --- cards
  gs --- mqtt
  mqtt --- nintendo
  mqtt -.- server
  lan(("LAN"))
  wan(("WAN"))
  mqtt ---- lan
  server -.- wan
  lan --- agent
  lan --- decky
  wan -.- agent
  wan -.- decky
  agent --- others
  decky --- others
  friends -.- server
  visitors -.- server

  classDef project stroke:#5c6bc0,stroke-width:3px
  classDef other fill:transparent,stroke:#9e9e9e,stroke-dasharray:3 3
  class agent,decky,nintendo,server,gs,cards project
  class discord,official,friends,visitors,mqtt,lan,wan,others other
```

Everything meets at Gaming Status in the middle, which passes it on to your dashboards. Dashed lines go through Gaming Status Server, which is optional. Without it, the Agent and Decky report straight to your MQTT broker, so they work only on your home network (LAN). With it, they can report from anywhere over the internet (WAN).

## The projects

| Project | What it does | Where it runs | Do I need it? |
| --- | --- | --- | --- |
| [Gaming Status](../index.md) | Combines every source into one sensor per player, with playtime, notifications, artwork, achievements, and parental controls. | Home Assistant (integration) | **Yes** |
| [Gaming Status Cards](https://adamjthompson.github.io/Gaming-Status-Cards/) | Dashboard cards for Gaming Status, also used by the public page. | Home Assistant (dashboard) | Recommended |
| [Gaming Status Agent](https://adamjthompson.github.io/Gaming-Status-Agent/) | Detects PC games from launchers Home Assistant can't see, such as Epic, Battle.net, and Ubisoft. On a Steam Deck, it's a plugin called [Gaming Status for Decky](https://adamjthompson.github.io/Gaming-Status-Agent/steam-deck/). | Windows or Linux PC, or Steam Deck | To track PC games beyond Steam and Xbox, or a Steam Deck |
| [Gaming Status Nintendo](https://adamjthompson.github.io/Gaming-Status-Nintendo/) | Reads Nintendo Switch friend presence. See [Nintendo Switch Tracking](../setup/nintendo-tracking.md). | Home Assistant (app) | To track a Nintendo Switch |
| [Gaming Status Server](https://adamjthompson.github.io/Gaming-Status-Server/) | Lets the Agent and Decky report from anywhere, serves the [public page](../configuration/public-page.md) without exposing Home Assistant, and [shares players with friends](../configuration/sharing-with-friends.md). | Home Assistant (app) | To report over the internet, or to share with friends |

The Agent, Decky, Nintendo, and Server all report through an MQTT broker, such as the Mosquitto broker app. If you use any of them, see [Prerequisites](prerequisites.md).

Each name links to that project's documentation, which has a link to its repository.
