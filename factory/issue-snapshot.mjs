// Resolve the dispatched ticket locally, including reads made by OMP subagents.
import { readFileSync } from "node:fs";

export default function (pi) {
    const path = process.env.FACTORY_ISSUE_SNAPSHOT;
    if (!path) return;
    const snapshot = JSON.parse(readFileSync(path, "utf8"));
    const short = `issue://${snapshot.number}`;
    const qualified = `issue://${snapshot.repo}/${snapshot.number}`;
    pi.on("tool_call", event => {
        if (event.toolName !== "read" || typeof event.input.path !== "string") return;
        const uri = event.input.path;
        for (const base of [short, qualified]) {
            if (uri === base || uri.startsWith(`${base}:`) || uri.startsWith(`${base}?`)) {
                const suffix = uri.slice(base.length);
                // The local document always includes comments. Preserve line/raw selectors.
                const selector = suffix.startsWith("?")
                    ? suffix.replace(/^\?[^:]*/, "") : suffix;
                return { input: { ...event.input, path: path.replace(/\.json$/, ".md") + selector } };
            }
        }
    });
}
