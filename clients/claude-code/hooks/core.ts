export const CHECK_MS = 2_000;
export const RECHECK_MS = 300_000;
export const STALE_CHECKS = 5;
export const REMOTE_POLL_CHECKS = 5;
export const HELPER_TIMEOUT_MS = 60_000;
export const TRIES_PER_REST = 3;
export const MARKER_VERSION = "v4";
export const REASON_CHARS = 40;
export const ERROR_CHARS = 60;
const NODE_NAME = /^[A-Za-z0-9_-]+$/;

export function isNodeName(name: string): boolean {
    return NODE_NAME.test(name);
}

export function statusArgs(node: string): string[] {
    return ["status", `--node=${node}`, "--lean"];
}

export type Sample = {
    node: string;
    marker: string;
    boot: string;
    seq: number;
    unread: number;
    ring: string;
};
export type Lean = {
    status: string;
    marker?: string;
    boot?: string;
    seq?: number;
    unread?: number;
    reason?: unknown;
};
export type Marker = {
    boot: string;
    seq: number;
    unread: number;
    ring: string;
};

export type State = {
    node: string | undefined;
    pick: number;
    sample: Sample | undefined;
    rest: number;
    restAlerted: boolean;
    restTries: number;
    inflightRest: number | undefined;
    busy: boolean;
    unchanged: number;
    missing: number;
    unsupported: string | undefined;
    noticed: boolean;
    heldUnread: number | undefined;
    backoff: boolean;
};

export type HelperRun = { exitCode: number; stdout: string };
export type HelperResult =
    | { kind: "ok"; lean: Lean }
    | { kind: "unsupported"; reason: string }
    | { kind: "failed"; reason: string };

export const NO_LEAN_FIELD = "no lean field";
export const CLI_USAGE_EXIT = 2;

export function initial(node: string | undefined): State {
    return {
        node,
        pick: 0,
        sample: undefined,
        rest: 1,
        restAlerted: false,
        restTries: 0,
        inflightRest: undefined,
        busy: false,
        unchanged: 0,
        missing: 0,
        unsupported: undefined,
        noticed: false,
        heldUnread: undefined,
        backoff: false,
    };
}

export function parseMarker(text: string): Marker | undefined {
    if (!text.endsWith("\n") || text.slice(0, -1).includes("\n"))
        return undefined;
    const parts = text.slice(0, -1).split(" ");
    if (parts.length < 5 || parts[0] !== MARKER_VERSION || parts[1] === "")
        return undefined;
    if (!/^\d+$/.test(parts[2]) || !/^\d+$/.test(parts[3])) return undefined;
    const ring = parts.slice(4).join(" ");
    if (ring === "") return undefined;
    return {
        boot: parts[1],
        seq: Number(parts[2]),
        unread: Number(parts[3]),
        ring,
    };
}

export function parseLean(stdout: string): Lean | undefined {
    try {
        const lean = JSON.parse(stdout) as Lean;
        if (
            typeof lean !== "object" ||
            lean === null ||
            typeof lean.status !== "string"
        )
            return undefined;
        if (lean.status !== "ok") return lean;
        return typeof lean.marker === "string" &&
            lean.marker !== "" &&
            typeof lean.boot === "string" &&
            /^\S+$/.test(lean.boot) &&
            isCount(lean.seq) &&
            isCount(lean.unread)
            ? lean
            : undefined;
    } catch {
        return undefined;
    }
}

function isCount(v: unknown): boolean {
    return Number.isInteger(v) && (v as number) >= 0;
}

export function newRest(s: State): State {
    return { ...s, rest: s.rest + 1, restAlerted: false, restTries: 0 };
}

export function setNode(s: State, node: string): State {
    return {
        ...newRest(s),
        node,
        pick: s.pick + 1,
        sample: undefined,
        unchanged: 0,
        missing: 0,
        unsupported: undefined,
        noticed: false,
        heldUnread: undefined,
        backoff: false,
    };
}

export function classifyRunError(message: string): HelperResult {
    return /timed? ?out/i.test(message)
        ? { kind: "failed", reason: "tabc status timed out" }
        : {
              kind: "unsupported",
              reason: `could not start the tabc command (${message.slice(0, REASON_CHARS)})`,
          };
}

export function classifyHelper(run: HelperRun): HelperResult {
    const lean = parseLean(run.stdout);
    if (lean === undefined)
        return run.exitCode === CLI_USAGE_EXIT
            ? { kind: "unsupported", reason: "tabc status --lean unknown" }
            : {
                  kind: "failed",
                  reason: `unreadable answer, exit ${run.exitCode}`,
              };
    if (lean.status === "ok") return { kind: "ok", lean };
    if (lean.status === "refused")
        return { kind: "unsupported", reason: String(lean.reason) };
    return { kind: "failed", reason: `${lean.status}: ${String(lean.reason)}` };
}

export type Step = { state: State; fresh: boolean };

export function applyHelper(
    s: State,
    node: string,
    pick: number,
    result: HelperResult,
): Step {
    if (node !== s.node || pick !== s.pick) return { state: s, fresh: false };
    if (result.kind === "failed")
        return { state: { ...s, backoff: true }, fresh: false };
    if (result.kind === "unsupported") {
        const same = s.unsupported === result.reason;
        return {
            state: {
                ...s,
                sample: undefined,
                unchanged: 0,
                unsupported: result.reason,
                noticed: same ? s.noticed : false,
                backoff: false,
            },
            fresh: false,
        };
    }
    const lean = result.lean;
    const before = s.sample;
    const order =
        before !== undefined &&
        before.boot === lean.boot &&
        before.marker === lean.marker
            ? compareSeq(before, lean.seq as number, lean.unread as number)
            : "higher";
    const next = applyLean(
        { ...s, unsupported: undefined, noticed: false, backoff: false },
        node,
        lean,
    );
    const ok =
        (order === "higher" || order === "same") &&
        next.sample !== undefined &&
        next.sample.marker === lean.marker &&
        next.sample.boot === lean.boot;
    return { state: next, fresh: ok };
}

