"""Command line entry point. Run with --help for subcommands."""

from __future__ import annotations

import argparse
import asyncio
import json
import sys
from pathlib import Path

from .animator import join_frame
from .bot import BannerBot
from .config_loader import load_hub_config
from .demo import run_demo
from .explore import print_ideas
from .font import render_banner
from .hub import LiveHub, print_roster_table
from .smacktalk import SmackTalker


def build_parser() -> argparse.ArgumentParser:
    p = argparse.ArgumentParser(
        prog="banner_bot",
        description="Valorant local-API playground: banners, chat log, roster, smack-talk",
    )
    sub = p.add_subparsers(dest="cmd")

    sub.add_parser("tui", help="Interactive TUI: launch Valorant via local XMPP proxy")

    px = sub.add_parser("proxy", help="Run local XMPP proxy (optionally launch Valorant)")
    px.add_argument("--launch", action="store_true", help="Restart Riot Client + launch Valorant via proxy")

    d = sub.add_parser("demo", help="Terminal LED preview (no game)")
    d.add_argument("text", nargs="?", default="GLHF <3")
    d.add_argument("--viewport", type=int, default=28)
    d.add_argument("--fps", type=float, default=12)
    d.add_argument("--loops", type=int, default=3)
    d.add_argument("--once", action="store_true")

    r = sub.add_parser("render", help="Print a static banner and exit")
    r.add_argument("text", nargs="?", default="GLHF <3")
    r.add_argument("--fill", default="█")
    r.add_argument("--empty", default="░")

    live = sub.add_parser(
        "live",
        help="Hub: chat log + ;banner (+ optional smack). Needs Riot Client.",
    )
    live.add_argument("--config", default="config.toml")
    live.add_argument("--send", action="store_true", help="Actually POST chat")
    live.add_argument("--mode", choices=["static", "scroll-spam", "scroll-edit"], default=None)
    live.add_argument("--trigger", metavar="TEXT", help="Fire one banner now")
    live.add_argument("--no-log", action="store_true")
    live.add_argument("--smack", action="store_true", help="Enable smack-talk (still dry-run unless --send)")

    lg = sub.add_parser("log", help="Only log chat to logs/*.txt + *.jsonl")
    lg.add_argument("--config", default="config.toml")
    lg.add_argument("--dir", default="logs")

    roster = sub.add_parser("roster", help="Live match roster + ranks (read-only)")
    roster.add_argument("--json", action="store_true")

    mmr = sub.add_parser("mmr", help="Your competitive rank / RR (read-only)")
    mmr.add_argument("--json", action="store_true")

    friends = sub.add_parser("friends", help="Online friends / presence dump")
    friends.add_argument("--json", action="store_true")

    roast = sub.add_parser("roast", help="Generate a smack line (no send)")
    roast.add_argument("line", nargs="?", default="ez mid diff")
    roast.add_argument("--llm", action="store_true")
    roast.add_argument("--name", default="enemy")

    henrik = sub.add_parser("henrik", help="Lookup stats via HenrikDev (Name#TAG)")
    henrik.add_argument("riot_id", help="Player Riot ID, e.g. TenZ#SEN")
    henrik.add_argument("--region", default=None)
    henrik.add_argument("--config", default="config.toml")
    henrik.add_argument("--json", action="store_true")

    sub.add_parser("ideas", help="What else the local/remote APIs can power")
    sub.add_parser("commands", help="List chat commands as JSON (used by the desktop app)")

    return p


def _load_live_hub(args: argparse.Namespace) -> LiveHub:
    hub_cfg = load_hub_config(args.config)
    if getattr(args, "send", False):
        hub_cfg.bot.live_enabled = True
        hub_cfg.bot.dry_run = False
        hub_cfg.smack.dry_run = False
    if getattr(args, "mode", None):
        hub_cfg.bot.animation_mode = args.mode
    if getattr(args, "no_log", False):
        hub_cfg.log_enabled = False
    if getattr(args, "smack", False):
        hub_cfg.smack.enabled = True
    # live command implies we want the hub; enable local connection flag
    hub_cfg.bot.live_enabled = True
    return LiveHub(hub_cfg)


