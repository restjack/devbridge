"""`gamebridge` - drive a running Minecraft instance from outside.

    gamebridge --devbridge $PORT ping             handshake: which game, which protocol
    gamebridge --devbridge $PORT --player @s cmd "time set noon"
    gamebridge --devbridge $PORT shot museum      screenshot, written before the reply
    gamebridge --devbridge $PORT log --level ERROR   has anything thrown
    gamebridge launch --instance DIR --port $PORT --world NAME --wait

**Options go before the subcommand.** `--devbridge`, `--player` and `--timeout` belong to the tool
rather than to the verb, so `cmd "..." --player @s` is an "unrecognized arguments" error and
`--player @s cmd "..."` is right.

Two transports, same verbs. RCON reaches a dedicated server and is the default; its settings come
from the server's own `server.properties`, found by walking up from the working directory. The
devbridge mod runs inside the game and is the only way to reach a SINGLEPLAYER world, take a
screenshot, or drive a GUI.

Claim a port per project rather than copying one: there is no default anywhere, and two projects on
one socket is how a verifier reports a clean pass about the wrong world.

Full guide: https://github.com/Flatts3000/devbridge/blob/main/docs/onboarding.md
"""

from __future__ import annotations

import argparse
import json
import os
import shlex
import subprocess
import sys
import time
from pathlib import Path

from .devbridge import PROTOCOL_VERSION, DevBridge, DevBridgeError
from . import sessions
from .rcon import Rcon, RconError


def emit(args, payload: dict, human: str | None = None) -> None:
    """One line of output, in whichever shape the caller asked for.

    Every command routes through here so `--json` means the same thing everywhere rather than being
    a per-command afterthought. The human line stays the default because a person running this by
    hand should not have to read JSON to find out a screenshot landed.
    """
    if getattr(args, "json", False):
        print(json.dumps(payload))
    elif human is not None:
        print(human)


def _version() -> str:
    """The version of the code that is actually running.

    Read from pyproject.toml rather than a constant, so it cannot drift from the packaging - which is
    the same failure the protocol check exists to prevent, one layer up.

    **The checkout is asked first, and that is not a detail.** Under an editable install the metadata
    is a snapshot from install time while the code is live from the source tree, so the two disagree
    the moment the version is bumped: this repo's own metadata said 0.3.0 while running 0.4.0 code.
    Reporting the stale number made `launch`'s jar check warn that a correctly matched pair was
    mismatched, which is the false alarm that check is supposed to avoid, aimed squarely at the
    people who develop this. Installed metadata remains the answer for an ordinary install, where
    there is no checkout to ask.
    """
    here = Path(__file__).resolve().parent.parent / "pyproject.toml"
    try:
        import tomllib
        with here.open("rb") as handle:
            found = tomllib.load(handle)["project"]
        if found["name"] == "gamebridge":
            return str(found["version"])
    except Exception:
        pass
    try:
        from importlib.metadata import version
        return version("gamebridge")
    except Exception:
        return "unknown (not installed)"


def find_properties(start: Path | None = None) -> Path | None:
    """The nearest `server.properties`, looked for in the usual dev-run places."""
    here = (start or Path.cwd()).resolve()
    for directory in [here, *here.parents]:
        for candidate in (directory / "server.properties",
                          directory / "run" / "server.properties"):
            if candidate.is_file():
                return candidate
    return None


def read_properties(path: Path) -> dict[str, str]:
    values: dict[str, str] = {}
    for line in path.read_text(encoding="utf-8", errors="replace").splitlines():
        line = line.strip()
        if line and not line.startswith("#") and "=" in line:
            key, _, value = line.partition("=")
            values[key.strip()] = value.strip()
    return values


def connect(args):
    """Whichever transport was asked for. Both answer `command` and `script` identically.

    devbridge is chosen explicitly rather than sniffed. Guessing would mean trying a port, failing,
    and trying another, which turns "the game is not running" into a confusing multi-second stall.
    """
    if args.devbridge is not None:
        # The default host differs by transport on purpose: see the note in devbridge.py about
        # loopback resolving to ::1.
        host = args.host if args.host != "127.0.0.1" else "localhost"
        return DevBridge(host=host, port=args.devbridge, timeout=args.timeout)

    host, port, password = args.host, args.port, args.password

    if password is None or port is None:
        path = Path(args.properties) if args.properties else find_properties()
        if path is None:
            sys.exit("no server.properties found; pass --password and --port, or --properties")
        props = read_properties(path)
        if props.get("enable-rcon", "false").lower() != "true":
            sys.exit(f"RCON is disabled in {path}. Set enable-rcon=true and a rcon.password, "
                     f"then restart the server.")
        port = port or int(props.get("rcon.port", 25575))
        password = password if password is not None else props.get("rcon.password", "")
        if not password:
            sys.exit(f"rcon.password is empty in {path}. A blank password is refused by the server.")

    return Rcon(host=host, port=port, password=password, timeout=args.timeout)


def cmd_wait(args) -> int:
    """Block until the server answers, because a freshly started one takes a while to be ready.

    Worth having as its own verb: without it every script that starts a server races it, and the
    failure is an obscure connection-refused rather than "not up yet".
    """
    deadline = time.monotonic() + args.for_seconds
    last: Exception | None = None
    while time.monotonic() < deadline:
        try:
            with connect(args) as rcon:
                rcon.command("list")
            emit(args, {"up": True}, "server is up")
            return 0
        except (OSError, RconError, DevBridgeError, SystemExit) as exc:
            # DevBridgeError is a SIBLING of RconError - both extend RuntimeError - so catching
            # RconError alone missed it. That was harmless while the socket was closed until a
            # world existed: `wait` got ConnectionRefusedError, an OSError, and retried. Now the
            # mod answers at the title screen and replies "no world is loaded", which surfaces as
            # DevBridgeError and escaped this loop on the first pass - turning a readiness wait
            # into an immediate failure, which is the one thing `wait` exists to prevent.
            last = exc if not isinstance(exc, SystemExit) else last
            time.sleep(2.0)
    print(f"server did not become ready within {args.for_seconds:g}s ({last})", file=sys.stderr)
    return 1


def cmd_run(args) -> int:
    """Run one command. Over devbridge it also says whether the command worked."""
    with connect(args) as rcon:
        if hasattr(rcon, "run"):
            reply = rcon.run(args.command, args.player if args.player else None)
        else:
            # RCON genuinely cannot answer this: the protocol returns the printed text and nothing
            # else. Absent fields rather than invented ones.
            reply = {"output": rcon.command(args.command)}
    emit(args, reply, reply.get("output") or None)
    return report_command_outcome(args, reply)