export type Order = "lower" | "same" | "mismatch" | "higher";

export function compareSeq(
    sample: { seq: number; unread: number },
    seq: number,
    unread: number,
): Order {
    if (seq < sample.seq) return "lower";
    if (seq > sample.seq) return "higher";
    return unread === sample.unread ? "same" : "mismatch";
}

export function applyLean(s: State, node: string, lean: Lean): State {
    if (node !== s.node) return s;
    if (
        lean.status !== "ok" ||
        !lean.marker ||
        lean.boot === undefined ||
        lean.seq === undefined ||
        lean.unread === undefined
    )
        return s;
    const fresh: Sample = {
        node,
        marker: lean.marker,
        boot: lean.boot,
        seq: lean.seq,
        unread: lean.unread,
        ring: "",
    };
    if (s.sample === undefined || s.sample.boot !== fresh.boot)
        return {
            ...newRest(s),
            sample: fresh,
            unchanged: 0,
            heldUnread: undefined,
        };
    if (fresh.marker !== s.sample.marker || fresh.seq <= s.sample.seq)
        return { ...s, unchanged: 0 };
    return follow({ ...s, sample: fresh, unchanged: 0 });
}

export type MarkerStep = { state: State; needHelper: boolean; fresh: boolean };

export function applyMarker(
    s: State,
    node: string,
    pick: number,
    found: Marker | undefined,
): MarkerStep {
    if (node !== s.node || pick !== s.pick)
        return { state: s, needHelper: false, fresh: false };
    if (s.sample === undefined)
        return { state: s, needHelper: true, fresh: false };
    if (found === undefined || found.boot !== s.sample.boot) {
        const missing = s.missing + 1;
        return {
            state: { ...s, missing },
            needHelper: (missing - 1) % REMOTE_POLL_CHECKS === 0,
            fresh: false,
        };
    }
    if (s.missing !== 0) s = { ...s, missing: 0 };
    const order = compareSeq(s.sample, found.seq, found.unread);
    if (order === "mismatch")
        return { state: s, needHelper: true, fresh: false };
    if (order !== "higher") {
        const unchanged = s.unchanged + 1;
        const needHelper = unchanged >= STALE_CHECKS;
        return {
            state: { ...s, unchanged },
            needHelper,
            fresh: order === "same" && !needHelper,
        };
    }
    return {
        fresh: true,
        state: follow({
            ...s,
            sample: {
                ...s.sample,
                seq: found.seq,
                unread: found.unread,
                ring: found.ring,
            },
            unchanged: 0,
        }),
        needHelper: false,
    };
}

function follow(s: State): State {
    if (
        s.heldUnread === undefined ||
        s.sample === undefined ||
        s.sample.unread >= s.heldUnread
    )
        return s;
    return { ...s, heldUnread: s.sample.unread };
}

export function isHeld(s: State): boolean {
    return (
        s.sample !== undefined &&
        s.heldUnread !== undefined &&
        s.sample.unread > 0 &&
        s.sample.unread <= s.heldUnread
    );
}

export function shouldNotice(s: State): boolean {
    return (
        s.node !== undefined &&
        s.unsupported !== undefined &&
        !s.noticed &&
        !s.busy &&
        s.inflightRest === undefined &&
        s.restTries < TRIES_PER_REST
    );
}

export function finishNotice(s: State, outcome: Outcome): State {
    const rest = s.inflightRest;
    const cleared = { ...s, inflightRest: undefined };
    if (rest !== s.rest) return cleared;
    if (outcome === "accepted") return { ...cleared, noticed: true };
    return { ...cleared, restTries: s.restTries + 1 };
}

export function adviceFor(reason: string): string {
    if (/^HTTP 4\d\d$/.test(reason))
        return "The server refused this node's signature or permission. Check this node's key and registration (tabc register). tabc wait uses the same query and will not work either.";
    if (reason.includes("no /status"))
        return "tabd is older than 0.2.5. Upgrade tabd. tabc wait uses the same query and will not work either.";
    return "Run tabc wait for this node instead.";
}

export function noticeText(s: State): string {
    return `tabc-push stopped (node ${s.node}): ${s.unsupported}. ${adviceFor(s.unsupported ?? "")}`;
}

export function shouldAlert(s: State): boolean {
    return (
        s.node !== undefined &&
        s.sample !== undefined &&
        !s.busy &&
        s.inflightRest === undefined &&
        s.sample.unread > 0 &&
        !isHeld(s) &&
        !s.restAlerted &&
        s.restTries < TRIES_PER_REST
    );
}

export function startAlert(s: State): State {
    return { ...s, inflightRest: s.rest };
}

export type Outcome = "accepted" | "dropped" | "unknown";

export function finishAlert(s: State, outcome: Outcome): State {
    const rest = s.inflightRest;
    const cleared = { ...s, inflightRest: undefined };
    if (rest !== s.rest) return cleared;
    if (outcome === "accepted")
        return {
            ...cleared,
            restAlerted: true,
            heldUnread: s.sample === undefined ? undefined : s.sample.unread,
        };
    return { ...cleared, restTries: s.restTries + 1 };
}

export function turnStart(s: State): State {
    return { ...s, busy: true };
}

export function turnComplete(s: State): State {
    return { ...newRest(s), busy: false };
}

export function alertText(s: State): string {
    const sample = s.sample as Sample;
    return `tabc-push: ${sample.ring || `${sample.unread} unread`} (node ${sample.node}). Read it with tabc read.`;
}
