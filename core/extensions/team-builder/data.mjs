// Backend calls for the team-builder canvas. No team logic lives here: every call runs
// scripts/team_cli.py (the same backend the /team command uses) and returns its JSON.

import { execFile, spawn } from "node:child_process";
import { readFile } from "node:fs/promises";
import os from "node:os";
import path from "node:path";

const PY_CANDIDATES = [
    process.env.TEAM_PYTHON,
    "python3",
    "/opt/homebrew/bin/python3",
    "/usr/local/bin/python3",
    "python3.14",
    "python3.13",
    "python3.12",
    "python3.11",
].filter(Boolean);

function probe(cmd) {
    return new Promise((resolve) => {
        execFile(cmd, ["-c", "import sys, tomllib; print(sys.executable)"], { timeout: 10000 }, (err, out) =>
            resolve(err ? null : String(out).trim() || cmd),
        );
    });
}

export function makeData(scriptsDir) {
    const cli = path.join(scriptsDir, "team_cli.py");
    let pyPromise;
    // The app may launch extensions with a PATH whose python3 is older than 3.11 (no tomllib).
    const python = () =>
        (pyPromise ??= (async () => {
            for (const c of PY_CANDIDATES) {
                const exe = await probe(c);
                if (exe) return exe;
            }
            throw new Error("No Python 3.11+ found (tomllib). Set TEAM_PYTHON to one.");
        })());

    async function run(args, input, timeout = 120000) {
        const py = await python();
        return new Promise((resolve) => {
            const child = spawn(py, [cli, "create", ...args], { env: process.env });
            let out = "";
            let err = "";
            const timer = setTimeout(() => child.kill("SIGTERM"), timeout);
            child.stdout.on("data", (d) => (out += d));
            child.stderr.on("data", (d) => (err += d));
            child.on("error", (e) => {
                clearTimeout(timer);
                resolve({ ok: false, code: -1, out, err: String(e) });
            });
            child.on("close", (code) => {
                clearTimeout(timer);
                resolve({ ok: code === 0, code, out, err });
            });
            if (input !== undefined) child.stdin.end(typeof input === "string" ? input : JSON.stringify(input));
            else child.stdin.end();
        });
    }

    async function json(args, input, timeout) {
        const r = await run([...args, "--json"], input, timeout);
        const last = r.out.trim().split("\n").filter(Boolean).pop();
        let body = null;
        try {
            body = last ? JSON.parse(last) : null;
        } catch {
            body = null;
        }
        if (body === null) throw new Error((r.err || r.out || `team_cli exited ${r.code}`).trim().slice(-600));
        return { body, code: r.code, stderr: r.err };
    }

    // The chat's working folder, from the session's workspace.yaml. Standalone chats live under
    // ~/.copilot (no project folder): no default then.
    async function sessionFolder(sid) {
        if (!/^[0-9a-f-]{36}$/.test(sid || "")) return "";
        try {
            const y = await readFile(path.join(os.homedir(), ".copilot", "session-state", sid, "workspace.yaml"), "utf8");
            const cwd = (y.match(/^cwd:\s*(.+)$/m) || [])[1]?.trim().replace(/^["']|["']$/g, "") || "";
            if (!path.isAbsolute(cwd) || cwd.startsWith(path.join(os.homedir(), ".copilot") + path.sep)) return "";
            return cwd;
        } catch {
            return "";
        }
    }

    return {
        python,
        sessionFolder,
        preflight: (folder, name) => json(["preflight", "--folder", folder, ...(name ? ["--name", name] : [])]),
        sessions: (exclude) =>
            json(["sessions", "--limit", "100000", ...(exclude ? ["--exclude", exclude] : [])], undefined, 180000),
        suggest: (seat, exclude) =>
            json(["suggest", "--seat-json", "-", "--limit", "5", ...(exclude ? ["--exclude", exclude] : [])], seat),
        write: (draft, projects) => json(["draft-write", "--draft", "-"], projects ? { draft, projects } : draft),
        show: (folder) => json(["draft-show", "--folder", folder]),
        // seats by area for a folder that isn't in repo mode (design §8.1); read-only, a second or two
        propose: (folder) => json(["propose", "--folder", folder]),
    };
}