def report_command_outcome(args, reply: dict) -> int:
    """Say when a command did not work, and exit non-zero only if asked to.

    **Exit code stays 0 by default on purpose.** Plenty of commands report failure as an ordinary
    outcome - `kill @e[type=cow]` with no cows around - and a script that has been running fine would
    start dying on those. So the default surfaces it on stderr, where a person sees it and a pipeline
    does not eat it, and `--strict` is there for an unattended run that wants the gate. That is the
    same call `click` makes: report the observation, let the caller decide it is a verdict.
    """
    if "executed" not in reply:
        return 0
    if not reply["executed"]:
        note = ("the command did not run at all - it failed to parse, or threw. Its message is in "
                "the output above")
    elif not reply.get("success"):
        note = "the command ran and reported failure"
    else:
        return 0
    print(f"warning: {note}", file=sys.stderr)
    return 1 if getattr(args, "strict", False) else 0


def cmd_script(args) -> int:
    """Run a file of commands, saying which of them worked.

    **A script is a sequence, which is what makes a silent failure worse here than in `cmd`.** Every
    line after a failed one runs against a world that is not in the state it assumes, so one broken
    line becomes a scene that is wrong in a way the output does not show: forty lines printed, exit
    0, nothing marked. `cmd` is usually watched by a person; `script` is what an unattended run uses.

    `--strict` stops at the first line that did not succeed, for the same reason. It is off by
    default, matching `cmd --strict`, because reporting failure is an ordinary outcome for plenty of
    commands and a run that passes today should not start dying on them.

    Over RCON the outcome fields are absent and this behaves as it always did.
    """
    lines = Path(args.file).read_text(encoding="utf-8").splitlines()
    # Blanks and comments filtered up front, so "lines after it were not run" counts commands rather
    # than file lines. Counting the file's lines made a three-command tail read as four.
    commands = [line for line in (raw.strip() for raw in lines)
                if line and not line.startswith("#")]
    player = args.player if args.player else None
    ran: list[dict] = []
    stopped = None

    with connect(args) as rcon:
        if hasattr(rcon, "run"):
            for line in commands:
                reply = rcon.run(line, player)
                ran.append({"command": line, "output": reply.get("output", ""),
                            "executed": reply.get("executed"), "success": reply.get("success"),
                            "result": reply.get("result")})
                if not reply.get("success") and getattr(args, "strict", False):
                    stopped = line
                    break
        else:
            # RCON's script takes no player: that transport reaches a dedicated server, where the
            # console is the only source there is. Passing one would be a TypeError, which is what
            # the old `hasattr(rcon, "hud")` guard was quietly preventing.
            pairs = rcon.script(lines)
            ran = [{"command": c, "output": o} for c, o in pairs]

    failed = [entry for entry in ran if entry.get("success") is False]

    if getattr(args, "json", False):
        emit(args, {"ran": ran, "failed": len(failed), "stopped": stopped})
    else:
        for entry in ran:
            mark = "" if entry.get("success") is not False else (
                "  <-- did not run" if entry.get("executed") is False else "  <-- failed")
            print(f"> {entry['command']}{mark}")
            for line in entry["output"].splitlines():
                print(f"  {line}")
        if failed:
            print(f"{len(failed)} of {len(ran)} lines did not succeed", file=sys.stderr)
        if stopped:
            print(f"stopped at {stopped!r}; {len(commands) - len(ran)} commands after it were "
                  f"not run", file=sys.stderr)
    return 1 if (failed and getattr(args, "strict", False)) else 0


def cmd_shot(args) -> int:
    """Take a screenshot. devbridge only, and it says so rather than hanging."""
    if args.devbridge is None:
        sys.exit("screenshots need --devbridge: RCON talks to a server, and a server has no client")
    with connect(args) as bridge:
        reply = bridge.screenshot(args.name, args.width, args.height)
    if reply.get("guiRelayout"):
        # To stderr in both modes: it does not belong in a path a script is reading, and a --json
        # caller that only checks `path` should still be told rather than left to notice the field.
        was, now = reply["screenBefore"], reply["screenAtCapture"]
        print(f"warning: the resize re-laid-out the open GUI, {was['width']}x{was['height']} -> "
              f"{now['width']}x{now['height']}. Anything measured off this image is in a layout "
              f"that no longer exists. Use `screen` for widget bounds in the live one.",
              file=sys.stderr)
    emit(args, reply, reply.get("path") or reply.get("message", "screenshot taken"))
    return 0


def cmd_hud(args) -> int:
    """Show or hide the HUD. Its own verb because grab captures the frame already drawn."""
    if args.devbridge is None:
        sys.exit("--devbridge required: the HUD is a client thing and RCON talks to a server")
    with connect(args) as bridge:
        reply = bridge.hud(args.state == "on")
    emit(args, reply, f"hud {args.state}")
    return 0


def cmd_input(args) -> int:
    """Hand the mouse back, or take it again.

    The mod takes it on world load so a stray alt-tab cannot turn the camera between the command
    that framed a shot and the shot itself.
    """
    if args.devbridge is None:
        sys.exit("--devbridge required: the mouse is a client thing and RCON talks to a server")
    with connect(args) as bridge:
        reply = bridge.input(args.state == "on")
    emit(args, reply, f"input {args.state}")
    return 0


def cmd_pause(args) -> int:
    """Restore pausing on lost focus, or turn it off again.

    The mod turns it off on world load. That is what lets an unfocused client answer at all: a
    paused singleplayer world stops ticking, so a queued command waits for somebody to click back in.
    """
    if args.devbridge is None:
        sys.exit("--devbridge required: pausing is a client thing and RCON talks to a server")
    with connect(args) as bridge:
        reply = bridge.pause(args.state == "on")
    emit(args, reply, f"pause-on-lost-focus {args.state}")
    return 0


def cmd_screen(args) -> int:
    """What GUI is open, or open the inventory / close what is open."""
    if args.devbridge is None:
        sys.exit("--devbridge required: screens are a client thing and RCON talks to a server")
    with connect(args) as bridge:
        reply = bridge.screen({"open": True, "close": False}.get(args.state),
                              filter=args.filter, slots=args.slots)
    if getattr(args, "json", False):
        emit(args, reply)
    else:
        for key in ("screen", "title", "width", "height"):
            if key in reply:
                print(f"{key}: {reply[key]}")
        print_widgets(reply)
        for slot in reply.get("slots") or []:
            if slot.get("item") or args.filter is None:
                print(f"slot {slot['index']:3} at {slot['x']},{slot['y']}"
                      f"{'' if slot.get('active') else ' (inactive)'}: "
                      f"{slot.get('item') or 'empty'} x{slot.get('count', 0)}"
                      f"  [{slot.get('container')} {slot.get('containerSlot')}]")
        if "carried" in reply:
            c = reply["carried"]
            print(f"carried: {c.get('item') or 'nothing'} x{c.get('count', 0)}")
    return 0


