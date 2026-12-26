import { execSync } from "node:child_process";
import { existsSync, readFileSync } from "node:fs";
import path from "node:path";

// Walk up from cwd looking for the repo root (the directory that contains
// `chunkhound/_version.py` *or* a `.git` folder). We can't rely on
// `import.meta.url` because Vite bundles this module into the consuming page
// at `site/dist/pages/...`, which would resolve to `site/` instead of the
// repo root.
function findRepoRoot(): string {
    let dir = process.cwd();
    for (let i = 0; i < 10; i++) {
        if (
            existsSync(path.join(dir, "chunkhound", "_version.py")) ||
            existsSync(path.join(dir, "pyproject.toml")) ||
            existsSync(path.join(dir, ".git"))
        ) {
            return dir;
        }
        const parent = path.dirname(dir);
        if (parent === dir) break;
        dir = parent;
    }
    return process.cwd();
}

const repoRoot = findRepoRoot();
const DOCS_VERSION_ENV = "CHUNKHOUND_DOCS_VERSION";

export function getChunkhoundVersion(): string {
    const envVersion = process.env[DOCS_VERSION_ENV]?.trim();
    if (envVersion) return normalizeVersion(envVersion);
    // 1. Build-generated _version.py (most precise; matches pip install)
    const versionFile = path.join(repoRoot, "chunkhound/_version.py");
    if (existsSync(versionFile)) {
        const m = readFileSync(versionFile, "utf8")
            .match(/__version__\s*=\s*version\s*=\s*['"]([^'"]+)['"]/);
        if (m) return normalizeVersion(m[1]);
    }
    // 2. Nearest reachable upstream version tag.
    try {
        const tag = execSync(
            'git describe --tags --abbrev=0 --match "v[0-9]*" --exclude "fork-*"',
            {
                cwd: repoRoot,
                stdio: ["ignore", "pipe", "ignore"],
            },
        )
            .toString()
            .trim();
        if (tag) return normalizeVersion(tag);
    } catch {
        // ignore — fall through to explicit failure
    }
    throw new Error(
        "Unable to resolve ChunkHound version for docs build: no chunkhound/_version.py and no reachable upstream version tag."
    );
}

function normalizeVersion(v: string): string {
    return v.replace(/\+.*$/, "").replace(/^v/, "");
}
