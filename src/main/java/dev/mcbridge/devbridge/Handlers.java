package dev.mcbridge.devbridge;

import com.google.gson.JsonObject;
import java.util.List;
import java.util.concurrent.CompletableFuture;
import java.util.concurrent.CopyOnWriteArrayList;
import java.util.concurrent.TimeUnit;
import net.minecraft.SharedConstants;
import net.minecraft.commands.CommandSource;
import net.minecraft.commands.CommandSourceStack;
import net.minecraft.network.chat.Component;
import net.minecraft.server.MinecraftServer;
import net.minecraft.server.level.ServerPlayer;
import net.neoforged.fml.ModList;

/**
 * What the verbs do, and the two threads they have to do it on.
 *
 * <p><b>Commands run on the server thread.</b> Executing one straight off the socket thread races
 * every tick in flight and will eventually corrupt a chunk. Each one is queued with
 * {@code server.execute} and the socket thread waits on a future.
 *
 * <p><b>Screenshots run on the client render thread</b>, and only once a frame has been drawn. That
 * lives in {@link ClientHandlers} so this class stays loadable on a dedicated server, where the
 * client classes do not exist at all. Touching {@code Minecraft} from here would crash a server the
 * moment the class was verified.
 */
final class Handlers {

    /**
     * The wire protocol's version, reported by {@code ping}.
     *
     * <p>Bump this when a change would make an older client wrong rather than merely unaware: a verb
     * or field that is renamed, removed, or changes meaning. Adding a verb or a reply field does not
     * count, because a client that has never heard of it carries on working.
     *
     * <p>The client keeps the same number in {@code gamebridge/gamebridge/devbridge.py} and
     * {@code check_invariants.sh} fails the build if the two drift. That check is the reason the
     * client lives in this repo: before it did, three verbs and two ping fields were added here with
     * nothing to notice that the client could not speak them.
     *
     * <p>It went to 3 and then 4 in this branch before being put back. {@code mine}, {@code key} and
     * {@code screen}'s {@code filter} are all additive: nothing an older client already sends
     * changed meaning, so by the rule above none of them earns a bump, and bumping anyway would have
     * hard-failed every installed client for no semantic change. Recorded because the mistake was
     * made twice in one branch by the person who wrote the rule.
     *
     * <p><b>2</b> - {@code click}'s {@code handled} changed meaning. It was {@code mouseClicked}'s
     * return alone; it is now that or {@code mouseReleased}, so a click taken on release reports
     * true where it used to report false. Everything else since 1 was additive and would not have
     * moved this on its own. Applying the rule to a field whose type and name did not change is the
     * whole point of having it: a client reading the old meaning is quietly wrong rather than
     * broken, which is the failure this number exists to make loud.
     */
    // 3: a client answers before a world exists. Three things changed meaning at once, and the
    // bump is for the second and third rather than for the added `world` field.
    //   - `side` gained a third value, "client", where it only ever said dedicated or integrated.
    //   - `worldName` can be "" instead of always naming a loaded world.
    //   - A successful ping no longer implies a world exists at all.
    // The rule above says to bump when a field changes meaning, and this is precisely the case it
    // is for: a 0.5.0 client passes the handshake against this mod and is then QUIETLY WRONG -
    // its `launch --wait --world X` returns success at the title screen. Refusing the handshake
    // is the louder and better failure.
    static final int PROTOCOL_VERSION = 3;

    private Handlers() {
    }