def print_widgets(reply: dict) -> None:
    """The widget table, which is the part a caller acts on.

    Only widgets that can be clicked are worth tabulating, so entries with no bounds are counted
    rather than listed: they are layout wrappers and invisible holders, and printing forty of them
    buries the three buttons.
    """
    widgets = reply.get("widgets")
    if widgets is None:
        # Only the reporting path lists widgets. `screen open` and `screen close` answer with what
        # they did, and saying the mod is old there would be a lie about a reply that never carried
        # widgets. The width is what distinguishes the two replies.
        if reply.get("screen") and "width" in reply:
            print("widgets: not reported by this mod build (it predates widget listing)")
        return
    placed = [w for w in widgets if w.get("width")]
    if not placed:
        if widgets:
            print(f"widgets: {len(widgets)} present, none reporting bounds "
                  f"(a screen that draws without widgets)")
        elif reply.get("screen"):
            print("widgets: none")
        return

    print(f"widgets: {len(placed)} placed"
          + (f", {len(widgets) - len(placed)} without bounds" if len(widgets) > len(placed) else "")
          + ("" if reply.get("widgetsComplete", True) else ", LIST TRUNCATED"))
    print(f"  {'click':>11}  {'size':>9}  {'state':<8}  what")
    for w in placed:
        state = "".join((
            "" if w.get("active", True) else "off ",
            "hidden " if not w.get("visible", True) else "",
            "focus " if w.get("focused") else "",
        )).strip() or "-"
        text = w.get("text") or ""
        label = f"{text!r} ({w['type']})" if text else w["type"]
        print(f"  {w['centerX']:>5},{w['centerY']:<5}  {w['width']:>4}x{w['height']:<4}  "
              f"{state:<8}  {'  ' * w.get('depth', 0)}{label}")


def cmd_look(args) -> int:
    """Where the camera is and what the crosshair is on."""
    if args.devbridge is None:
        sys.exit("--devbridge required: a server has no camera. For position, rotation, velocity "
                 "and on-ground, use: cmd \"data get entity <player>\"")
    with connect(args) as bridge:
        reply = bridge.look()
    if getattr(args, "json", False):
        emit(args, reply)
        return 0

    camera = reply.get("camera")
    if camera is None:
        print("camera: not initialised yet (no frame has been drawn)")
    else:
        x, y, z = camera["pos"]
        print(f"camera: {x} {y} {z}  yaw {camera['yaw']} pitch {camera['pitch']} "
              f"fov {camera['fov']}" + (" (detached)" if camera["detached"] else ""))

    hit = reply.get("hit")
    if hit is None:
        print("hit: nothing picked yet")
        return 0
    # Absent only if the camera was uninitialised, which the reply reported above rather than
    # guessing at. Saying "at None blocks" would read as a bug in the distance.
    away = f" at {hit['distance']} blocks" if "distance" in hit else ""
    if hit["type"] == "block":
        px, py, pz = hit["pos"]
        print(f"hit: block {px} {py} {pz} face {hit['face']}{away}")
        if "block" in hit:
            print(f"     {hit['block']}")
    elif hit["type"] == "entity":
        print(f"hit: entity {hit['entity']} {hit['name']!r}{away}")
    else:
        print(f"hit: nothing in reach (ray ended{away or ' at its limit'})")
    return 0


def cmd_cursor(args) -> int:
    """Move the pointer. Coordinates are GUI-scaled: see `screen` for the space they live in."""
    if args.devbridge is None:
        sys.exit("--devbridge required: the pointer is a client thing")
    with connect(args) as bridge:
        reply = bridge.cursor(args.x, args.y)
    emit(args, reply,
         f"cursor {reply['x']},{reply['y']} (raw {reply['rawX']:.0f},{reply['rawY']:.0f})")
    return 0


def find_widget(bridge, text: str) -> dict:
    """The one widget whose label matches, or an exit explaining which it could have been.

    Exact match wins outright, so a screen carrying both `Save` and `Save and Quit` is still
    addressable by the shorter name. Otherwise the substring must be unique: clicking an arbitrary
    one of several matches is how a script silently does the wrong thing for a week.
    """
    reply = bridge.screen()
    if "widgets" not in reply:
        sys.exit("--text needs a mod build that lists widgets; this one does not report them. "
                 "Rebuild and reinstall the jar, or pass coordinates")
    if not reply.get("screen"):
        sys.exit("no screen is open, so there is nothing to click")

    wanted = text.casefold()
    placed = [w for w in reply["widgets"] if w.get("width") and (w.get("text") or "")]
    exact = [w for w in placed if w["text"].casefold() == wanted]
    hits = exact or [w for w in placed if wanted in w["text"].casefold()]

    if not hits:
        known = ", ".join(sorted({repr(w["text"]) for w in placed})) or "none"
        truncated = "" if reply.get("widgetsComplete", True) else " (and the list was truncated)"
        sys.exit(f"no widget labelled {text!r} on {reply['screen'].split('.')[-1]}{truncated}. "
                 f"Labelled and clickable: {known}")
    if len(hits) > 1:
        names = ", ".join(repr(w["text"]) for w in hits)
        sys.exit(f"{text!r} matches {len(hits)} widgets: {names}. Use a longer substring or "
                 f"coordinates")
    return hits[0]


def cmd_use(args) -> int:
    """Right-click: use what is held. Non-zero if nothing opened and one was expected."""
    if args.devbridge is None:
        sys.exit("--devbridge required: using an item is a client thing")

    with connect(args) as bridge:
        reply = bridge.use(offhand=args.offhand, target=args.target, wait_ms=args.wait_ms)

    held = reply.get("heldName") or reply.get("held") or "nothing"
    opened = reply.get("screen")
    where = f", screen -> {opened.split('.')[-1]}" if opened else ""
    emit(args, reply, f"used {held} against {reply.get('against')}"
                      f" ({reply.get('result')}){where}")
    # NON-ZERO ONLY WHEN A SCREEN WAS ASKED FOR AND DID NOT APPEAR, which is the whole point of
    # --expect-screen. Without it this stays 0 like `click` does: plenty of legitimate uses open
    # nothing at all, and a verb that failed on those would be useless for anything but books.
    if args.expect_screen and not reply.get("openedScreen"):
        print(f"expected a screen and none opened (held: {held})", file=sys.stderr)
        return 1
    return 0


