# valorant-chat-bot

Posts pixel-art animations and player stats into Valorant match chat when someone types a command such as `;banner GLHF` or `;skull`.

Windows only.

## How it works

- The desktop app starts the Riot Client through a local XMPP proxy. Valorant's chat connection goes through that proxy, which lets the bot post into match chat (all, team or party).
- A Python process watches chat through the Riot Client's local API and answers commands.
- Each animation is a single chat message that is edited in place. Frames are drawn with `█ ▓ ▒ ░`, the only characters that are the same width in Valorant's chat font.
- Stats come from the [HenrikDev API](https://docs.henrikdev.xyz) using your own API key.

If Riot or Valorant was already open when you start the app, the app asks you to restart it, because the game's chat has to connect through the proxy.

## Download

Get `valorant-chat.exe` from the [latest release](https://github.com/sigil-star/valorant-chat-bot/releases/latest). It's one file with nothing to install; the bot is built in. Settings and logs are kept in `%APPDATA%\com.valorantchat.config`.

## Building from source

Requires Python 3.11+, Node.js 18+ and Rust.

```powershell
py -3 -m pip install -r requirements.txt pyinstaller
py -3 scripts/build_bot.py

cd desktop
npm install
npm run tauri build -- --no-bundle --features bundled
```

The exe is `desktop/src-tauri/target/release/led-desk.exe`.

For development, copy `config.example.toml` to `config.toml` in the repo root and run `npm run tauri dev` in `desktop/`. Without `--features bundled` the app uses the repo's Python code and `config.toml` directly.

## Usage

1. Open the app and click **launch**. It starts the Riot Client and Valorant through the proxy, then attaches the bot.
2. Join a match and type `;help` in chat.
3. Open **settings** in the app to choose the chat, who can use commands, loops and cooldown. Turn off **send to chat** to only log commands without posting.

For stats commands, paste a HenrikDev key in settings. Keys are free at https://api.henrikdev.xyz/dashboard/. The key is stored only in your local `config.toml`, which is git-ignored.

When the app opens, it starts Riot through the proxy if Riot is closed or was opened some other way. It never does this while a Riot game is running. Turn it off with **start riot with app** in settings.

## Commands

| Group | Commands |
| --- | --- |
| banner | `;banner <text>` scrolls text right to left |
| callouts | `;gg` `;ez` `;nt` `;wp` `;ty` `;ace` `;count` `;wave` `;flip` |
| art | `;skull` `;heart` `;crown` `;fire` `;cat` `;bunny` `;ghost` `;frog` `;jett` `;star` `;spike` `;xhair` `;matrix` `;rocket` `;trophy` `;thumbs` `;smile` `;eyes` `;bolt` `;rip` `;radar` `;hp` `;clutch` |
| games | `;dice` `;coin` `;8ball` |
| one-line | `;hi` `;hug` `;kiss` `;hearts` `;nya` `;dance` `;party` `;shrug` `;cry` `;rage` `;sleep` `;pew` `;table` `;fish` `;rose` `;mouse` `;shark` `;crab` `;worm` `;spider` `;monkey` `;pig` `;robot` `;vibe` `;rock` `;punch` `;sword` `;coffee` |
| text | `;sparkle` `;loading` `;type` |
| stats | `;rank` `;last` `;form` `;agents` `;roster` |

Most art and one-line commands take an optional caption, e.g. `;skull GG` or `;hug jett`. Stats commands answer for whoever typed them, or for `Name#TAG` if given. Any command can be turned off in the app.

## Configuration

`config.toml` (see `config.example.toml`), edited by the app's settings:

| Key | Meaning |
| --- | --- |
| `[bot] target_chat` | `all`, `team` or `party` |
| `[bot] allow_triggers_from` | `anyone`, `team` or `self` |
| `[live] dry_run` | `true` logs instead of sending |
| `[commands] banner_speed` | `slow`, `normal`, `fast` |
| `[commands] loops` | times each animation plays, 1-5 (banners always play once) |
| `[commands] cooldown_user` | seconds between commands per player |
| `[commands] disabled` | list of command names to ignore |
| `[henrik] api_key`, `region` | HenrikDev key and default region |

## Command line

```powershell
py -3 -m banner_bot proxy --launch    # start Riot through the proxy
py -3 -m banner_bot live              # run the bot
py -3 -m banner_bot demo "GLHF <3"    # preview a banner in the terminal
py -3 scripts/preview_art.py skull -a # print every frame of an animation
```

## Troubleshooting

- **"Chat service unavailable" in Riot, or the app says your network blocks its chat address:** the proxy uses the hostname `deceive-localhost.molenzwiebel.xyz`, which points to your own PC. Some routers and DNS filters block it. Click **fix** in the app (Windows asks for admin), or add this line to `C:\Windows\System32\drivers\etc\hosts` yourself, then restart Riot from the app:

  ```
  127.0.0.1 deceive-localhost.molenzwiebel.xyz
  ```

- **"riot client was opened outside the app":** Riot has to be started by the app so its chat goes through the proxy. Click **restart riot client**.

## Notes

- Riot drops chat updates that arrive too fast, so animations are capped at 40 edits and banners at 16. Commands play one at a time; one typed during an animation waits its turn and makes the current one skip to its last frame.
- Automating chat may break Riot's terms of service. Use at your own risk.

## Credits

- Made by [dsk.wtf](https://dsk.wtf).
- Background chibi Jett art by [kuro_momo3](https://x.com/kuro_momo3).
- The proxy approach and its localhost certificate come from [Deceive](https://github.com/molenzwiebel/Deceive) by molenzwiebel.
- Stats from the [HenrikDev Valorant API](https://github.com/Henrik-3/unofficial-valorant-api).
- Thanks to [kylr72398123](https://github.com/kylr72398123) for fixing Riot Client installs on other drives and the crash before chat connects, for the hosts-file fix above, and for starting Riot with the app.
