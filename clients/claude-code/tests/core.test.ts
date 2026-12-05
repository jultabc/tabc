import * as core from "../hooks/core.ts";

const fails: string[] = [];
function check(name: string, ok: boolean, detail: unknown = ""): void {
    if (!ok) fails.push(name);
    console.log(
        `${ok ? "PASS" : "FAIL"} ${name}${ok ? "" : ` — ${JSON.stringify(detail)}`}`,
    );
}

const LEAN = (seq: number, unread: number, boot = "b1"): core.Lean => ({
    status: "ok",
    marker: "/m/x",
    boot,
    seq,
    unread,
});
const MARK = (seq: number, unread: number, boot = "b1"): core.Marker => ({
    boot,
    seq,
    unread,
    ring: `[dm] ${unread} unread · from: zed`,
});

function started(node: string, seq: number, unread: number): core.State {
    return core.applyLean(core.initial(node), node, LEAN(seq, unread));
}

// marker format (wake_marker.parse_marker cases)
check(
    "2: a good line",
    JSON.stringify(
        core.parseMarker("v4 b1 7 2 [dm] 2 unread · from: zed\n"),
    ) ===
        JSON.stringify({
            boot: "b1",
            seq: 7,
            unread: 2,
            ring: "[dm] 2 unread · from: zed",
        }),
);
check(
    "2: two lines",
    core.parseMarker("v4 b1 7 2 r\nv4 b1 8 2 r\n") === undefined,
);
check("2: no newline", core.parseMarker("v4 b1 7 2 r") === undefined);
check("2: another version", core.parseMarker("v3 b1 7 2 r\n") === undefined);
check("2: a negative count", core.parseMarker("v4 b1 7 -1 r\n") === undefined);
check("2: not a number", core.parseMarker("v4 b1 x 2 r\n") === undefined);

// start policy: mail already waiting wakes once
let s = started("nina", 7, 1);
check("one waiting letter at start -> alert", core.shouldAlert(s));
check(
    "none waiting at start -> no alert",
    !core.shouldAlert(started("nina", 7, 0)),
);

// 3. accepted alert -> no second alert in the same rest
s = core.finishAlert(core.startAlert(s), "accepted");
check(
    "3: after an accepted alert, the same rest does not alert again",
    !core.shouldAlert(s),
);
s = core.applyMarker(s, "nina", s.pick, MARK(8, 2)).state;
check(
    "3: a second letter while the alert turn has not started yet is held to the next rest",
    !core.shouldAlert(s),
);

// 4. stale marker -> helper after STALE_CHECKS
let t = started("nina", 7, 0);
let need = false;
for (let i = 0; i < core.STALE_CHECKS; i++) {
    const step = core.applyMarker(t, "nina", t.pick, MARK(7, 0));
    t = step.state;
    need = step.needHelper;
}
check(`4: seq unchanged ${core.STALE_CHECKS} times -> helper`, need);

// 5. boot changes -> helper; the helper answer with a new boot starts a new rest and alerts what waits
t = started("nina", 7, 1);
t = core.finishAlert(core.startAlert(t), "accepted");
check(
    "5: a marker with another boot asks the helper",
    core.applyMarker(t, "nina", t.pick, MARK(1, 1, "b2")).needHelper,
);
t = core.applyLean(t, "nina", LEAN(1, 1, "b2"));
check(
    "5: the new boot is a new rest, the waiting letter alerts again",
    core.shouldAlert(t),
);

// helper answer older than the sample is not applied
t = core.applyMarker(started("nina", 7, 0), "nina", 0, MARK(9, 1)).state;
t = core.applyLean(t, "nina", LEAN(8, 0));
check(
    "a helper answer with a lower seq is dropped",
    t.sample?.seq === 9 && t.sample?.unread === 1,
);

// 7. no node -> nothing
check(
    "7: no node -> no alert, marker asks nothing",
    !core.shouldAlert(core.initial(undefined)),
);