def cmd_key(args) -> int:
    """Press a key. Reports what the key is bound to; --expect-bound asserts there is something."""
    if args.devbridge is None:
        sys.exit("--devbridge required: a keyboard is a client thing")

    with connect(args) as bridge:
        reply = bridge.key(args.name, hold_ticks=args.hold_ticks, check=args.check,
                           state="down" if args.down else "up" if args.up else None)

    bound = reply.get("boundTo") or []
    verb = "pressed" if reply.get("pressed") else "checked"
    where = f"bound to {', '.join(bound)}" if bound else "bound to nothing"
    emit(args, reply, f"{verb} {reply.get('key')}, {where}")

    # AN EMPTY LIST IS NOT A FAILURE, and treating it as one was wrong in the one case the verb
    # exists for. The press goes through KeyboardHandler.keyPress, so it reaches Escape, the F3
    # chords and whatever the open screen does with the key - none of which are key MAPPINGS, so
    # none of which appear in boundTo. `key escape` opens the pause menu and reported "NOTHING is
    # bound to it" with exit 1 while doing it.
    #
    # The assertion is still available, because for a mod's own binding it is the useful one: ask
    # for it with --expect-bound, the way `mine --expect-broken` and `use --expect-screen` work.
    if args.expect_bound and not bound:
        return 1
    return 0


def cmd_mine(args) -> int:
    """Hold left mouse until the block breaks. Non-zero if it did not and one was expected."""
    if args.devbridge is None:
        sys.exit("--devbridge required: mining is a client thing")

    with connect(args) as bridge:
        reply = bridge.mine(timeout_ms=args.timeout_ms)

    outcome = "broke" if reply.get("broke") else "did NOT break"
    emit(args, reply, f"{outcome} {reply.get('block')} at "
                      f"{reply.get('x')},{reply.get('y')},{reply.get('z')}"
                      f" holding {reply.get('held')} after {reply.get('heldMs')}ms")
    # Non-zero only when a break was asked for and did not happen, matching `use --expect-screen`.
    # Plenty of legitimate calls are meant to fail to break: that is how you prove a tool is too
    # weak, or that a protection plugin is holding.
    if args.expect_broken and not reply.get("broke"):
        print(f"expected {reply.get('block')} to break and it did not "
              f"(held: {reply.get('held')})", file=sys.stderr)
        return 1
    return 0


def cmd_click(args) -> int:
    """Press and release at a point, or on a named widget. Non-zero only if the request failed."""
    if args.devbridge is None:
        sys.exit("--devbridge required: clicking is a client thing")
    if (args.x is None) == (args.text is None):
        sys.exit("click takes either x and y, or --text, and needs one of them")
    if args.text is None and args.y is None:
        sys.exit("click needs both x and y")

    with connect(args) as bridge:
        widget = None
        if args.text is not None:
            widget = find_widget(bridge, args.text)
            args.x, args.y = widget["centerX"], widget["centerY"]
            if not getattr(args, "json", False):
                print(f"{widget['text']!r} ({widget['type']}) at {args.x},{args.y}"
                      + ("" if widget.get("active", True) else " - INACTIVE, it may ignore this"))
        reply = bridge.click(args.x, args.y, args.button, modifiers=1 if args.shift else 0)
        if widget is not None:
            # What a label resolved to, in the reply rather than only in the printed line. A --json
            # caller otherwise has no record of which widget it hit, which is the one thing worth
            # keeping from a run that clicked the wrong thing.
            reply["widget"] = widget
    # ALWAYS 0 when the request itself succeeded. Nothing this verb learns synchronously is a
    # verdict: the booleans over-report (a creative inventory answers clicks on empty background)
    # and under-report (an FTB Quests tab switches chapters returning false), and even a screen
    # change lands late - clicking Respawn reported no change with the death screen still open, and
    # the screen was gone a moment later. Exiting non-zero on that would fail scripts whose click
    # worked. Check the consequence afterwards with `screen` or `shot`.
    detail = []
    if reply.get("onPress"):
        detail.append("press")
    if reply.get("onRelease"):
        detail.append("release")
    taken = ", ".join(detail) if detail else "nothing reported"
    changed = f", screen -> {(reply.get('screen') or 'None').split('.')[-1]}" if reply.get("changedScreen") else ""
    emit(args, reply, f"click sent ({taken}{changed}); verify with screen or shot")
    return 0


def cmd_type(args) -> int:
    """Type text into the open screen's focused text box."""
    if args.devbridge is None:
        sys.exit("--devbridge required: typing is a client thing")
    with connect(args) as bridge:
        reply = bridge.type(args.text)
    emit(args, reply, f"typed {reply.get('typed')} characters, {reply.get('handled')} taken")
    return 0


def cmd_ps(args) -> int:
    """What has been launched, and whether it is still there."""
    found = sessions.all_sessions()
    if not found:
        emit(args, {"sessions": []}, "no sessions recorded")
        return 0
    rows = []
    for session in found:
        state = sessions.status(session)
        rows.append({**session, "status": state})
        if not getattr(args, "json", False):
            print(f"  {session['port']:<6} {state:<8} pid {session['pid']:<8} "
                  f"{session.get('world') or '-':<14} {session.get('instance')}")
    if getattr(args, "json", False):
        emit(args, {"sessions": rows})
    return 0


def cmd_log(args) -> int:
    """What the game has logged, so a silent failure stops being silent.

    Reads the file rather than asking the game, which means it also works on a game that has already
    died. The game directory comes from `ping` unless you name one.
    """
    from .logs import LogError, read_since

    game_dir = args.game_dir
    if game_dir is None:
        if args.devbridge is None:
            sys.exit("--game-dir required, or --devbridge so ping can report it")
        with connect(args) as bridge:
            game_dir = bridge.ping().get("gameDir")
        if game_dir is None:
            sys.exit("that side reported no gameDir, so name one with --game-dir")

    try:
        result = read_since(game_dir, since=args.since, level=args.level)
    except LogError as exc:
        sys.exit(f"log: {exc}")

    if getattr(args, "json", False):
        # No stderr summary here: the marker and the counts are in the payload, and printing them
        # twice in two formats is how a caller ends up parsing the wrong one.
        emit(args, result)
    else:
        for line in result["lines"]:
            print(line)
        # The marker goes to stderr so `gamebridge log > errors.txt` keeps the log clean and the
        # cursor still reaches a human.
        print(f"log: marker {result['marker']}, {result['errors']} error(s), "
              f"{result['warnings']} warning(s)", file=sys.stderr)
    return 1 if (args.fail_on_error and result["errors"]) else 0


def cmd_stop(args) -> int:
    """Close the world and quit the game.

    devbridge only, and not the same thing as running `stop` as a command: that is a dedicated
    server's console command and does not exist in singleplayer, which is the case this whole tool
    is for. Without this an unattended loop can start a game and never close one.
    """
    if args.devbridge is None:
        sys.exit("--devbridge required: for a dedicated server, `cmd stop` is the console command")
    with connect(args) as bridge:
        reply = bridge.stop()
    emit(args, reply, "stopping")
    return 0


