import {
    mkdtempSync,
    readFileSync,
    writeFileSync,
    copyFileSync,
} from "node:fs";
import { tmpdir } from "node:os";
import { join, dirname } from "node:path";
import { fileURLToPath } from "node:url";

const here = join(dirname(fileURLToPath(import.meta.url)), "..", "hooks");
const work = mkdtempSync(join(tmpdir(), "tabc-push-"));
copyFileSync(join(here, "core.ts"), join(work, "core.ts"));
writeFileSync(
    join(work, "register.ts"),
    readFileSync(join(here, "register.ts"), "utf8").replace(
        'from "./core";',
        'from "./core.ts";',
    ),
);
const { register } = await import(join(work, "register.ts"));
const hooks: Record<string, Function> = {};
const on = (ev: string, a: any, b?: any) => {
    hooks[ev] = b ?? a;
};
register(on as any, { tabc: "tabc" } as any);
const markers: Record<string, string> = {
    "/m/ann": "v4 b1 8 1 [dm] 1 unread · from: zed\n",
    "/m/bob": "v4 b1 3 0 [dm] 0\n",
};
const store: Record<string, unknown> = {};
const submitted: string[] = [];
const timers: Function[] = [];
function engine(id: string) {
    return {
        session: { id: async () => id },
        store: {
            get: async (k: string) => store[k],
            set: async (k: string, v: unknown) => {
                store[k] = v;
            },
        },
        ui: { status: (_t: unknown) => {} },
        command: { register: async () => {} },
        tool: { register: async () => {} },
        clock: {
            every: (_ms: number, f: Function) => {
                timers.push(f);
            },
        },
        fs: {
            read: async (p: string) =>
                markers[p] ?? Promise.reject(new Error("no file")),
        },
        process: {
            run: async (argv: string[]) => {
                const node = argv.find((a) => a.startsWith("--node="))?.slice("--node=".length);
                const unread = node === "ann" || node === "cy" ? 1 : 0;
                return {
                    exitCode: 0,
                    stdout: JSON.stringify({
                        status: "ok",
                        marker: `/m/${node}`,
                        boot: "b1",
                        seq: 7,
                        unread,
                    }),
                };
            },
        },
        prompt: {
            submit: async ({ text }: { text: string }) => {
                submitted.push(`${id}: ${text}`);
                return { text };
            },
        },
    };
}
const A = engine("A"),
    B = engine("B");
const next = async (e: any) => e;
await hooks["session.start"](A, {}, next);
await hooks["session.start"](B, {}, next);
await hooks["tool.run"](A, { node: "ann" }, next);
await hooks["tool.run"](B, { node: "bob" }, next);
for (const t of timers) await t();
for (const t of timers) await t();
console.log(JSON.stringify(submitted));
const ok =
    submitted.length === 1 &&
    submitted[0].startsWith("A: ") &&
    submitted[0].includes("node ann");
console.log(ok ? "PASS two sessions do not mix" : "FAIL two sessions mixed");

// a node whose marker file is not on this machine (tabd runs elsewhere)
const C = engine("C");
const runs: string[] = [];
const run = C.process.run;
C.process.run = async (argv: string[]) => {
    runs.push(argv.join(" "));
    return run(argv);
};
const first = timers.length;
await hooks["session.start"](C, {}, next);
await hooks["tool.run"](C, { node: "cy" }, next);
const tickC = timers[first];
for (let i = 0; i < 10; i++) await tickC();
const remoteOk =
    runs.length === 3 &&
    submitted.filter((t) => t.startsWith("C: ") && t.includes("node cy")).length === 1;
console.log(
    `${remoteOk ? "PASS" : "FAIL"} no marker file: 10 ticks ask tabd 2 times and alert once — runs ${runs.length}`,
);
process.exit(ok && remoteOk ? 0 : 1);