    static JsonObject dispatch(JsonObject request, MinecraftServer server) throws Exception {
        String verb = request.has("verb") ? request.get("verb").getAsString() : "";
        return switch (verb) {
            case "ping" -> ping(server);
            case "cmd" -> server == null
                ? error("no world is loaded, and a command needs one. The client verbs "
                    + "(screen, click, key, cursor, screenshot) work without a world; use them "
                    + "to get into a world first.")
                : command(server, request.get("command").getAsString(),
                    request.has("player") ? request.get("player").getAsString() : null);
            case "screenshot" -> screenshot(request, server);
            case "hud" -> ClientHandlers.hud(server,
                !request.has("show") || request.get("show").getAsBoolean());
            case "input" -> ClientHandlers.input(server,
                !request.has("enabled") || request.get("enabled").getAsBoolean());
            case "pause" -> ClientHandlers.pause(server,
                !request.has("enabled") || request.get("enabled").getAsBoolean());
            case "screen" -> ClientHandlers.screen(server,
                request.has("open") ? request.get("open").getAsBoolean() : null,
                request.has("filter") ? request.get("filter").getAsString() : null,
                request.has("slots") && request.get("slots").getAsBoolean());
            case "cursor" -> ClientHandlers.cursor(server,
                request.get("x").getAsDouble(), request.get("y").getAsDouble());
            case "click" -> ClientHandlers.click(server,
                request.get("x").getAsDouble(), request.get("y").getAsDouble(),
                request.has("button") ? request.get("button").getAsInt() : 0,
                // GLFW modifier bits: 1 Shift, 2 Control, 4 Alt. Container screens read Shift from
                // the click event itself, so this is what makes a Shift-click a quick move.
                request.has("modifiers") ? request.get("modifiers").getAsInt() : 0);
            case "type" -> ClientHandlers.type(server, request.get("text").getAsString());
            case "use" -> ClientHandlers.use(server,
                request.has("offhand") && request.get("offhand").getAsBoolean(),
                request.has("target") ? request.get("target").getAsString() : "auto",
                // NULL-SAFE, not just present-safe. A field sent as null makes has() true
                // while the value is JsonNull, and getAsInt() on that throws.
                request.has("waitMs") && !request.get("waitMs").isJsonNull()
                    ? request.get("waitMs").getAsInt() : null);
            case "mine" -> ClientHandlers.mine(server,
                request.has("timeoutMs") && !request.get("timeoutMs").isJsonNull()
                    ? request.get("timeoutMs").getAsInt() : null);
            case "key" -> ClientHandlers.key(server,
                request.get("name").getAsString(),
                request.has("holdTicks") && !request.get("holdTicks").isJsonNull()
                    ? request.get("holdTicks").getAsInt() : null,
                request.has("check") && request.get("check").getAsBoolean(),
                request.has("state") && !request.get("state").isJsonNull()
                    ? request.get("state").getAsString() : null);
            case "look" -> ClientHandlers.look(server);
            case "stop" -> stop(server);
            // An unknown verb fails loudly. Silently accepting a typo is the worst outcome for a
            // tool whose entire job is reporting what happened.
            default -> error("unknown verb: '" + verb + "'");
        };
    }

    static JsonObject ok() {
        JsonObject reply = new JsonObject();
        reply.addProperty("ok", true);
        return reply;
    }

    static JsonObject error(String message) {
        JsonObject reply = new JsonObject();
        reply.addProperty("ok", false);
        reply.addProperty("error", message);
        return reply;
    }

    private static JsonObject ping(MinecraftServer server) {
        JsonObject reply = ok();
        reply.addProperty("protocol", PROTOCOL_VERSION);
        reply.addProperty("side", server == null
            ? "client" : server.isDedicatedServer() ? "dedicated" : "integrated");
        reply.addProperty("mcVersion", SharedConstants.getCurrentVersion().name());
        reply.addProperty("hasClient", ClientHandlers.available(server));

        // NEW FIELD, and the one a caller waiting for a world should read. On a client the socket
        // now opens at startup, so answering `ping` no longer means a world exists - it means the
        // game is up. Adding a field is backwards compatible, so the protocol version does not
        // move; a client that has never heard of `world` behaves exactly as it did.
        reply.addProperty("world", server != null);

        // WHICH GAME THIS IS, not just what kind. Two Minecraft 26.1.2 clients on one machine are
        // indistinguishable from the fields above, and that is not hypothetical: a pack's verifier
        // once connected to another project's dev client and reported a clean pass about the wrong
        // world. A caller that can name what it expected can now check it got that.
        reply.addProperty("worldName",
            server == null ? "" : server.getWorldData().getLevelName());
        reply.addProperty("mods", ModList.get().size());

        // Whether this client will answer while you are looking at something else, whether the
        // mouse is yours, and which directory it is running out of.
        ClientHandlers.describe(reply, server);
        return reply;
    }