def cmd_ping(args) -> int:
    """Handshake, and the protocol version check.

    devbridge only. RCON has no equivalent: `wait` is the "is it up" primitive there, and it works
    by running a command rather than by asking anything about the other end.
    """
    if args.devbridge is None:
        sys.exit("--devbridge required: ping is a devbridge verb; use `wait` for RCON")
    with connect(args) as bridge:
        reply = bridge.ping(expect_instance=args.expect_instance)
    if getattr(args, "json", False):
        emit(args, reply)
    else:
        for key in ("protocol", "side", "mcVersion", "hasClient", "world", "worldName", "mods",
                    "gameDir", "pauseOnLostFocus", "inputLocked"):
            if key in reply:
                print(f"{key}: {reply[key]}")
    return 0


def cmd_launch(args) -> int:
    """Start an instance with devbridge switched on, and optionally wait for it to answer.

    The last manual step in the loop. Everything after this already worked; starting the game was
    the part that needed a person.
    """
    from .launch import (LaunchError, build_command, check_installed_mod, explain_exit, launch,
                         reset_world, verify)

    instance = Path(args.instance)

    if args.template and not args.world:
        sys.exit("launch: --template needs --world, to know which world it is replacing")

    try:
        command = build_command(
            instance=instance,
            port=args.port,
            world=args.world,
            username=args.username,
            width=args.width,
            height=args.height,
            install_root=Path(args.install_root) if args.install_root else None,
            memory_mb=args.memory,
            java=Path(args.java) if args.java else None,
            properties=args.property,
        )
    except LaunchError as exc:
        sys.exit(f"launch: {exc}")

    if args.dry_run:
        # Printed before the checks, and printed even when they fail. --dry-run exists to show why a
        # launch would not work, and withholding the command line in exactly the case somebody is
        # debugging is the wrong way round.
        #
        # Quoted the way the platform would, so a world name with a space in it reads as one
        # argument. The real launch passes a list and never goes near a shell.
        rendered = (subprocess.list2cmdline(command) if os.name == "nt"
                    else shlex.join(command))
        problems = verify(command)
        emit(args, {"command": command, "rendered": rendered, "problems": problems}, rendered)
        for problem in problems:
            print(f"launch: {problem}", file=sys.stderr)
        return 0

    problems = verify(command)
    if problems:
        for problem in problems:
            print(f"launch: {problem}", file=sys.stderr)
        sys.exit("launch: refusing to start with a classpath that does not resolve")

    # Checked here rather than inside verify(), which is about the classpath resolving, and which
    # --dry-run prints without acting on.
    fatal, warning = check_installed_mod(instance, _version())
    if warning:
        print(f"launch: {warning}", file=sys.stderr)
    if fatal:
        sys.exit(f"launch: {fatal}")

    # The world is replaced only once everything else has passed. Doing it earlier deleted a world
    # and then failed on the instance path, which is a bad trade for a caller who mistyped a flag.
    if args.template:
        try:
            reset_world(instance, args.world, Path(args.template))
        except LaunchError as exc:
            sys.exit(f"launch: {exc}")
        print(f"launch: reset world {args.world!r} from {args.template}", file=sys.stderr)

    started = time.time()
    process = launch(command, instance)
    # Recorded before anything can go wrong afterwards, so a caller that fails to connect in two
    # minutes' time still learns what was started rather than getting a bare refusal.
    sessions.record(args.port, process.pid, instance, args.world, instance / "logs" / "latest.log")
    started_info = {"pid": process.pid, "port": args.port}
    if not args.wait:
        emit(args, started_info, f"launched pid {process.pid} on port {args.port}")
        return 0
    # Under --json the launch line is held back and folded into the single object emitted below.
    # Two documents on one stdout is not JSON, and a caller doing json.load() gets a parse error
    # from the second one rather than the answer it asked for.
    if not getattr(args, "json", False):
        print(f"launched pid {process.pid} on port {args.port}")

    # Poll the socket rather than the process: a live pid means java started, not that the mod is
    # listening, and the gap between them is most of a minute.
    deadline = time.monotonic() + args.for_seconds
    last = "no answer yet"
    while time.monotonic() < deadline:
        if process.poll() is not None:
            emit(args, {**started_info, "up": False, "exitCode": process.returncode})
            print(f"launch: the game exited with code {process.returncode} before answering",
                  file=sys.stderr)
            # The tool already knows why. Making the caller go and find the crash report is the
            # difference between a diagnosis and a symptom.
            explanation = explain_exit(instance, started)
            for line in explanation:
                print(f"launch: {line}", file=sys.stderr)
            if not explanation:
                # A JVM that never reached Minecraft writes neither a crash report nor a log, so
                # saying "nothing on disk" beats one bare exit code that looks like the whole answer.
                print("launch: no crash report or fresh log, so the game died before Minecraft "
                      "started. The java process's own output says why.", file=sys.stderr)
            return 1
        try:
            with DevBridge(port=args.port, timeout=5.0) as bridge:
                reply = bridge.ping()
            # A CLIENT NOW ANSWERS BEFORE ANY WORLD EXISTS (devbridge 0.6.0), so an answer alone no
            # longer means what --wait was asked for. Every verb worth waiting for - cmd, check,
            # probe - needs a world, so readiness is `world`, not `up`.
            #
            # KEYED ON THE REPLY, NOT ON --world. Gating this on whether the caller passed --world
            # looked equivalent and is not: without --world the game never loads one, so a
            # `launch --wait` with no world would return 0 for a client sitting at the title
            # screen. That is a worse signal than the timeout it replaced, and it would push the
            # failure downstream into a verb that never mentioned worlds.
            #
            # `world` is absent on devbridge 0.5.0 and earlier, where answering did mean a world
            # existed. Treating missing as True keeps those builds behaving exactly as before.
            if not reply.get("world", True):
                last = "answering at the title screen, but no world is loaded"
                time.sleep(3.0)
                continue
            emit(args, {**started_info, "up": True, **reply},
                 f"up: {reply.get('side')}, protocol {reply.get('protocol')}")
            return 0
        except (OSError, DevBridgeError):
            time.sleep(3.0)
    # The reason belongs in the payload, not only on stderr. --json is the surface to script
    # against, and "the game never started" and "the game is up but never loaded a world" are the
    # exact two states this release added a difference between; a bare timedOut cannot tell them
    # apart.
    reached = last.startswith("answering")
    emit(args, {**started_info, "up": reached, "world": False, "timedOut": True,
                "reason": last})
    print(f"launch: not ready on {args.port} within {args.for_seconds:g}s ({last})",
          file=sys.stderr)
    if reached and not args.world:
        # No --world was passed, so no world was ever going to load. That is a caller mistake
        # rather than a slow start, and saying so beats another 300 seconds of waiting next time.
        print("launch: no --world was given, so the game had nothing to load. Pass --world NAME, "
              "or drive the menu: "
              f"gamebridge --devbridge {args.port} screen", file=sys.stderr)
    elif reached:
        # The distinction that matters: the game is up and reachable, it just never loaded the
        # world. A replaced title screen swallows --quickPlaySingleplayer, and FancyMenu is the
        # common cause. The bridge is open, so the menu can be driven from here.
        print("launch: the game IS answering, so drive the menu: "
              f"gamebridge --devbridge {args.port} screen, then click your way in.",
              file=sys.stderr)
    return 1


