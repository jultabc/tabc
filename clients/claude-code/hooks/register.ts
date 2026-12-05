import type { Register } from "claude-code";
import * as core from "./core";

type Engine = Parameters<Parameters<Parameters<Register>[0]>[1]>[0];
type Slot = {
    id: string;
    state: core.State;
    working: boolean;
    shown: string | undefined;
};

const PLUGIN = "tabc-push";
const COMMAND = "tabc-node";
const TOOL = "set_node";
const TOOL_NAME = `mcp__${PLUGIN}__${TOOL}`;

const slots = new Map<string, Slot>();
let tabc = "tabc";

async function slotOf($: Engine): Promise<Slot> {
    const id = await $.session.id();
    const found = slots.get(id);
    if (found !== undefined) return found;
    const saved = await $.store.get(storeKey(id));
    const made: Slot = {
        id,
        state: core.initial(typeof saved === "string" ? saved : undefined),
        working: false,
        shown: undefined,
    };
    slots.set(id, slots.get(id) ?? made);
    return slots.get(id) as Slot;
}

function storeKey(id: string): string {
    return `node:${id}`;
}

function say($: Engine, slot: Slot, text: string | undefined): void {
    const line = text === undefined ? undefined : `${PLUGIN}: ${text}`;
    if (line === slot.shown) return;
    slot.shown = line;
    $.ui.status(line);
}

async function chooseNode($: Engine, raw: string): Promise<string> {
    const name = raw.trim();
    if (!core.isNodeName(name)) return `Usage: /${COMMAND} <node name>`;
    const slot = await slotOf($);
    await $.store.set(storeKey(slot.id), name);
    slot.state = core.setNode(slot.state, name);
    say($, slot, undefined);
    await helper($, slot);
    const s = slot.state;
    if (s.node !== name) return `${PLUGIN}: the node changed in the meantime`;
    if (s.unsupported !== undefined)
        return `${PLUGIN}: node set to ${name} but stopped: ${s.unsupported}. ${core.adviceFor(s.unsupported)}`;
    if (s.sample === undefined)
        return `${PLUGIN}: node set to ${name} but the check failed. It is retried every 5 minutes.`;
    return `${PLUGIN}: this session receives mail for ${name} (${s.sample.unread} unread).`;
}

async function helper($: Engine, slot: Slot): Promise<boolean> {
    const node = slot.state.node;
    const pick = slot.state.pick;
    if (node === undefined) return false;
    let result: core.HelperResult;
    try {
        const ran = await $.process.run(
            [tabc, ...core.statusArgs(node)],
            { timeoutMs: core.HELPER_TIMEOUT_MS },
        );
        result = core.classifyHelper(ran);
    } catch (err) {
        result = core.classifyRunError(String(err));
    }
    const step = core.applyHelper(slot.state, node, pick, result);
    slot.state = step.state;
    const current = node === slot.state.node && pick === slot.state.pick;
    if (result.kind !== "ok" && current)
        say(
            $,
            slot,
            `${result.kind === "unsupported" ? "stopped" : "check failed"}: ${result.reason.slice(0, core.REASON_CHARS)}`,
        );
    else if (step.fresh) say($, slot, undefined);
    return step.fresh;
}

async function readMarker($: Engine, slot: Slot): Promise<boolean> {
    const s = slot.state;
    if (s.node === undefined || s.unsupported !== undefined) return false;
    if (s.sample === undefined) return s.backoff ? false : helper($, slot);
    let found: core.Marker | undefined;
    try {
        found = core.parseMarker(await $.fs.read(s.sample.marker));
    } catch {
        found = undefined;
    }
    const step = core.applyMarker(slot.state, s.node, s.pick, found);
    slot.state = step.state;
    if (step.needHelper) return slot.state.backoff ? false : helper($, slot);
    return step.fresh;
}

async function submit($: Engine, text: string): Promise<core.Outcome> {
    try {
        const entered = await $.prompt.submit({ text });
        return entered.drop === undefined && typeof entered.text === "string"
            ? "accepted"
            : "dropped";
    } catch {
        return "unknown";
    }
}