    /**
     * A capture, at the window's size or at one the caller names.
     *
     * <p>Both dimensions or neither: naming one is almost always a mistake, and silently ignoring
     * it would produce a picture of the wrong shape with nothing to say why.
     */
    private static JsonObject screenshot(JsonObject request, MinecraftServer server)
            throws Exception {
        String name = request.has("name") ? request.get("name").getAsString() : null;
        boolean hasWidth = request.has("width");
        boolean hasHeight = request.has("height");
        if (hasWidth != hasHeight) {
            return error("screenshot needs both width and height, or neither");
        }
        if (!hasWidth) {
            return ClientHandlers.screenshot(server, name);
        }
        return ClientHandlers.screenshot(server, name,
            request.get("width").getAsInt(), request.get("height").getAsInt());
    }

    /** By name, or the only player online when asked for {@code "@s"} or an empty name. */
    private static ServerPlayer findPlayer(MinecraftServer server, String name) {
        List<ServerPlayer> players = server.getPlayerList().getPlayers();
        if (name.isBlank() || name.equals("@s") || name.equals("@p")) {
            return players.isEmpty() ? null : players.get(0);
        }
        for (ServerPlayer player : players) {
            if (player.getGameProfile().name().equalsIgnoreCase(name)) {
                return player;
            }
        }
        return null;
    }

    private static JsonObject stop(MinecraftServer server) {
        boolean hasClient = ClientHandlers.available(server);
        JsonObject reply = ok();
        reply.addProperty("quits", hasClient);

        // Queued rather than called, so the reply is written before anything starts closing.
        //
        // ON A CLIENT THIS MUST QUIT THE GAME, not just halt the server. Halting alone leaves the
        // client at the title screen still holding the world's file locks, so the next launch fails
        // with "another process has locked a portion of the file" - which reads as a corrupt save
        // rather than as a process nobody shut down, two runs later and nowhere near the cause.
        //
        // halt() first, then quit. halt(false) does not block, so it hands the server thread its own
        // shutdown - which is what saves the world - while the client is still alive to run it. The
        // client's run loop only ends after that work drains. Verified by stopping a world with a
        // block placed in it and finding the block still there on the next launch; the ordering is
        // load-bearing rather than incidental.
        if (hasClient && server == null) {
            // No world to save and no server thread to queue onto. quit() already hands itself to
            // the client thread, so calling it from here is safe; the ordering note below is about
            // shutting a world down cleanly, and with no world there is nothing to order.
            ClientHandlers.quit();
        } else if (hasClient) {
            server.execute(() -> {
                server.halt(false);
                ClientHandlers.quit();
            });
        } else {
            server.execute(() -> server.halt(false));
        }
        return reply;
    }

    /**
     * Run one command and return what it printed.
     *
     * <p>Output is the reason this is worth having over "run it and hope": the reply carries whatever
     * the command would have shown a player, so a tool can tell a placed structure from a silent
     * failure. Collecting it needs a {@link CommandSource} that keeps messages instead of the default
     * that drops them on the floor.
     */
    /**
     * What the command reported, if it got as far as reporting anything.
     *
     * <p>Written on the server thread and read on the socket thread after the future completes, so
     * the fields are volatile rather than plain: the future's completion is the only thing ordering
     * the two, and it orders the write of {@code done} rather than these.
     */
    private static final class Outcome {
        private volatile boolean executed;
        private volatile boolean success;
        private volatile int result;

