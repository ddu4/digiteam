// Extension: team-builder
// One page for `/team create`: folder, team name, members (each can link local threads to harvest), and
// an optional reviewer, ops and presenter seat. Everything else gets defaults. Create writes .team/team.draft.toml
// through scripts/team_cli.py and sends the agent one message; the agent shows the plan and cost and
// asks before applying. A canvas cannot call app tools, so the agent pushes `list_projects` results in
// through `set_projects` (used to find each member's checkout).

import { randomBytes } from "node:crypto";
import { readFile } from "node:fs/promises";
import { createServer } from "node:http";
import path from "node:path";
import { fileURLToPath } from "node:url";
import { joinSession, createCanvas, CanvasError } from "@github/copilot-sdk/extension";
import { makeData } from "./data.mjs";

const HERE = path.dirname(fileURLToPath(import.meta.url));
const SCRIPTS = path.resolve(HERE, "..", "..", "scripts");
const data = makeData(SCRIPTS);
const PAGE = readFile(path.join(HERE, "page.html"), "utf8");
const panels = new Map();
let session = null;

function json(res, code, body) {
    res.writeHead(code, { "Content-Type": "application/json; charset=utf-8", "Cache-Control": "no-store" });
    res.end(JSON.stringify(body));
}

function readBody(req, limit = 4 << 20) {
    return new Promise((resolve) => {
        const chunks = [];
        let size = 0;
        req.on("data", (c) => {
            size += c.length;
            if (size <= limit) chunks.push(c);
        });
        req.on("end", () => {
            if (size > limit) {
                console.error(`team-builder: request body over ${limit} bytes dropped`);
                return resolve(null);
            }
            try {
                const body = JSON.parse(Buffer.concat(chunks).toString("utf8") || "{}");
                resolve(body && typeof body === "object" && !Array.isArray(body) ? body : null);
            } catch (e) {
                console.error("team-builder: bad JSON request body:", e);
                resolve(null);
            }
        });
    });
}

function bump(panel) {
    panel.rev += 1;
}

function stateOf(panel) {
    return {
        rev: panel.rev,
        folder: panel.folder,
        folderSource: panel.folderSource,
        name: panel.name,
        projects: panel.projects,
        draft: panel.draft,
        draftRev: panel.draftRev,
        created: panel.created,
        sessionId: panel.sessionId,
    };
}

// The server listens on loopback, but any web page in the user's browser can reach loopback. Every
// request must name this panel's host (defeats DNS rebinding) and every API call must carry the panel's
// token in a header (a cross-origin page can neither read the token nor send a custom header without a
// CORS preflight, which this server never answers).
function allowed(panel, req, url) {
    if (req.headers.host !== panel.host) return false;
    if (url.pathname === "/") return url.searchParams.get("t") === panel.token;
    if (req.headers["x-team-token"] !== panel.token) return false;
    if (req.method === "POST" && !String(req.headers["content-type"] || "").startsWith("application/json")) return false;
    return true;
}