async function notice($: Engine, slot: Slot): Promise<void> {
    if (!core.shouldNotice(slot.state)) return;
    const text = core.noticeText(slot.state);
    slot.state = core.startAlert(slot.state);
    const outcome = await submit($, text);
    slot.state = core.finishNotice(slot.state, outcome);
}

async function alert($: Engine, slot: Slot): Promise<void> {
    if (core.isHeld(slot.state) && !slot.state.busy)
        say(
            $,
            slot,
            `${slot.state.sample?.unread} unread. Already announced and unchanged, so not injected again (a new mail injects it)`,
        );
    if (!core.shouldAlert(slot.state)) return;
    const text = core.alertText(slot.state);
    slot.state = core.startAlert(slot.state);
    const outcome = await submit($, text);
    slot.state = core.finishAlert(slot.state, outcome);
    if (outcome !== "accepted" && slot.state.restTries >= core.TRIES_PER_REST)
        say($, slot, `injecting the alert failed ${core.TRIES_PER_REST} times`);
}

async function guarded(
    $: Engine,
    slot: Slot,
    work: () => Promise<void>,
): Promise<void> {
    if (slot.working) return;
    slot.working = true;
    try {
        await work();
    } catch (err) {
        say($, slot, String(err).slice(0, core.ERROR_CHARS));
    } finally {
        slot.working = false;
    }
}

async function tick($: Engine): Promise<void> {
    const slot = await slotOf($);
    await guarded($, slot, async () => {
        const fresh = await readMarker($, slot);
        await notice($, slot);
        if (fresh) await alert($, slot);
    });
}

async function recheck($: Engine): Promise<void> {
    const slot = await slotOf($);
    await guarded($, slot, async () => {
        await helper($, slot);
        await notice($, slot);
    });
}

async function startSession($: Engine): Promise<void> {
    const id = await $.session.id();
    slots.delete(id);
    const slot = await slotOf($);
    await $.command.register({
        name: COMMAND,
        description:
            "Set the tabc node this session receives mail for (tabc-push)",
    });
    await $.tool.register({
        name: TOOL,
        description:
            "Sets the tabc node this Claude session receives mail for. tabc-push then wakes this session when that node has unread mail. Call once per session with your own node name (for example alice).",
        inputSchema: {
            type: "object",
            properties: {
                node: {
                    type: "string",
                    description: "tabc node id of this session",
                },
            },
            required: ["node"],
        },
        isDeferred: false,
    });
    if (slot.state.node === undefined)
        say($, slot, `no node set: /${COMMAND} <name>`);
    await recheck($);
    $.clock.every(core.CHECK_MS, () => tick($));
    $.clock.every(core.RECHECK_MS, () => recheck($));
}

async function endSession($: Engine): Promise<void> {
    slots.delete(await $.session.id());
}

async function onTurn($: Engine, starting: boolean): Promise<void> {
    const slot = await slotOf($);
    slot.state = starting
        ? core.turnStart(slot.state)
        : core.turnComplete(slot.state);
}

export const register: Register = (on, options) => {
    if (typeof options.tabc === "string" && options.tabc !== "")
        tabc = options.tabc;

    on("session.start", async ($, e, next) => {
        const result = await next(e);
        await startSession($);
        return result;
    });

    on("session.end", async ($, e, next) => {
        await endSession($);
        return next(e);
    });

    on("command.run", { command: COMMAND }, async ($, e) => ({
        text: await chooseNode($, e.args),
    }));

    on("tool.run", { tool: TOOL_NAME }, async ($, e) => {
        const node = (e as { node?: unknown }).node;
        return {
            result: await chooseNode($, typeof node === "string" ? node : ""),
        };
    });

    on("turn.start", async ($, e, next) => {
        if (e.agentId === undefined) await onTurn($, true);
        return next(e);
    });

    on("turn.complete", async ($, e, next) => {
        if (e.agentId === undefined) await onTurn($, false);
        return next(e);
    });
};