// a result for another node is dropped
t = core.applyLean(core.initial("nina"), "zed", LEAN(7, 3));
check(
    "a helper answer for another node is not applied",
    t.sample === undefined,
);
t = core.setNode(started("nina", 7, 2), "olga");
check(
    "changing the node drops the sample",
    t.sample === undefined && t.node === "olga",
);

// 10. same rest, same seq: drop -> try again -> accepted
t = started("nina", 7, 1);
t = core.finishAlert(core.startAlert(t), "dropped");
check(
    "10: after a drop the same sample alerts again (no new seq needed)",
    core.shouldAlert(t),
);
t = core.finishAlert(core.startAlert(t), "accepted");
check("10: then accepted -> quiet", !core.shouldAlert(t));

// 11. unknown three times -> held in that rest -> turn.complete with the same seq -> once more
t = started("nina", 7, 1);
for (let i = 0; i < core.TRIES_PER_REST; i++)
    t = core.finishAlert(core.startAlert(t), "unknown");
check(
    `11: after ${core.TRIES_PER_REST} unknown results the rest holds`,
    !core.shouldAlert(t),
);
t = core.turnComplete(core.turnStart(t));
check("11: the next rest (same seq) alerts once more", core.shouldAlert(t));

// 12. letter during a turn -> not now -> at turn.complete it alerts if still unread, not if read
t = core.turnStart(started("nina", 7, 0));
t = core.applyMarker(t, "nina", t.pick, MARK(8, 1)).state;
check("12: a letter while busy does not alert", !core.shouldAlert(t));
check(
    "12: turn.complete with it still unread -> alert",
    core.shouldAlert(core.turnComplete(t)),
);
let read = core.applyMarker(t, "nina", t.pick, MARK(9, 0)).state;
check(
    "12: read during the turn -> no late alert after turn.complete",
    !core.shouldAlert(core.turnComplete(read)),
);

// 13. late result from rest A does not mark rest B
t = started("nina", 7, 1);
t = core.startAlert(t);
t = core.turnComplete(core.turnStart(t));
t = core.applyMarker(t, "nina", t.pick, MARK(8, 1)).state;
check(
    "13: while A is in flight, B waits (one at a time)",
    !core.shouldAlert(t),
);
t = core.finishAlert(t, "accepted");
check(
    "13: A accepted late does not mark B; B alerts",
    core.shouldAlert(t) && !t.restAlerted,
);

// no marker on this machine (tabd runs elsewhere): ask tabd every REMOTE_POLL_CHECKS ticks
{
    let r = started("nina", 7, 0);
    const asked: number[] = [];
    for (let i = 1; i <= 3 * core.REMOTE_POLL_CHECKS; i++) {
        const step = core.applyMarker(r, "nina", r.pick, undefined);
        r = step.state;
        if (step.needHelper) asked.push(i);
    }
    check(
        "remote: helper asked on the first miss, then every REMOTE_POLL_CHECKS",
        JSON.stringify(asked) ===
            JSON.stringify([1, 1 + core.REMOTE_POLL_CHECKS, 1 + 2 * core.REMOTE_POLL_CHECKS]),
        asked,
    );
    const got = core.applyHelper(r, "nina", r.pick, { kind: "ok", lean: LEAN(8, 1) });
    check(
        "remote: a helper answer with new mail is fresh and alerts",
        got.fresh && core.shouldAlert(got.state),
        got,
    );
    check(
        "remote: a helper answer keeps the miss count",
        got.state.missing === r.missing,
        got.state.missing,
    );
    const back = core.applyMarker(got.state, "nina", r.pick, MARK(8, 1));
    check(
        "a readable marker again resets the miss count",
        back.state.missing === 0 && back.fresh,
        back,
    );
    const odd = core.applyMarker(back.state, "nina", r.pick, MARK(9, 1, "b9"));
    check(
        "a marker of another boot counts as a miss",
        odd.needHelper && odd.state.missing === 1,
        odd,
    );
}

// one in flight at a time
t = core.startAlert(started("nina", 7, 1));
check("one alert in flight at a time", !core.shouldAlert(t));

