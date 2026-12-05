package dev.mcbridge.devbridge;

import com.google.gson.JsonObject;
import net.minecraft.server.MinecraftServer;

/**
 * The client-only verbs, behind a guard that never loads a client class on a server.
 *
 * <p><b>This class must not mention {@code Minecraft}.</b> A dedicated server has no client classes
 * at all, and the JVM resolves a method's types when it verifies the method - so a single reference
 * here would crash a server the moment {@code ping} touched this file. The actual capture lives in
 * {@link ScreenshotTaker}, the option tweaks in {@link ClientOptions} and the mouse lock in
 * {@link InputLock}, none of which are ever loaded until the check below has passed.
 *
 * <p>The check is {@code isDedicatedServer}, not an FML dist lookup. An integrated server exists
 * because a client started it, so the server already knows the answer and no loader API is involved.
 */
final class ClientHandlers {

    private ClientHandlers() {
    }

    static boolean available(MinecraftServer server) {
        // A null server means no world is loaded, and the socket only opens without one on a
        // client - DevBridge checks for client classes before opening early. So no world is not
        // no client; it is a client sitting at a menu, which is exactly when driving a GUI is
        // most useful and used to be impossible.
        return server == null || !server.isDedicatedServer();
    }

    static JsonObject screenshot(MinecraftServer server, String name) throws Exception {
        if (!available(server)) {
            // A clear refusal, not a hang. "There is no client here" is a far better answer than a
            // socket that never replies.
            return Handlers.error("no client on this side: a screenshot needs an integrated server, "
                + "and this is a dedicated one");
        }
        return ScreenshotTaker.take(name);
    }

    static JsonObject screenshot(MinecraftServer server, String name, int width, int height)
            throws Exception {
        if (!available(server)) {
            return Handlers.error("no client on this side: a screenshot needs an integrated server, "
                + "and this is a dedicated one");
        }
        if (width <= 0 || height <= 0) {
            return Handlers.error("width and height must both be positive, or omit both to capture "
                + "at whatever size the window already is");
        }
        return ScreenshotTaker.take(name, width, height);
    }

    /** Quit the game entirely. Only call after {@link #available} has passed. */
    static void quit() {
        ClientOptions.quit();
    }

    static JsonObject hud(MinecraftServer server, boolean show) throws Exception {
        if (!available(server)) {
            return Handlers.error("no client on this side: the HUD is a client thing");
        }
        return ScreenshotTaker.hud(show);
    }

    static JsonObject input(MinecraftServer server, boolean enabled) throws Exception {
        if (!available(server)) {
            return Handlers.error("no client on this side: there is no mouse to lock");
        }
        return InputLock.set(enabled);
    }

    static JsonObject screen(MinecraftServer server, Boolean open, String filter, boolean slots)
            throws Exception {
        if (!available(server)) {
            return Handlers.error("no client on this side: there are no screens on a server");
        }
        return open == null ? ScreenDriver.describe(filter, slots) : ScreenDriver.set(open);
    }

    static JsonObject cursor(MinecraftServer server, double x, double y) throws Exception {
        if (!available(server)) {
            return Handlers.error("no client on this side: there is no pointer to move");
        }
        return ScreenDriver.cursor(x, y);
    }

    static JsonObject click(MinecraftServer server, double x, double y, int button, int modifiers)
            throws Exception {
        if (!available(server)) {
            return Handlers.error("no client on this side: there is nothing to click");
        }
        return ScreenDriver.click(x, y, button, modifiers);
    }

    static JsonObject type(MinecraftServer server, String text) throws Exception {
        if (!available(server)) {
            return Handlers.error("no client on this side: there is no screen to type into");
        }
        return ScreenDriver.type(text);
    }

    static JsonObject use(MinecraftServer server, boolean offhand, String target, Integer waitMs)
            throws Exception {
        if (!available(server)) {
            return Handlers.error("no client on this side: a dedicated server has no hand to use "
                + "and no screen to open. Item use is a client action; over RCON, the nearest thing "
                + "is a command.");
        }
        return HandUse.use(offhand, target, waitMs);
    }

    static JsonObject mine(MinecraftServer server, Integer timeoutMs) throws Exception {
        if (!available(server)) {
            return Handlers.error("no client on this side: a dedicated server has no mouse to hold "
                + "and no crosshair to hold it at. Breaking a block from a server is `cmd` with "
                + "setblock, which is a different thing and does not exercise a tool.");
        }
        return Mining.mine(timeoutMs);
    }

    static JsonObject key(MinecraftServer server, String name, Integer holdTicks,
                          boolean checkOnly, String state) throws Exception {
        if (!available(server)) {
            return Handlers.error("no client on this side: a dedicated server has no keyboard. A "
                + "keybind is a client thing by definition - what it triggers may reach the server, "
                + "but the press cannot start there.");
        }
        return Keys.press(name, holdTicks, checkOnly, state);
    }

    static JsonObject look(MinecraftServer server) throws Exception {
        if (!available(server)) {
            return Handlers.error("no client on this side: a server has no camera and no crosshair. "
                + "Position, rotation, velocity and on-ground are reachable from either side with "
                + "cmd and 'data get entity <player>'");
        }
        return Sightline.look();
    }

    static JsonObject pause(MinecraftServer server, boolean enabled) throws Exception {
        if (!available(server)) {
            return Handlers.error("no client on this side: a dedicated server has no window to "
                + "lose focus and never pauses for one");
        }
        return ClientOptions.setPause(enabled);
    }

    /**
     * Stop the game pausing itself when its window loses focus, and stop a stray hand turning the
     * camera now that nothing pauses. Each half obeys its own system property. Silent on a
     * dedicated server, which has neither a window to lose focus nor a mouse to grab.
     */
    static void prepareForRemoteControl(MinecraftServer server, boolean keepTicking,
            boolean lockInput) {
        if (!available(server)) {
            return;
        }
        if (keepTicking) {
            ClientOptions.keepRunningUnfocused();
        }
        if (lockInput) {
            InputLock.lock();
        }
    }

    /**
     * Add whatever client state a caller would otherwise have to discover by timing out. Does
     * nothing on a dedicated server, where {@code hasClient} has already said as much.
     */
    static void describe(JsonObject reply, MinecraftServer server) {
        if (available(server)) {
            reply.addProperty("pauseOnLostFocus", ClientOptions.pausesOnLostFocus());
            reply.addProperty("inputLocked", InputLock.isLocked());
            reply.addProperty("gameDir", ClientOptions.gameDirectory());
        }
    }
}