        void set(boolean commandSucceeded, int commandResult) {
            this.success = commandSucceeded;
            this.result = commandResult;
            // Last, so a reader that sees `executed` sees the other two set.
            this.executed = true;
        }
    }

    private static JsonObject command(MinecraftServer server, String command, String playerName)
            throws Exception {
        List<String> messages = new CopyOnWriteArrayList<>();
        Outcome outcome = new Outcome();
        CommandSource sink = new CommandSource() {
            @Override
            public void sendSystemMessage(Component message) {
                messages.add(message.getString());
            }

            @Override
            public boolean acceptsSuccess() {
                return true;
            }

            @Override
            public boolean acceptsFailure() {
                return true;
            }

            @Override
            public boolean shouldInformAdmins() {
                return false;   // no need to broadcast tooling to anybody who happens to be online
            }
        };

        CompletableFuture<Void> done = new CompletableFuture<>();
        server.execute(() -> {
            try {
                // NOT withSuppressedOutput(): that is exactly the switch that would stop the
                // messages this method exists to collect. The server's createCommandSourceStack
                // already carries LevelBasedPermissionSet.OWNER, so no permission call is needed.
                //
                // AS A PLAYER WHEN ASKED, and this is not a nicety. The console's stack has no entity
                // and sits at world spawn, so `@s` matches nothing and `~` is spawn-relative. A
                // function ending in `tp @s` then places everything correctly and silently fails to
                // move the camera, which reads as the command having half-worked.
                //
                // BUT ALWAYS FROM THE SERVER'S STACK, borrowing only the player's entity, dimension,
                // position and rotation. ServerPlayer.createCommandSourceStack() builds with
                // `this.permissions()`, which in a world without cheats is level 0, and Brigadier
                // hides commands a source cannot run - so `time set noon` came back as "Unknown or
                // incomplete command", pointing at the syntax of a command that exists. The tool's
                // own advice is to pass a player, so the fix for one problem silently caused a worse
                // one, and only in worlds with cheats off, which is why it survived a session of use
                // in a world with them on.
                //
                // The dimension is not optional either: the console stack sits in the respawn
                // dimension, so a player in the Nether would otherwise have `~` resolved against the
                // overworld.
                CommandSourceStack stack = server.createCommandSourceStack();
                if (playerName != null) {
                    ServerPlayer player = findPlayer(server, playerName);
                    if (player == null) {
                        done.completeExceptionally(
                            new IllegalArgumentException("no player named '" + playerName + "'"));
                        return;
                    }
                    stack = stack.withEntity(player)
                        .withLevel(player.level())
                        .withPosition(player.position())
                        .withRotation(player.getRotationVector());
                }
                // The result, which performPrefixedCommand otherwise drops on the floor.
                // ExecutionCommandSource.resultConsumer() routes every execution through the
                // source's own callback, so attaching one here is enough. The EMPTY callback
                // performCommand passes to queueInitialCommandExecution looks like it would defeat
                // this and does not: that one is the top frame's return callback, a different thing.
                stack = stack.withSource(sink).withCallback(outcome::set);
                server.getCommands().performPrefixedCommand(stack, command.replaceFirst("^/", ""));
                done.complete(null);
            } catch (Throwable t) {
                done.completeExceptionally(t);
            }
        });
        done.get(30, TimeUnit.SECONDS);

        JsonObject reply = ok();
        reply.addProperty("output", String.join("\n", messages));
        // Three outcomes, not two. A command that never executed - one that failed to parse, or threw
        // a CommandSyntaxException, both of which send a message and skip the callback - is a
        // different thing from one that ran and reported failure, and a caller chasing a silent
        // no-op wants to know which it got. `ok` keeps meaning "the request was handled", as it does
        // for every other verb.
        reply.addProperty("executed", outcome.executed);
        reply.addProperty("success", outcome.executed && outcome.success);
        if (outcome.executed) {
            reply.addProperty("result", outcome.result);
        }
        return reply;
    }
}