// submit only on a sample confirmed this tick
const FAILED: core.HelperResult = { kind: "failed", reason: "x" };
{
    const u = started("nina", 7, 2);
    const miss = core.applyMarker(u, "nina", u.pick, undefined);
    const after = core.applyHelper(miss.state, "nina", u.pick, FAILED);
    check(
        "marker missing + helper failed -> not fresh",
        miss.needHelper && !miss.fresh && !after.fresh,
    );
    const boot = core.applyMarker(u, "nina", u.pick, MARK(9, 2, "b2"));
    const after2 = core.applyHelper(boot.state, "nina", u.pick, FAILED);
    check(
        "boot mismatch + helper failed -> not fresh",
        boot.needHelper && !boot.fresh && !after2.fresh,
    );
    let v = u;
    let last: core.MarkerStep | undefined;
    for (let i = 0; i < core.STALE_CHECKS; i++) {
        last = core.applyMarker(v, "nina", v.pick, MARK(7, 2));
        v = last.state;
    }
    check(
        "stale marker hands over to helper, not fresh by itself",
        last !== undefined && last.needHelper && !last.fresh,
    );
    check(
        "a good marker read is fresh",
        core.applyMarker(u, "nina", u.pick, MARK(8, 2)).fresh,
    );
    check(
        "a good helper answer is fresh",
        core.applyHelper(u, "nina", u.pick, { kind: "ok", lean: LEAN(8, 2) })
            .fresh,
    );
}

// helper answers
check(
    "old CLI (no --lean, usage exit) -> unsupported",
    core.classifyHelper({ exitCode: core.CLI_USAGE_EXIT, stdout: "" }).kind ===
        "unsupported",
);
check(
    "other unreadable answer -> failed",
    core.classifyHelper({ exitCode: 1, stdout: "Traceback" }).kind === "failed",
);
check(
    "refused no lean field -> unsupported",
    core.classifyHelper({
        exitCode: 2,
        stdout: JSON.stringify({
            status: "refused",
            reason: core.NO_LEAN_FIELD,
        }),
    }).kind === "unsupported",
);
check(
    "daemon error -> failed (retried)",
    core.classifyHelper({
        exitCode: 1,
        stdout: JSON.stringify({ status: "error", reason: "down" }),
    }).kind === "failed",
);
{
    const UNSUP: core.HelperResult = { kind: "unsupported", reason: "old" };
    let w = core.turnStart(started("nina", 7, 2));
    w = core.applyHelper(w, "nina", w.pick, UNSUP).state;
    check(
        "unsupported while busy keeps the node, no notice yet",
        w.node === "nina" && w.sample === undefined && !core.shouldNotice(w),
    );
    w = core.turnComplete(w);
    check("next idle -> notice once", core.shouldNotice(w));
    w = core.finishNotice(core.startAlert(w), "accepted");
    check("after the notice, quiet", !core.shouldNotice(w));
    w = core.applyHelper(w, "nina", w.pick, UNSUP).state;
    check("same reason again -> no second notice", !core.shouldNotice(w));
    w = core.applyHelper(w, "nina", w.pick, {
        kind: "ok",
        lean: LEAN(9, 1),
    }).state;
    check(
        "supported again -> notice cleared, alerts resume",
        w.unsupported === undefined && core.shouldAlert(w),
    );

    const a = started("nina", 7, 2);
    const pickA = a.pick;
    const b = core.setNode(a, "olga");
    const late = core.applyHelper(b, "nina", pickA, UNSUP);
    check(
        "a late helper answer for the old node is discarded",
        late.state === b && !late.fresh,
    );
    const back = core.setNode(b, "nina");
    const late2 = core.applyHelper(back, "nina", pickA, UNSUP);
    check(
        "A -> B -> A, the answer from the first A is discarded",
        late2.state === back,
    );
    const late3 = core.applyMarker(back, "nina", pickA, MARK(9, 1));
    check(
        "a late marker read for an old pick is discarded",
        late3.state === back && !late3.fresh && !late3.needHelper,
    );
}