def main(argv: list[str] | None = None) -> int:
    args = build_parser().parse_args(argv)

    if not args.cmd or args.cmd == "tui":
        from .tui import run_tui

        run_tui()
        return 0

    if args.cmd == "proxy":
        from pathlib import Path

        from .xmpp_proxy import (
            RiotXmppProxy,
            launch_valorant_with_proxy,
            replace_previous_proxy,
            riot_client_running,
        )

        launch = getattr(args, "launch", False)

        async def _run_proxy() -> None:
            if launch:
                await asyncio.to_thread(replace_previous_proxy, Path("logs") / "proxy.pid")
            proxy = RiotXmppProxy(on_log=lambda m: print(f"[proxy] {m}", flush=True))
            st = await proxy.start()
            try:
                if not launch:
                    await asyncio.Event().wait()
                    return
                await asyncio.to_thread(launch_valorant_with_proxy, st.config_port)
                print(
                    f"[proxy] launched Valorant with --client-config-url=http://127.0.0.1:{st.config_port}",
                    flush=True,
                )
                # Riot only uses this proxy for the session we launched: once it
                # closes, stop too, so a Riot opened some other way isn't mistaken
                # for one going through us.
                await asyncio.sleep(30)
                gone = 0
                while gone < 3:
                    await asyncio.sleep(5)
                    gone = 0 if await asyncio.to_thread(riot_client_running) else gone + 1
                print("[proxy] Riot Client closed; stopping", flush=True)
            finally:
                await proxy.stop()

        try:
            asyncio.run(_run_proxy())
        except KeyboardInterrupt:
            pass
        except Exception as exc:
            import traceback

            traceback.print_exc()
            # the app shows this last line as the reason
            print(f"proxy stopped: {exc}", file=sys.stderr, flush=True)
            return 1
        return 0

    if args.cmd == "demo":
        run_demo(
            args.text,
            viewport=args.viewport,
            fps=args.fps,
            loops=args.loops,
            once=args.once,
        )
        return 0

    if args.cmd == "render":
        print(join_frame(render_banner(args.text, fill=args.fill, empty=args.empty)))
        return 0

    if args.cmd == "commands":
        import json

        from .effects import catalog

        print(json.dumps(catalog()))
        return 0

    if args.cmd == "ideas":
        print_ideas()
        return 0

    if args.cmd == "roast":
        talker = SmackTalker()
        talker.config.enabled = True
        talker.config.use_llm = bool(args.llm)
        print(talker.generate(args.line, args.name))
        return 0

    if args.cmd == "henrik":
        from .henrik import HenrikClient, parse_riot_id

        hub_cfg = load_hub_config(args.config)
        parsed = parse_riot_id(args.riot_id)
        if not parsed:
            print("Need Name#TAG (example: TenZ#SEN)")
            return 2
        name, tag = parsed
        try:
            client = HenrikClient.from_env(
                env_var=hub_cfg.henrik_env,
                region=args.region or hub_cfg.henrik_region,
                key=hub_cfg.henrik_api_key or None,
            )
            summary = client.summarize_mmr(name, tag)
        except RuntimeError as exc:
            msg = str(exc)
            print(f"[henrik] {msg}")
            if "key missing" in msg.lower():
                print("Get a free key: https://api.henrikdev.xyz/dashboard/")
            elif "404" in msg:
                print("Tip: check Name#TAG spelling and --region (na/eu/ap/kr/br/latam)")
            return 1
        except Exception as exc:
            print(f"[henrik] {exc}")
            return 1
        if args.json:
            print(json.dumps(summary, indent=2, default=str))
        else:
            print(summary["display"])
            if summary.get("peak"):
                print(f"peak: {summary['peak']} ({summary.get('peak_season')})")
        return 0

    if args.cmd == "live":
        hub = _load_live_hub(args)
        if args.trigger:
            bot = BannerBot(hub.config.bot)
            if hub.config.bot.dry_run and not args.send:
                print("[live] trigger dry-run")
                asyncio.run(bot.handle_text(args.trigger, None, None))
                return 0
            from .riot_client import LocalRiotClient, read_lockfile

            auth = read_lockfile()
            client = LocalRiotClient(auth)
            cid = client.resolve_cid(hub.config.bot.target_chat)
            asyncio.run(bot.handle_text(args.trigger, client, cid))
            return 0
        try:
            asyncio.run(hub.run())
        except FileNotFoundError as exc:
            print(f"[live] {exc}")
            return 1
        except KeyboardInterrupt:
            print("\n[live] stopped")
        return 0

    if args.cmd == "log":
        hub_cfg = load_hub_config(args.config)
        hub_cfg.bot.live_enabled = True
        hub_cfg.log_enabled = True
        hub_cfg.log_dir = Path(args.dir)
        hub_cfg.banner_enabled = False
        hub_cfg.smack.enabled = False
        try:
            asyncio.run(LiveHub(hub_cfg).run())
        except FileNotFoundError as exc:
            print(f"[log] {exc}")
            return 1
        except KeyboardInterrupt:
            print("\n[log] stopped")
        return 0

    # Commands that need the remote API (still no Valorant launch from us)
    if args.cmd in {"roster", "mmr", "friends"}:
        try:
            from .remote_api import ValorantAPI

            api = ValorantAPI()
            api.bootstrap()
        except FileNotFoundError as exc:
            print(exc)
            print("Start Riot Client yourself first — we won't launch Valorant.")
            return 1
        except Exception as exc:
            print(f"[api] bootstrap failed: {exc}")
            return 1

        if args.cmd == "mmr":
            summary = api.competitive_summary()
            if args.json:
                print(json.dumps(summary, indent=2, default=str))
            else:
                print(f"You: {summary['rank']}")
                upd = summary.get("latest_update") or {}
                if upd:
                    print(
                        f"Last update: {upd.get('RankedRatingEarned')} RR "
                        f"(match {upd.get('MatchID')})"
                    )
            return 0

        if args.cmd == "roster":
            roster = api.match_roster()
            if args.json:
                print(json.dumps(roster, indent=2, default=str))
            else:
                print_roster_table(roster)
            return 0

        if args.cmd == "friends":
            presences = api.get_presences()
            rows = []
            for p in presences:
                priv = api.decode_presence_private(p) or {}
                rows.append(
                    {
                        "name": f"{p.get('game_name')}#{p.get('game_tag')}",
                        "product": p.get("product"),
                        "state": p.get("state"),
                        "sessionLoopState": priv.get("sessionLoopState"),
                        "partyOwnerMatchScoreAllyTeam": priv.get("partyOwnerMatchScoreAllyTeam"),
                        "partyOwnerMatchScoreEnemyTeam": priv.get("partyOwnerMatchScoreEnemyTeam"),
                        "queueId": priv.get("queueId"),
                        "accountLevel": priv.get("accountLevel"),
                    }
                )
            if args.json:
                print(json.dumps(rows, indent=2, default=str))
            else:
                print(f"{'Name':<28} {'State':<8} {'Loop':<14} {'Queue':<12} {'Score'}")
                print("-" * 80)
                for row in rows:
                    score = ""
                    if row.get("partyOwnerMatchScoreAllyTeam") is not None:
                        score = f"{row.get('partyOwnerMatchScoreAllyTeam')}-{row.get('partyOwnerMatchScoreEnemyTeam')}"
                    print(
                        f"{str(row.get('name') or '?'):<28} "
                        f"{str(row.get('state') or '?'):<8} "
                        f"{str(row.get('sessionLoopState') or '?'):<14} "
                        f"{str(row.get('queueId') or '?'):<12} "
                        f"{score}"
                    )
            return 0

    return 1


if __name__ == "__main__":
    raise SystemExit(main())