async function handle(panel, req, res) {
    const url = new URL(req.url, "http://127.0.0.1");
    const p = url.pathname;
    try {
        if (!allowed(panel, req, url)) return json(res, 403, { error: "forbidden" });
        if (req.method === "GET" && p === "/") {
            res.writeHead(200, {
                "Content-Type": "text/html; charset=utf-8",
                "Cache-Control": "no-store",
                "Referrer-Policy": "no-referrer",
            });
            return res.end(await PAGE);
        }
        if (req.method === "GET" && p === "/api/rev") return json(res, 200, { rev: panel.rev });
        if (req.method === "GET" && p === "/api/state") return json(res, 200, stateOf(panel));
        if (req.method === "GET" && p === "/api/preflight") {
            const folder = url.searchParams.get("folder") || panel.folder;
            if (!folder || !path.isAbsolute(folder)) return json(res, 400, { error: "folder must be an absolute path" });
            const r = await data.preflight(folder, url.searchParams.get("name") || "");
            panel.folder = folder;
            return json(res, 200, r.body);
        }
        if (req.method === "GET" && p === "/api/saved-draft") {
            const folder = url.searchParams.get("folder") || panel.folder;
            if (!folder || !path.isAbsolute(folder)) return json(res, 400, { error: "folder must be an absolute path" });
            return json(res, 200, (await data.show(folder)).body);
        }
        if (req.method === "GET" && p === "/api/propose") {
            const folder = url.searchParams.get("folder") || panel.folder;
            if (!folder || !path.isAbsolute(folder)) return json(res, 400, { error: "folder must be an absolute path" });
            panel.proposals ??= new Map(); // one map of the folder per panel: it reads the git history
            if (!panel.proposals.has(folder)) panel.proposals.set(folder, data.propose(folder));
            try {
                return json(res, 200, (await panel.proposals.get(folder)).body);
            } catch (e) {
                panel.proposals.delete(folder);
                throw e;
            }
        }
        if (req.method === "GET" && p === "/api/sessions") {
            if (!panel.sessions || url.searchParams.get("refresh")) panel.sessions = data.sessions(panel.sessionId);
            try {
                return json(res, 200, (await panel.sessions).body);
            } catch (e) {
                panel.sessions = null;
                throw e;
            }
        }
        if (req.method === "POST" && p === "/api/suggest") {
            const body = await readBody(req);
            if (!body) return json(res, 400, { error: "bad request body" });
            const { seat } = body;
            return json(res, 200, (await data.suggest(seat || {}, panel.sessionId)).body);
        }
        if (req.method === "POST" && p === "/api/draft") {
            const body = await readBody(req);
            if (!body) return json(res, 400, { error: "bad request body" });
            const { draft, rev } = body;
            // an autosave based on an older draft (the agent changed it, or another page did) is dropped;
            // the page then reloads the current draft on its next poll
            if (rev !== undefined && rev !== panel.draftRev) return json(res, 409, { error: "stale draft" });
            panel.draft = draft || null;
            return json(res, 200, { ok: true, rev: panel.draftRev });
        }
        if (req.method === "POST" && p === "/api/create") {
            const body = await readBody(req);
            if (!body) return json(res, 400, { error: "bad request body" });
            const { draft } = body;
            const r = await data.write(draft, panel.projects);
            if (!r.body.ok) return json(res, 200, r.body);
            panel.draft = draft;
            panel.created = r.body.path;
            bump(panel);
            const prompt =
                `Team draft saved to ${r.body.path} from the team-builder canvas. ` +
                "Continue /team create from step 3: show me the plan and cost, ask before applying, then harvest and start the supervisor.";
            let sent = false;
            try {
                if (session?.send) {
                    await session.send({ prompt });
                    sent = true;
                }
            } catch (e) {
                console.error("team-builder: session.send failed:", e);
                sent = false;
            }
            return json(res, 200, { ...r.body, sent, prompt });
        }
        json(res, 404, { error: "not found" });
    } catch (e) {
        // details go to the extension log only; the page gets a fixed message (no stack or stderr text)
        console.error("team-builder: request failed:", req.method, p, e);
        json(res, 500, { error: "The team builder backend failed; see the extension log." });
    }
}

async function startPanel(ctx, input) {
    const panel = {
        rev: 1,
        folder: input.folder || (await data.sessionFolder(ctx.sessionId)),
        folderSource: input.folder ? "agent" : "chat",
        name: input.name || "",
        projects: null,
        draft: null,
        draftRev: 0,
        created: null,
        sessions: null,
        sessionId: ctx.sessionId || null,
        server: null,
        url: null,
    };
    panel.token = randomBytes(24).toString("hex");
    panel.server = createServer((req, res) => handle(panel, req, res));
    await new Promise((resolve) => panel.server.listen(0, "127.0.0.1", resolve));
    panel.host = `127.0.0.1:${panel.server.address().port}`;
    panel.url = `http://${panel.host}/?t=${encodeURIComponent(panel.token)}`;
    return panel;
}

function panelOf(ctx) {
    const panel = panels.get(ctx.instanceId);
    if (!panel) throw new CanvasError("canvas_not_open", "Open the team-builder canvas first.");
    return panel;
}

