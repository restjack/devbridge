"""The devbridge transport: newline-delimited JSON over a loopback socket.

The other half of `gamebridge`. RCON reaches a dedicated server and cannot reach a singleplayer world
or take a screenshot; devbridge is a dev-only mod running inside the game that can do both. The CLI
speaks whichever it is pointed at, so verification scripts do not care which one is behind them.
"""

from __future__ import annotations

import json
import socket
from pathlib import Path


class DevBridgeError(RuntimeError):
    pass


#: The wire protocol this client speaks. Must equal Handlers.PROTOCOL_VERSION in the mod, and
#: .github/scripts/check_invariants.sh fails the build if the two drift.
PROTOCOL_VERSION = 3


class DevBridge:
    """One connection to a running instance with the devbridge mod loaded."""

    # "localhost", NOT "127.0.0.1". The mod binds InetAddress.getLoopbackAddress(), which on a JVM
    # that prefers IPv6 is ::1 - so a client dialling the v4 literal gets "connection refused" from a
    # socket that is up and healthy. A hostname lets getaddrinfo try both families and works whichever
    # one the JVM picked.
    #
    # `port` is required and deliberately has no default. It used to default to 25580, and because
    # every example in the docs uses that number too, two projects on one machine ended up sharing
    # it: a pack's verifier connected to a different game's dev client and reported a clean pass
    # about the wrong world. A default here makes the safe thing the thing you have to remember.
    def __init__(self, port: int, host: str = "localhost", timeout: float = 60.0) -> None:
        self.host, self.port, self.timeout = host, port, timeout
        self._sock: socket.socket | None = None
        self._buffer = b""

    def __enter__(self) -> "DevBridge":
        self.connect()
        return self

    def __exit__(self, *exc) -> None:
        self.close()

    def connect(self) -> None:
        self._sock = socket.create_connection((self.host, self.port), timeout=self.timeout)

    def close(self) -> None:
        if self._sock is not None:
            self._sock.close()
            self._sock = None

    def request(self, **payload) -> dict:
        assert self._sock is not None, "not connected"
        self._sock.sendall(json.dumps(payload).encode("utf-8") + b"\n")

        # Read until a newline: a reply can be longer than one recv, and a screenshot reply is only
        # sent once the file is actually on disk, so this can legitimately wait a while.
        while b"\n" not in self._buffer:
            chunk = self._sock.recv(4096)
            if not chunk:
                raise DevBridgeError("the game closed the connection")
            self._buffer += chunk
        line, _, self._buffer = self._buffer.partition(b"\n")

        reply = json.loads(line.decode("utf-8"))
        if not reply.get("ok"):
            raise DevBridgeError(reply.get("error", "unknown error"))
        return reply

    # -------------------------------------------------------------- verbs

    def run(self, line: str, player: str | None = None) -> dict:
        """Run one command and return the whole reply, not just what it printed.

        `executed` is whether the command ran at all: a command that fails to parse, or throws,
        sends its message and never reaches the callback that reports a result. `success` is what it
        reported when it did run, and `result` is its integer - the value several commands actually
        return, like the tick count from `time query gametime`, which was previously only recoverable
        by parsing English out of `output`.

        Three outcomes rather than two, and the middle one is the one worth having: a command that
        ran and reported failure looks exactly like a success from outside.
        """
        payload = {"verb": "cmd", "command": line}
        if player is not None:
            payload["player"] = player
        return self.request(**payload)

    def command(self, line: str, player: str | None = None) -> str:
        """Run one command and return what it printed.

        Kept returning a string because `rcon.command` returns one too, and the CLI treats the two
        transports as interchangeable. Use `run` for whether it worked.
        """
        return self.run(line, player).get("output", "")

    def script(self, lines, player: str | None = None) -> list[tuple[str, str]]:
        out = []
        for raw in lines:
            line = raw.strip()
            if not line or line.startswith("#"):
                continue
            out.append((line, self.command(line, player)))
        return out

    def hud(self, show: bool) -> dict:
        return self.request(verb="hud", show=show)

    def input(self, enabled: bool) -> dict:
        """Hand the mouse back, or take it again.

        The mod locks it on world load so a stray alt-tab cannot turn the camera between framing a
        shot and taking it. Enable it when you want to fly around and frame something by eye.
        """
        return self.request(verb="input", enabled=enabled)

    def pause(self, enabled: bool) -> dict:
        """Restore pausing on lost focus, or turn it off again.

        The mod turns it off on world load, which is what lets an unfocused client answer at all: a
        paused singleplayer world stops ticking, so a queued command waits for a human.
        """
        return self.request(verb="pause", enabled=enabled)

    def screen(self, open: bool | None = None, filter: str | None = None, slots: bool = False) -> dict:
        """What GUI is open, or open the inventory / close what is open.

        The reply carries the screen's width and height in GUI-scaled coordinates, which is the
        space `cursor` and `click` work in. Work out where to point from those rather than from the
        window size: they differ whenever the GUI scale is not 1.

        `widgets` lists what the screen drew, each with `text`, `x`/`y`/`width`/`height` and a
        `centerX`/`centerY` ready to hand to `click`, in that same coordinate space. Prefer finding
        a widget by its text over computing a coordinate: the computed one breaks on a resize, a GUI
        scale change, or the mod moving the button, and breaks silently by clicking whatever moved
        into that spot. Bounds are null for a child that does not report a rectangle, and
        `widgetsComplete` is false when the list was cut short by the depth or size cap.
        """
        return self.request(verb="screen",
                            **({} if open is None else {"open": open}),
                            **({} if filter is None else {"filter": filter}),
                            **({"slots": True} if slots else {}))

    def look(self) -> dict:
        """Where the camera is, and what the crosshair is on.

        Only what a command cannot answer. Position, rotation, velocity and on-ground all come back
        from `cmd("data get entity @s ...")`, including real `Motion` for a player, so they are not
        here. The camera is not the player in third person or spectator, and there is no vanilla
        raycast at all.

        `hit` is null when the game has not picked anything yet, and a `type` of `miss` when the ray
        reached its limit through open air. Those are different answers and are not collapsed.
        """
        return self.request(verb="look")

    def cursor(self, x: float, y: float) -> dict:
        """Move the pointer. This is what makes a tooltip render."""
        return self.request(verb="cursor", x=x, y=y)

    def click(self, x: float, y: float, button: int = 0, modifiers: int = 0) -> dict:
        """Press and release at a point.

        `onPress` and `onRelease` are what the screen returned for each half. Do not gate on them:
        screens over-report (a creative inventory answers clicks on empty background) and
        under-report (an FTB Quests tab switches chapters while returning false). `changedScreen`
        is an observable consequence and a better signal; a screenshot is better still.

        `modifiers` is GLFW's bit set (1 Shift, 2 Control, 4 Alt), sent with the click itself: a
        container screen reads Shift from the click event, so modifiers=1 is a real Shift-click.
        """
        payload: dict = {"verb": "click", "x": x, "y": y, "button": button}
        if modifiers:
            payload["modifiers"] = modifiers
        return self.request(**payload)

    def type(self, text: str) -> dict:
        """Type text into the open screen (a focused text box), one character at a time.

        `key` cannot do this: text boxes read typed characters, not key presses. Click the box
        first so it has focus. Returns `typed` and `handled` (characters the screen accepted).
        """
        return self.request(verb="type", text=text)

    def key(self, name: str, hold_ticks: int | None = None, check: bool = False,
            state: str | None = None) -> dict:
        """Press a key, the way vanilla's own keyboard handler does.

        The last input a mod could ship and not test. `cmd` reaches the server, `click` drives a GUI
        widget, `use` and `mine` reach the world; a feature bound to a key had no call to make. The
        seams this covers all compile and all pass every headless test: a mapping registered in the
        wrong category, bound to a key something else already owns, or polled from the wrong bus.

        `name` takes vanilla's spelling (`key.keyboard.v`) or just `v`.

        Returns `boundTo`, every mapping the key currently owns. **An empty list is the finding** -
        it means the press reached nothing, which is otherwise indistinguishable from one that
        worked.
        """
        # holdTicks is OMITTED rather than sent as null, this client's convention throughout: a
        # null makes has() true on the other side while the value is JsonNull, and getAsInt throws.
        # state "down" / "up": press and leave down, or release. The bridge answers one request at
        # a time, so a hold blocks everything else; down + other verbs + up is how to act with a
        # key held (a screenshot with Shift down).
        return self.request(verb="key", name=name, check=check,
                            **({} if hold_ticks is None else {"holdTicks": hold_ticks}),
                            **({} if state is None else {"state": state}))

    def mine(self, timeout_ms: int | None = None) -> dict:
        """Hold left mouse on whatever the crosshair is on, until it breaks or the time runs out.

        This is the verb `click` is not. `click` and `cursor` drive a GUI that is already open and
        refuse when none is, so before this existed nothing about breaking a block was reachable
        from outside: tool speed, durability, drops, dig progress, or simply "did it go".

        Drives MultiPlayerGameMode's destroy loop once per client tick, following the crosshair the
        way a held mouse button does. It does NOT hold the attack binding: Minecraft.tick gates a
        held attack on the mouse being grabbed, and this bridge never grabs it, so that path mines
        nothing. The miss timer and the swing animation are skipped with it - neither affects
        whether a block breaks, but do not read a timing from here as proof the vanilla input path
        ran. The dig is always stopped, including when this raises.

        Returns the block that was there, the block there now, what was held, whether it broke, and
        how long the button was down. `broke` compares the block against what was there rather than
        against air, because a block can break into another block.

        In creative everything breaks instantly whatever is held, so a caller measuring a tool wants
        survival first.
        """
        # The key is OMITTED rather than sent as null, this client's convention throughout: a null
        # makes has() true on the other side while the value is JsonNull, and getAsInt throws on it.
        return self.request(verb="mine",
                            **({} if timeout_ms is None else {"timeoutMs": timeout_ms}))

    def use(self, offhand: bool = False, target: str = "auto",
            wait_ms: int | None = None) -> dict:
        """Right-click: use what is held, the way a player would.

        This is how a GUI gets OPENED. `click` and `cursor` drive a screen that is already up and
        refuse when none is; before this verb existed the only way in was synthesizing an OS-level
        mouse event, which needs the game window foregrounded and silently does nothing when it is
        not.

        `target="auto"` mirrors vanilla: whatever the crosshair is on wins, and the item in the air
        is the fallback. `target="item"` forces the item, which is what a book wants while standing
        in front of something interactive - otherwise the block wins and you get a reply about the
        wrong thing.

        A container's screen arrives a tick or two later, on a packet, so this WAITS for one rather
        than sampling once - `wait_ms` caps that (0 to skip it). Without the wait every chest,
        furnace and MenuProvider machine reported no screen on a use that worked perfectly.

        Gate on `openedScreen`, not on `consumed`. An item can consume the action and open nothing,
        and the reply names `held` and `heldName` so an empty or wrong hotbar slot is
        distinguishable from an item that opened nothing - from the outside those look identical,
        and telling them apart is most of why this verb reports as much as it does.
        """
        # The key is OMITTED rather than sent as null, which is this client's convention
        # (see `screen`). Sending null makes `has("waitMs")` true on the other side while the
        # value is JsonNull, and the mod threw UnsupportedOperationException on it.
        return self.request(verb="use", offhand=offhand, target=target,
                            **({} if wait_ms is None else {"waitMs": wait_ms}))

    def screenshot(self, name: str | None = None,
                   width: int | None = None, height: int | None = None) -> dict:
        """Capture, optionally at an exact size.

        Naming a size resizes the window for the moment of the capture and puts it back, because the
        scene has to be drawn at that size: there is no way to render the level into an offscreen
        target on demand. The window visibly changes shape while it happens.

        With a GUI open, that resize lays the screen out again and can change the GUI scale with it,
        so the reply adds `guiRelayout` and both layouts (`screenBefore`, `screenAtCapture`).
        Coordinates measured off such an image do not apply to the live screen, and the two layouts
        are not related by a scale - widgets move relative to each other. Ask `screen` for widget
        bounds instead; those are always in the live layout.
        """
        payload: dict = {"verb": "screenshot"}
        if name:
            payload["name"] = name
        if width is not None or height is not None:
            payload["width"], payload["height"] = width, height
        return self.request(**payload)

    def ping(self, check_protocol: bool = True, expect_instance: str | None = None) -> dict:
        """Handshake, the version check, and optionally an identity check.

        A mod older than this client has no `protocol` field at all, which is itself the answer:
        anything without one predates the field and cannot be speaking version 1.

        `expect_instance` guards against the failure this whole handshake exists for: two clients of
        the same Minecraft version on one machine are otherwise indistinguishable, and a verifier
        that reaches the wrong one reports a clean pass about the wrong world.
        """
        reply = self.request(verb="ping")
        if expect_instance is not None:
            actual = reply.get("gameDir")
            if actual is None:
                raise DevBridgeError(
                    f"cannot check the instance: the mod on port {self.port} reported no gameDir. "
                    f"A dedicated server has none, and a client older than this check does not send "
                    f"one."
                )
            # A directory that does not exist is a typo in the argument, not a wrong game. Saying
            # "wrong game" there blames the thing that is behaving correctly and sends whoever reads
            # it looking in the wrong place.
            if not Path(expect_instance).is_dir():
                raise DevBridgeError(
                    f"--expect-instance names a directory that does not exist: {expect_instance}. "
                    f"The game on port {self.port} is running out of {actual}."
                )
            if Path(actual).resolve() != Path(expect_instance).resolve():
                raise DevBridgeError(
                    f"wrong game on port {self.port}: expected {expect_instance}, but this is "
                    f"{actual} running world {reply.get('worldName')!r}. Nothing else in the reply "
                    f"would have told you."
                )
        if check_protocol:
            theirs = reply.get("protocol")
            if theirs != PROTOCOL_VERSION:
                described = theirs if theirs is not None else "a version predating the field"
                raise DevBridgeError(
                    f"protocol mismatch: this client speaks {PROTOCOL_VERSION}, the mod on port "
                    f"{self.port} speaks {described}. They ship from the same repo, so one of them "
                    f"is stale: rebuild the jar, or reinstall gamebridge from the same commit."
                )
        return reply

    def stop(self) -> dict:
        return self.request(verb="stop")