// hold after an accepted alert (unread unchanged -> no endless wake)
{
    let h = started("nina", 7, 1);
    let alerts = 0;
    for (let turn = 0; turn < 5; turn++) {
        if (core.shouldAlert(h)) {
            alerts++;
            h = core.finishAlert(core.startAlert(h), "accepted");
        }
        h = core.turnComplete(core.turnStart(h));
        h = core.applyMarker(h, "nina", h.pick, MARK(8 + turn, 1)).state;
    }
    check("hold: unread 1 through 5 turns -> 1 alert", alerts === 1, alerts);
    check("hold: shown as held", core.isHeld(h));
    const more = core.applyMarker(h, "nina", h.pick, MARK(20, 2)).state;
    check(
        "hold: a new letter (unread up) alerts again",
        core.shouldAlert(more),
    );
    const read = core.applyMarker(h, "nina", h.pick, MARK(20, 0)).state;
    const again = core.applyMarker(read, "nina", read.pick, MARK(21, 1)).state;
    check(
        "hold: read to 0 then a new letter alerts again",
        !core.shouldAlert(read) && core.shouldAlert(again),
    );
    let g = started("nina", 7, 3);
    g = core.turnComplete(core.finishAlert(core.startAlert(g), "accepted"));
    g = core.applyMarker(g, "nina", g.pick, MARK(8, 2)).state;
    check("hold: unread down 3 -> 2 stays quiet", !core.shouldAlert(g));
    g = core.applyMarker(g, "nina", g.pick, MARK(9, 3)).state;
    check("hold: down then up 2 -> 3 alerts", core.shouldAlert(g));
    const boot = core.applyLean(h, "nina", LEAN(1, 1, "b2"));
    check("hold: a new tabd boot clears the hold", core.shouldAlert(boot));
    const lost = core.turnComplete(
        core.finishAlert(core.startAlert(started("nina", 7, 1)), "dropped"),
    );
    check("hold: a dropped alert does not hold", core.shouldAlert(lost));
}

// backoff after a failed helper
{
    const b0 = started("nina", 7, 1);
    const failed = core.applyHelper(b0, "nina", b0.pick, FAILED).state;
    check("backoff: a failed helper sets backoff", failed.backoff);
    const ok = core.applyHelper(failed, "nina", failed.pick, {
        kind: "ok",
        lean: LEAN(8, 1),
    }).state;
    check("backoff: a good recheck clears it", !ok.backoff);
    check(
        "run error: timeout -> failed",
        core.classifyRunError("Error: timed out after 60000 ms").kind ===
            "failed",
    );
    check(
        "run error: cannot start -> unsupported",
        core.classifyRunError("Error: spawn tabc ENOENT").kind ===
            "unsupported",
    );
}

// parseLean checks the ok fields
{
    const ok = { status: "ok", marker: "/m", boot: "b1", seq: 1, unread: 0 };
    check("lean: good", core.parseLean(JSON.stringify(ok)) !== undefined);
    for (const [name, bad] of [
        ["seq text", { ...ok, seq: "1" }],
        ["unread negative", { ...ok, unread: -1 }],
        ["seq fraction", { ...ok, seq: 1.5 }],
        ["boot empty", { ...ok, boot: "" }],
        ["boot with space", { ...ok, boot: "a b" }],
        ["marker missing", { ...ok, marker: undefined }],
    ] as const)
        check(
            `lean: ${name} -> rejected`,
            core.parseLean(JSON.stringify(bad)) === undefined,
        );
    check(
        "lean: refused passes through",
        core.parseLean(JSON.stringify({ status: "refused", reason: "x" }))
            ?.status === "refused",
    );
}