const PROJECT_SCHEMA = {
    type: "object",
    properties: {
        id: { type: "string" },
        name: { type: "string" },
        main_repo_path: { type: "string" },
        github_repo: { type: "string" },
        last_opened_at: { type: "string" },
        container_kind: { type: "string" },
    },
    required: ["id"],
};

session = await joinSession({
    canvases: [
        createCanvas({
            id: "team-builder",
            displayName: "Team builder",
            description:
                "One page for /team create: folder, team name, members with linked threads to harvest (searchable list of local threads), optional reviewer, ops and presenter; saves the team draft.",
            inputSchema: {
                type: "object",
                properties: {
                    folder: {
                        type: "string",
                        description: "Absolute path of the context root (the team's home). Default: this chat's working folder.",
                    },
                    name: { type: "string", description: "Suggested team name (lowercase kebab-case)." },
                },
                additionalProperties: false,
            },
            actions: [
                {
                    name: "set_projects",
                    description:
                        "Push the app's projects (the list_projects result) so each member is matched to its repo checkout when the draft is saved.",
                    inputSchema: {
                        type: "object",
                        properties: { projects: { type: "array", items: PROJECT_SCHEMA } },
                        required: ["projects"],
                        additionalProperties: false,
                    },
                    handler: async (ctx) => {
                        const panel = panelOf(ctx);
                        panel.projects = (ctx.input.projects || []).map((p) => ({ ...p, source: "list_projects" }));
                        bump(panel);
                        return { received: panel.projects.length };
                    },
                },
                {
                    name: "get_draft",
                    description: "Return the draft the canvas currently holds (unsaved edits included) and where it was saved.",
                    handler: async (ctx) => {
                        const panel = panelOf(ctx);
                        return { draft: panel.draft, saved_to: panel.created };
                    },
                },
                {
                    name: "load_draft",
                    description: "Load the saved .team/team.draft.toml of a folder into the canvas (default: the canvas folder).",
                    inputSchema: {
                        type: "object",
                        properties: { folder: { type: "string" } },
                        additionalProperties: false,
                    },
                    handler: async (ctx) => {
                        const panel = panelOf(ctx);
                        const folder = ctx.input?.folder || panel.folder;
                        if (!folder) throw new CanvasError("no_folder", "No folder set; pass one.");
                        const r = await data.show(folder);
                        if (!r.body.draft) throw new CanvasError("no_draft", `No draft at ${r.body.path}`);
                        panel.folder = folder;
                        panel.draft = r.body.draft;
                        panel.draftRev += 1;
                        bump(panel);
                        return { loaded: r.body.path, seats: (r.body.draft.seat || []).length };
                    },
                },
                {
                    name: "refresh",
                    description: "Reload sessions and preflight in the canvas.",
                    handler: async (ctx) => {
                        const panel = panelOf(ctx);
                        panel.sessions = null;
                        bump(panel);
                        return { rev: panel.rev };
                    },
                },
            ],
            open: async (ctx) => {
                const input = ctx.input || {};
                if (input.folder && !path.isAbsolute(input.folder))
                    throw new CanvasError("bad_folder", "folder must be an absolute path");
                let panel = panels.get(ctx.instanceId);
                if (!panel) {
                    panel = await startPanel(ctx, input);
                    panels.set(ctx.instanceId, panel);
                } else {
                    // the agent's input wins over whatever the page last autosaved
                    if (input.folder) {
                        panel.folder = input.folder;
                        panel.folderSource = "agent";
                    }
                    if (input.name) panel.name = input.name;
                    if (panel.draft && (input.folder || input.name)) {
                        panel.draft = {
                            ...panel.draft,
                            team: { ...(panel.draft.team || {}), ...(input.folder ? { folder: input.folder } : {}), ...(input.name ? { name: input.name } : {}) },
                        };
                        panel.draftRev += 1;
                    }
                    bump(panel);
                }
                return { title: panel.name ? `Team builder · ${panel.name}` : "Team builder", url: panel.url };
            },
            onClose: async (ctx) => {
                const panel = panels.get(ctx.instanceId);
                if (!panel) return;
                panels.delete(ctx.instanceId);
                await new Promise((resolve) => panel.server.close(() => resolve()));
            },
        }),
    ],
});