def cmd_probe(args) -> int:
    """What is at a position, as far as a command can tell you.

    **Commands cannot name an arbitrary block.** `data get block` reads block entity data and refuses
    anything else - "The target block is not a block entity" - which is most blocks. Stone, dirt, ore,
    logs. This verb shipped assuming otherwise, because it was written against a showcase scene of
    chests and paintings and never pointed at terrain.

    So there are two questions here and they take different routes. "What data does this block entity
    hold" is `data get block`. "Is this block X" is `execute if block`, which tests a guess rather
    than answering. Naming an unknown block needs a verb in the mod, which is unresolved (#13).
    """
    x, y, z = args.x, args.y, args.z

    if args.is_block:
        with connect(args) as rcon:
            output = rcon.command(f"execute if block {x} {y} {z} {args.is_block}")
        matches = output.startswith("Test passed")
        emit(args, {"x": x, "y": y, "z": z, "is": args.is_block, "matches": matches,
                    "output": output},
             f"{'yes' if matches else 'no ':3} {x} {y} {z} is {args.is_block}")
        return 0 if matches else 1

    with connect(args) as rcon:
        output = rcon.command(f"data get block {x} {y} {z}")

    # Matching on the success phrase rather than the failure one: there are many ways to fail and
    # exactly one shape of success. Still a string match against a localised message, which is the
    # honest cost of there being no command that answers this properly.
    has_data = "block data" in output
    payload = {"x": x, "y": y, "z": z, "blockEntity": has_data, "output": output}
    if has_data:
        emit(args, payload, output)
        return 0
    hint = (f"probe: no command can name an arbitrary block. To test a guess: "
            f"probe {x} {y} {z} --is minecraft:stone")
    emit(args, payload, f"{output}{os.linesep}{hint}")
    return 0


#: `check` found the world in the wrong state. The assertion is fine; the thing it describes is not.
CHECK_FAILED = 1
#: The condition itself could not be evaluated - a typo in a block id, a malformed selector. Its own
#: code because it is a different problem with a different fix, and a verifier that cannot tell them
#: apart reports a broken test as a broken world.
CHECK_BROKEN = 2


def cmd_check(args) -> int:
    """Assert a condition about the world, and exit non-zero when it does not hold.

    Wraps `execute if`, which answers in two ways at once. The reply text says "Test passed",
    optionally with "Count: n", or "Test failed" - and the command's own result says the same thing
    as a number, which is what this reads over devbridge.

    **Matching on the text was the tool doing what it tells callers not to do.** `--json` exists
    because sentences get reworded when they turn out not to say what actually went wrong, so gating
    the one verb scripts gate on against `startswith("Test passed")` was a standing invitation for a
    version bump to break every verifier at once. `success` and `result` mean the same thing without
    the string surgery: measured, `Count: 3` and `result: 3` are the same number.

    RCON keeps the text parse, because RCON has no fields and genuinely cannot answer otherwise.

    **A condition that will not parse is not a failed assertion.** A typo in a block id used to print
    `FAIL execute if block ~ ~ ~ minecraft:not_a_blok` and exit 1, which reads as "the scene is
    wrong" when the truth is "the test is wrong" - the worst thing a verifier can be confused about.
    That is `executed: false`, and it exits 2.

    What the fields cannot separate, and this is deliberate rather than missed: a condition that is
    false, and one the server refused at runtime because the position is unloaded or outside the
    world, are both `success: false` with `result: 0`. Only the text differs, so the reply text is
    surfaced on failure rather than gated on - an unloaded chunk is the most likely reason a check
    that should pass does not.
    """
    try:
        with connect(args) as rcon:
            if hasattr(rcon, "run"):
                reply = rcon.run(f"execute if {args.condition}",
                                 args.player if args.player else None)
            else:
                reply = {"output": rcon.command(f"execute if {args.condition}")}
    except DevBridgeError as exc:
        # A worldless client answers now, so a check can reach one and be refused. That is not the
        # world being in the wrong state, it is the condition never having been evaluated - the
        # exact distinction this module is built around, and the docstring above calls confusing
        # the two the worst thing a verifier can be confused about. Before 0.6.0 the socket was
        # shut at the title screen and this arrived as a refused connection instead.
        #
        # Caught here rather than in main(), which maps every transport error to 1: for this verb
        # 1 already means "the assertion failed", and that is the wrong thing to say about an
        # assertion nobody made.
        if NO_WORLD not in str(exc):
            raise
        emit(args, {"condition": args.condition, "passed": False, "broken": True,
                    "count": None, "expected": args.count, "output": str(exc)},
             f"BROKEN {args.condition}")
        print("warning: no world is loaded, so nothing was asserted about one. Load a world "
              "first.", file=sys.stderr)
        return CHECK_BROKEN
    output = reply.get("output", "")

    if "success" in reply:
        if not reply["executed"]:
            emit(args, {"condition": args.condition, "passed": False, "broken": True,
                        "count": None, "expected": args.count, "output": output},
                 f"BROKEN {args.condition}")
            print(f"warning: that condition could not be evaluated, so this is not a statement "
                  f"about the world: {output.splitlines()[0] if output else 'no message'}",
                  file=sys.stderr)
            return CHECK_BROKEN
        passed = reply["success"]
        # The command's own result. A tally for the forms that count - `if entity`, `if items`,
        # `if function` - and 1 or 0 for the ones that only answer yes or no.
        count = reply.get("result")
    else:
        passed = output.startswith("Test passed")
        count = None
        if "Count:" in output:
            count = int(output.rsplit("Count:", 1)[1].strip().rstrip("."))

    held = passed
    if args.count is not None:
        passed = passed and count == args.count

    label = "ok  " if passed else "FAIL"
    expected = "" if args.count is None else f" (wanted {args.count}, got {count})"
    emit(args, {"condition": args.condition, "passed": passed, "broken": False, "count": count,
                "expected": args.count, "output": output},
         f"{label} {args.condition}{expected}")
    # Keyed on the condition, not on the verdict. A `--count` mismatch fails while the condition
    # itself held, and echoing its "Test passed" under a FAIL line reads as the tool contradicting
    # itself. Otherwise this is the message and not a gate: "that position is not loaded" is the
    # most likely reason a check that should pass does not, and it is invisible in a bare FAIL.
    if not held and output and not output.startswith("Test failed"):
        print(f"note: {output.splitlines()[0]}", file=sys.stderr)
    return 0 if passed else CHECK_FAILED


