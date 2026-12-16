#!/usr/bin/env node
/**
 * Orca worktree setup hook (run from orca.yaml). Cross-platform on purpose:
 * Orca runs hook scripts with cmd.exe on Windows and /bin/sh elsewhere.
 *
 * 1. Copies gitignored .env files from the main checkout into the new worktree.
 * 2. Installs root (Supabase CLI), mobile (pnpm) and backend (Python 3.12 venv) deps.
 */
import { spawnSync } from "node:child_process";
import { copyFileSync, existsSync } from "node:fs";
import { join } from "node:path";

const isWin = process.platform === "win32";
const root = process.env.ORCA_ROOT_PATH;
const worktree = process.env.ORCA_WORKTREE_PATH ?? process.cwd();

// Windows needs a shell to launch npm/pnpm (.cmd shims); pass one quoted command line.
function spawn(cmd, args, opts) {
	if (!isWin) return spawnSync(cmd, args, opts);
	const line = [cmd, ...args].map((a) => (/[\s"]/.test(a) ? `"${a.replaceAll('"', '\\"')}"` : a)).join(" ");
	return spawnSync(line, { ...opts, shell: true });
}

function run(cmd, args, cwd) {
	console.log(`\n> ${cmd} ${args.join(" ")}  (in ${cwd})`);
	const res = spawn(cmd, args, { cwd, stdio: "inherit" });
	if (res.status !== 0) {
		console.error(`Setup failed: ${cmd} ${args.join(" ")} exited with ${res.status ?? res.error}`);
		process.exit(res.status || 1);
	}
}

function works(cmd, args) {
	return spawn(cmd, [...args, "--version"], { stdio: "ignore" }).status === 0;
}

// 1. Secrets
if (root && root !== worktree) {
	for (const f of [".env", "backend/.env", "mobile/.env", "mcp-server/.env"]) {
		const src = join(root, f);
		if (existsSync(src)) {
			copyFileSync(src, join(worktree, f));
			console.log(`Copied ${f}`);
		}
	}
}

// 2. Dependencies
run("npm", ["install", "--no-audit", "--no-fund"], worktree);
run("pnpm", ["install", "--frozen-lockfile"], join(worktree, "mobile"));

// Backend targets Python 3.12 (see CONTRIBUTING.md). requirements.lock is resolved
// for Linux, so local venvs install from requirements.txt.
const candidates = isWin
	? [["py", ["-3.12"]], ["python3.12", []], ["python", []]]
	: [["python3.12", []], ["python3", []]];
const python = candidates.find(([cmd, args]) => works(cmd, args));
if (!python) {
	console.error("Setup failed: no Python 3.12 interpreter found.");
	process.exit(1);
}
const backend = join(worktree, "backend");
run(python[0], [...python[1], "-m", "venv", ".venv"], backend);
const venvPython = isWin ? join(".venv", "Scripts", "python.exe") : join(".venv", "bin", "python");
run(venvPython, ["-m", "pip", "install", "-q", "-r", "requirements.txt"], backend);

console.log("\nOrca setup complete.");