// A lower or mismatched seq is not a confirmation
{
    const k = started("nina", 7, 1);
    const low = core.applyMarker(k, "nina", k.pick, MARK(6, 0));
    check("marker seq lower -> not fresh", !low.fresh);
    const lowHelper = core.applyHelper(k, "nina", k.pick, {
        kind: "ok",
        lean: LEAN(6, 0),
    });
    check("helper seq lower -> not fresh", !lowHelper.fresh);
    check(
        "lower seq with the same unread -> not fresh (both paths)",
        !core.applyMarker(k, "nina", k.pick, MARK(6, 1)).fresh &&
            !core.applyHelper(k, "nina", k.pick, {
                kind: "ok",
                lean: LEAN(6, 1),
            }).fresh,
    );
    const odd = core.applyMarker(k, "nina", k.pick, MARK(7, 0));
    check(
        "same seq, other unread -> helper, not fresh",
        odd.needHelper && !odd.fresh,
    );
    const oddHelper = core.applyHelper(k, "nina", k.pick, {
        kind: "ok",
        lean: LEAN(7, 0),
    });
    check("helper same seq, other unread -> not fresh", !oddHelper.fresh);
    check(
        "same seq, same unread -> fresh (retry allowed)",
        core.applyMarker(k, "nina", k.pick, MARK(7, 1)).fresh &&
            core.applyHelper(k, "nina", k.pick, {
                kind: "ok",
                lean: LEAN(7, 1),
            }).fresh,
    );
}

// Advice by refusal reason
{
    const denied = core.adviceFor("HTTP 401");
    check(
        "HTTP 401 -> check the key, not tabc wait",
        denied.includes("tabc register") && !denied.includes("Run tabc wait"),
    );
    check("HTTP 403 too", core.adviceFor("HTTP 403") === denied);
    check(
        "old tabd without /status -> upgrade tabd",
        core
            .adviceFor("this tabd has no /status (older than 0.2.5)")
            .includes("Upgrade tabd"),
    );
    check(
        "no lean field -> tabc wait",
        core.adviceFor(core.NO_LEAN_FIELD).includes("Run tabc wait"),
    );
    let d = started("nina", 7, 1);
    d = core.applyHelper(
        d,
        "nina",
        d.pick,
        core.classifyHelper({
            exitCode: 2,
            stdout: JSON.stringify({ status: "refused", reason: "HTTP 401" }),
        }),
    ).state;
    check(
        "the notice carries the key advice",
        core.noticeText(d).includes("tabc register"),
    );
}

