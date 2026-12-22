# Security policy

## Reporting a problem

Please report security problems privately, through GitHub: open the
[Security tab](https://github.com/adamjthompson/Gaming-Status/security)
and choose **Report a vulnerability**. Don't open a public issue, pull request,
or discussion for it.

Include what you found, how to reproduce it, and which version you used.
Reports are handled on a best-effort basis. Once a fix is released, the
advisory is published, with credit to you unless you'd rather not.

The companion projects have their own policies:
[Gaming Status Agent](https://github.com/adamjthompson/Gaming-Status-Agent/security),
[Gaming Status for Decky](https://github.com/adamjthompson/Gaming-Status-Decky/security),
[Gaming Status Cards](https://github.com/adamjthompson/Gaming-Status-Cards/security),
[Gaming Status Nintendo](https://github.com/adamjthompson/Gaming-Status-Nintendo/security),
and [Gaming Status Server](https://github.com/adamjthompson/Gaming-Status-Server/security).
If you're not sure which one a problem belongs to, report it here.

## Supported versions

Only the latest release gets fixes. Update before reporting, if you can.

## What's in scope

- **The public page:** its routes work without a Home Assistant login, so
  anything they show beyond what the documentation says, such as players who
  aren't opted in, account IDs, parental-control data, or credentials.
- **Stored credentials:** how API keys and tokens (Steam, PSN, SteamGridDB,
  Discord bots, and others) are kept, and whether they can leak through
  diagnostics, logs, sensor attributes, notifications, or events.
- **Parental controls:** ways for a player to get around limits without
  access to Home Assistant itself.
- **Data from outside:** game titles, player names, and other values from
  platform services, Discord, Gaming Status Agent, Gaming Status Server, and
  friends' shared players (their sensors and artwork), and what they can make
  the integration do.
- **Voice and AI tools:** what the integration's assistant tools reveal or
  allow.

Not in scope: problems in Home Assistant, HACS, or the platforms' own
services, and anything that needs someone who is already a Home Assistant
administrator.