# The mod's wording when a verb needs a world and there is not one. Matched as a substring rather
# than by an error code, because the protocol carries no code; if the mod's phrasing changes this
# degrades to the old behaviour rather than misreporting.
NO_WORLD = "no world is loaded"


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(prog="gamebridge", description=__doc__,
                                     formatter_class=argparse.RawDescriptionHelpFormatter)
    # A tool that cannot say what it is cannot be told apart from an older copy, which is the same
    # class of problem the protocol version exists for. The protocol number is here too because it,
    # not the package version, is what has to match the mod.
    parser.add_argument("--version", action="version",
                        version=f"gamebridge {_version()} (wire protocol {PROTOCOL_VERSION})")
    parser.add_argument("--json", action="store_true",
                        help="print the reply object instead of a sentence. Sentences get reworded; "
                             "this is the surface to script against")
    parser.add_argument("--host", default="127.0.0.1")
    parser.add_argument("--port", type=int, default=None)
    parser.add_argument("--password", default=None)
    parser.add_argument("--properties", default=None,
                        help="path to server.properties (default: nearest one above cwd)")
    parser.add_argument("--timeout", type=float, default=10.0)
    parser.add_argument("--player", default=None, metavar="NAME",
                        help="run commands AS this player (devbridge only). Without it commands run "
                             "as the console, where @s matches nothing and ~ is spawn-relative")
    parser.add_argument("--devbridge", type=int, default=None, metavar="PORT",
                        help="talk to the devbridge mod on this port instead of RCON; "
                             "required for singleplayer and for screenshots")

    subs = parser.add_subparsers(dest="verb", required=True)

    wait = subs.add_parser("wait", help="block until the server accepts RCON")
    wait.add_argument("--for", dest="for_seconds", type=float, default=180.0)
    wait.set_defaults(func=cmd_wait)

    run = subs.add_parser("cmd", help="run one command")
    run.add_argument("command")
    run.add_argument("--strict", action="store_true",
                     help="exit non-zero if the command did not succeed. Off by default because "
                          "reporting failure is an ordinary outcome for plenty of commands, and a "
                          "run that has been passing should not start failing on those. devbridge "
                          "only; RCON cannot tell")
    run.set_defaults(func=cmd_run)

    script = subs.add_parser("script", help="run a file of commands")
    script.add_argument("file")
    script.add_argument("--strict", action="store_true",
                        help="stop at the first line that did not succeed, and exit non-zero. A "
                             "scene script is a sequence: every line after a failed one runs "
                             "against a world that is not in the state it assumes. devbridge only")
    script.set_defaults(func=cmd_script)

    check = subs.add_parser("check", help="assert an `execute if` condition; non-zero when it fails")
    check.add_argument("condition", help='e.g. "block 6 125 0 recompile:corrugated_metal"')
    check.add_argument("--count", type=int, default=None,
                       help="also require this exact match count")
    check.set_defaults(func=cmd_check)

    shot = subs.add_parser("shot", help="take a screenshot (devbridge only)")
    shot.add_argument("name", nargs="?", default=None,
                      help="file name without extension; omit for the timestamped default")
    shot.add_argument("--width", type=int, default=None)
    shot.add_argument("--height", type=int, default=None,
                      help="capture at exactly this size, resizing the window for the moment of "
                           "the shot and putting it back. Both or neither")
    shot.set_defaults(func=cmd_shot)

    hud = subs.add_parser("hud", help="show or hide the HUD (devbridge only)")
    hud.add_argument("state", choices=["on", "off"])
    hud.set_defaults(func=cmd_hud)

    mouse = subs.add_parser("input", help="hand the mouse back, or take it (devbridge only)")
    mouse.add_argument("state", choices=["on", "off"])
    mouse.set_defaults(func=cmd_input)

    pause = subs.add_parser("pause", help="pause on lost focus, or keep ticking (devbridge only)")
    pause.add_argument("state", choices=["on", "off"])
    pause.set_defaults(func=cmd_pause)

    ping = subs.add_parser("ping", help="handshake and protocol check (devbridge only)")
    ping.add_argument("--expect-instance", default=None, metavar="DIR",
                      help="fail unless the game is running out of this directory. Two clients of "
                           "one Minecraft version are otherwise indistinguishable")
    ping.set_defaults(func=cmd_ping)

    scr = subs.add_parser("screen", help="what GUI is open (devbridge only)")
    scr.add_argument("state", nargs="?", choices=["open", "close"], default=None,
                     help="open the inventory, or close whatever is open; omit to just report")
    scr.add_argument("--filter", default=None,
                     help="report only widgets whose text, type or class contains this. The reply "
                          "caps at 200 widgets but the WALK does not, so a filter reaches things a "
                          "full dump truncates away - on a long screen, 'not in the first 200' "
                          "otherwise reads as 'not there'")
    scr.add_argument("--slots", action="store_true",
                     help="on a container screen, also list every slot: index, click point, item, "
                          "count, whether it is active, and the item on the cursor (carried)")
    scr.set_defaults(func=cmd_screen)

    lk = subs.add_parser("look", help="where the camera is and what the crosshair is on "
                                      "(devbridge only)")
    lk.set_defaults(func=cmd_look)

    cur = subs.add_parser("cursor", help="move the pointer, in GUI-scaled coordinates")
    cur.add_argument("x", type=float)
    cur.add_argument("y", type=float)
    cur.set_defaults(func=cmd_cursor)

    clk = subs.add_parser("click", help="press and release at a point, or on a named widget")
    clk.add_argument("x", type=float, nargs="?", default=None)
    clk.add_argument("y", type=float, nargs="?", default=None)
    clk.add_argument("--text", default=None, metavar="LABEL",
                     help="click the centre of the widget with this label instead of a coordinate. "
                          "Case-insensitive, and a unique substring is enough. Survives a resize or "
                          "a GUI scale change, which a coordinate does not")
    clk.add_argument("--button", type=int, default=0, help="0 left, 1 right, 2 middle")
    clk.add_argument("--shift", action="store_true",
                     help="Shift-click: sends the Shift modifier with the click, which is what a "
                          "container screen reads for a quick move")
    clk.set_defaults(func=cmd_click)

    typ = subs.add_parser("type", help="type text into the open screen's focused text box "
                                       "(devbridge only)")
    typ.add_argument("text")
    typ.set_defaults(func=cmd_type)

    use = subs.add_parser("use", help="right-click: use the held item, which is how a GUI is opened")
    use.add_argument("--offhand", action="store_true", help="use the off hand")
    use.add_argument("--target", choices=["auto", "item"], default="auto",
                     help="auto (default) prefers whatever the crosshair is on, the way vanilla "
                          "does; item ignores it and uses the item in the air, which is what a book "
                          "wants while standing in front of something interactive")
    use.add_argument("--wait-ms", type=int, default=None, dest="wait_ms",
                     help="how long to wait for a screen afterwards (default 1500). A container's "
                          "arrives a tick later on a packet, so sampling once misses every one")
    use.add_argument("--expect-screen", action="store_true",
                     help="exit non-zero if no screen opened. An empty hotbar slot and an item that "
                          "opens nothing look identical from outside, so say which you expected")
    use.set_defaults(func=cmd_use)

    mine = subs.add_parser("mine", help="left-click and hold: break what the crosshair is on")
    mine.add_argument("--timeout-ms", type=int, default=None, dest="timeout_ms",
                      help="how long to hold before giving up (default 5000). The key is always "
                           "released, including on failure")
    mine.add_argument("--expect-broken", action="store_true",
                      help="exit non-zero if the block did not break. Not the default: proving a "
                           "tool is too weak, or that something is protecting the block, is a "
                           "legitimate call that must not look like an error")
    mine.set_defaults(func=cmd_mine)

    key = subs.add_parser("key", help="press a key, so a keybind can be tested (devbridge only)")
    key.add_argument("name", help="vanilla's name (key.keyboard.v) or just the key (v)")
    key.add_argument("--expect-bound", action="store_true",
                     help="exit non-zero when no key MAPPING is bound to the key. Off by default: a "
                          "press reaches Escape, the F3 chords and the open screen's own handling, "
                          "none of which are mappings, so an empty list is an ordinary answer")
    key.add_argument("--check", action="store_true",
                     help="report what the key is bound to and press nothing, which is how you "
                          "find a free key without firing whatever owns it")
    key.add_argument("--hold-ticks", type=int, default=None,
                     help="hold it down this many ticks before releasing; omit for a tap, which is "
                          "what a binding read with consumeClick wants")
    held = key.add_mutually_exclusive_group()
    held.add_argument("--down", action="store_true",
                      help="press and LEAVE it down (send --up later). The bridge answers one "
                           "request at a time, so --hold-ticks blocks every other verb; use "
                           "--down, then e.g. shot, then --up, to act with a key held")
    held.add_argument("--up", action="store_true", help="release a key left down with --down")
    key.set_defaults(func=cmd_key)

    ps = subs.add_parser("ps", help="what has been launched, and whether it is still running")
    ps.set_defaults(func=cmd_ps)

    log = subs.add_parser("log", help="what the game logged, since a marker")
    log.add_argument("--since", type=int, default=0, metavar="MARKER",
                     help="byte offset from a previous run of this command")
    log.add_argument("--level", default="WARN",
                     help="minimum level to print (default: WARN)")
    log.add_argument("--game-dir", default=None,
                     help="the instance directory; taken from ping when omitted")
    log.add_argument("--fail-on-error", action="store_true",
                     help="exit non-zero if anything logged at ERROR or above")
    log.set_defaults(func=cmd_log)

    halt = subs.add_parser("stop", help="close the world and quit the game (devbridge only)")
    halt.set_defaults(func=cmd_stop)

    start = subs.add_parser("launch", help="start a CurseForge instance with devbridge enabled")
    start.add_argument("--instance", required=True, metavar="DIR",
                       help="the instance directory, the one holding minecraftinstance.json")
    start.add_argument("--port", type=int, required=True,
                       help="devbridge port. Claim one per project; sharing a port is how a "
                            "verifier reports a clean pass about the wrong game")
    start.add_argument("--world", default=None, metavar="NAME",
                       help="boot straight into this singleplayer world")
    start.add_argument("--username", default="Dev",
                       help="offline player name (default: Dev). The UUID derives from it, so "
                            "keeping it stable keeps the same player across launches")
    start.add_argument("--width", type=int, default=None)
    start.add_argument("--height", type=int, default=None,
                       help="force a window size, for shots that need consistent framing")
    start.add_argument("--memory", type=int, default=None, metavar="MB",
                       help="override the instance's allocated memory")
    start.add_argument("--java", default=None, help="override the bundled JRE")
    start.add_argument("-D", "--property", action="append", default=[], metavar="K=V",
                       help="extra JVM system property, repeatable. A pack has no Gradle run "
                            "block, so this is how it reaches devbridge.lockInput and friends")
    start.add_argument("--install-root", default=None,
                       help="the CurseForge Install directory, if it is not beside the instance")
    start.add_argument("--template", default=None, metavar="DIR",
                       help="replace --world with a copy of this world directory before launching, "
                            "so every run starts from the same state. REPLACES the existing world")
    start.add_argument("--dry-run", action="store_true",
                       help="print the command line and exit, without starting anything")
    start.add_argument("--wait", action="store_true",
                       help="block until devbridge answers on the port")
    start.add_argument("--for", dest="for_seconds", type=float, default=300.0,
                       help="how long --wait waits (default: 300s)")
    start.set_defaults(func=cmd_launch)

    probe = subs.add_parser("probe",
                            help="read block entity data at a position, or test what block it is")
    for axis in ("x", "y", "z"):
        probe.add_argument(axis, type=int)
    probe.add_argument("--is", dest="is_block", default=None, metavar="BLOCK",
                       help="test whether the block is this, e.g. minecraft:stone. Non-zero when "
                            "it is not. Without this, only block entity data can be read")
    probe.set_defaults(func=cmd_probe)

    args = parser.parse_args(argv)
    try:
        return args.func(args)
    except (RconError, DevBridgeError) as exc:
        print(f"bridge: {exc}", file=sys.stderr)
        return 1
    except OSError as exc:
        print(f"bridge: could not connect ({exc})", file=sys.stderr)
        # The tool usually knows more than the socket does. Saying so is the difference between a
        # diagnosis and a symptom, which is the whole point of recording a session.
        if getattr(args, "devbridge", None):
            explanation = sessions.explain_refusal(args.devbridge)
            if explanation:
                print(f"bridge: {explanation}", file=sys.stderr)
        return 1


if __name__ == "__main__":
    raise SystemExit(main())