// SSOT: compare with tabus.wake_marker
{
    const cases = [
        "v4 b1 7 2 [dm] 2 unread · from: zed\n",
        "v4 b1 7 2 r\n",
        "v4 b1 7 2 \n",
        "v4 b1 7 2\n",
        "v4  7 2 r\n",
        "v4 b1 7 2 r",
        "v4 b1 7 2 r\nx\n",
        "v3 b1 7 2 r\n",
        "v4 b1 -7 2 r\n",
        "v4 b1 7 x r\n",
        "v4 b1 ７ 2 r\n",
        "v4 b1 7 2 a  b\n",
    ];
    const names = [
        "codegg",
        "a-b_C9",
        "a.b",
        "",
        "a b",
        "a\nb",
        "а",
        "x".repeat(65),
        "-" + "x".repeat(64),
        "--lean",
    ];
    const script = `
import json, sys
from tabus import wake_marker as w
from tabus import nodekey
from tabus import wake
given = json.loads(sys.stdin.read())
cases = given["cases"]
out = {"consts": {"MARKER_VERSION": w.MARKER_VERSION, "LEAN_CHECK_SEC": w.LEAN_CHECK_SEC,
  "STALE_CHECKS": w.STALE_CHECKS, "RECHECK_SEC": w.RECHECK_SEC, "LEAN_EXIT_DEADLINE_SEC": w.LEAN_EXIT_DEADLINE_SEC,
  "EVERY_DEFAULT": wake.EVERY_DEFAULT},
  "parsed": [w.parse_marker(c) for c in cases],
  "line": w.marker_line("b1", 7, 2, "[dm] 2 unread")}
from tabus import cli
refused = {}
for code, body in ((400, {}), (401, {}), (403, {}), (404, {"error": "not found"})):
    cli.call = lambda *a, code=code, body=body, **k: (code, body)
    refused[str(code)] = list(cli._status_query("x", lean=True)[:2])
out["refused"] = refused
out["names"] = [nodekey.is_safe_node_id(n) for n in given["names"]]
parser = cli.build_parser()
argv = []
for a in given["argv"]:
    try:
        ns = parser.parse_args(a)
        argv.append([ns.node, bool(ns.lean)])
    except SystemExit as e:
        argv.append(["exit", e.code])
out["argv"] = argv
print(json.dumps(out))
`;
    const env = { ...process.env };
    if (process.env.TABC_SRC) env.PYTHONPATH = process.env.TABC_SRC;
    const { spawnSync } = await import("node:child_process");
    const py = spawnSync(process.env.TABC_PYTHON ?? "python3", ["-c", script], {
        input: JSON.stringify({ cases, names, argv: names.filter(core.isNodeName).map(core.statusArgs) }),
        env,
        encoding: "utf8",
    });
    if (py.status !== 0) {
        check(
            "SSOT: tabus.wake_marker importable",
            false,
            py.stderr.slice(-200),
        );
    } else {
        const got = JSON.parse(py.stdout);
        const c = got.consts;
        check(
            "SSOT: MARKER_VERSION",
            c.MARKER_VERSION === core.MARKER_VERSION,
            c,
        );
        check(
            "SSOT: LEAN_CHECK_SEC",
            c.LEAN_CHECK_SEC * 1000 === core.CHECK_MS,
            c,
        );
        check("SSOT: STALE_CHECKS", c.STALE_CHECKS === core.STALE_CHECKS, c);
        check("SSOT: RECHECK_SEC", c.RECHECK_SEC * 1000 === core.RECHECK_MS, c);
        check(
            "SSOT: remote poll period = tabc wait EVERY_DEFAULT",
            c.EVERY_DEFAULT * 1000 === core.CHECK_MS * core.REMOTE_POLL_CHECKS,
            c,
        );
        check(
            "SSOT: helper timeout = LEAN_EXIT_DEADLINE_SEC",
            c.LEAN_EXIT_DEADLINE_SEC * 1000 === core.HELPER_TIMEOUT_MS,
            c,
        );
        cases.forEach((text, i) => {
            const mine = core.parseMarker(text);
            const theirs = got.parsed[i];
            const same =
                theirs === null
                    ? mine === undefined
                    : mine !== undefined &&
                      JSON.stringify([
                          mine.boot,
                          mine.seq,
                          mine.unread,
                          mine.ring,
                      ]) === JSON.stringify(theirs);
            check(
                `SSOT: parse_marker case ${i} ${JSON.stringify(text)}`,
                same,
                { mine, theirs },
            );
        });
        for (const code of ["400", "401", "403"]) {
            const [kind, reason] = got.refused[code];
            check(
                `SSOT: _status_query HTTP ${code} -> key advice`,
                kind === "refused" &&
                    core.adviceFor(reason).includes("tabc register"),
                got.refused[code],
            );
        }
        {
            const [kind, reason] = got.refused["404"];
            check(
                "SSOT: _status_query old tabd -> upgrade advice",
                kind === "refused" && core.adviceFor(reason).includes("Upgrade tabd"),
                got.refused["404"],
            );
        }
        names.forEach((name, i) => {
            check(
                `SSOT: node name ${JSON.stringify(name)} = is_safe_node_id`,
                core.isNodeName(name) === got.names[i],
                { mine: core.isNodeName(name), theirs: got.names[i] },
            );
        });
        names.filter(core.isNodeName).forEach((name, i) => {
            const [node, lean] = got.argv[i];
            check(
                `SSOT: statusArgs(${JSON.stringify(name)}) parses as that node`,
                node === name && lean === true,
                got.argv[i],
            );
        });
        const back = core.parseMarker(got.line);
        check(
            "SSOT: marker_line round-trips through parseMarker",
            back !== undefined &&
                back.seq === 7 &&
                back.unread === 2 &&
                back.ring === "[dm] 2 unread",
        );
    }
}

console.log(`\n${fails.length ? "FAIL" : "PASS"}: ${fails.length} failed`);
process.exit(fails.length ? 1 : 0);
