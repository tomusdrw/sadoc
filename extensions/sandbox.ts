/**
 * sadoc sandbox + policy extension for pi.
 *
 * Loaded with:  pi --no-extensions -e extensions/sandbox.ts
 *
 * Guarantees:
 *  1. Every shell command runs inside bubblewrap:
 *       - no network (--unshare-net) unless SADOC_ALLOW_NET=1
 *       - the workspace is read-only during assessment, otherwise read-write
 *       - the rest of / is read-only
 *       - /tmp and tool caches are writable (HOME is redirected to a scratch dir)
 *  2. The agent can never mutate remote state. git push / gh pr create / gh api
 *     writes / sudo / systemctl are blocked outright - the orchestrator owns those.
 *  3. File writes are restricted to the workspace directory.
 *  4. A container runtime runs outside the sandbox, reached through a helper
 *     that applies the same policy. bubblewrap empties the capability bounding
 *     set, so a rootless runtime cannot set up a container with a normal id
 *     mapping inside it; images that run as a non-root user need one.
 *
 * The pi process itself keeps network access (it must reach the LLM server);
 * only the agent's shell commands are network-isolated.
 */
import type { ExtensionAPI } from "@earendil-works/pi-coding-agent";
import { createLocalBashOperations } from "@earendil-works/pi-coding-agent";
import { spawn } from "node:child_process";
import { chmodSync, existsSync, lstatSync, mkdirSync, mkdtempSync, realpathSync, renameSync, rmSync, unlinkSync, writeFileSync } from "node:fs";
import { createServer, type Socket } from "node:net";
import { dirname, isAbsolute, join, relative, resolve, sep } from "node:path";

const WORKSPACE = process.env.SADOC_WORKSPACE || process.cwd();
const APP_SANDBOX = process.env.SADOC_APP_SANDBOX === "1";
const ALLOW_NET = process.env.SADOC_ALLOW_NET === "1";
// A persistent, writable directory for the package managers' caches. Without
// it every run re-downloads the whole registry, which is slow and flaky.
const RELEASE_INPUTS = process.env.SADOC_RELEASE_INPUTS;
const RELEASE_INPUT_MOUNT = "/tmp/sadoc-release-inputs";
const TOOL_CACHE = process.env.SADOC_CACHE_DIR || "/tmp/depsbot-toolcache";
// Rootless containers, for test environments that would otherwise be installed
// onto the machine. Off by default.
const ALLOW_CONTAINERS = process.env.SADOC_ALLOW_CONTAINERS === "1";
const RUNTIME = process.env.SADOC_CONTAINER_RUNTIME || "podman";
const RUNTIME_COMMAND: string[] = process.env.SADOC_CONTAINER_COMMAND
	? JSON.parse(process.env.SADOC_CONTAINER_COMMAND)
	: [RUNTIME];
const DISCOVERY = process.env.SADOC_DISCOVERY === "1";
const COMMAND_TIMEOUT = DISCOVERY ? 900 : 1800;
const SESSION_ID = process.env.SADOC_SESSION_ID || String(process.pid);
const SHELL_TOOLS = new Set(["bash", "shell"]);
const READ_ONLY_TOOLS = new Set(["bash", "shell", "read", "grep", "find", "ls"]);
// Shared with the container helper: it runs outside bubblewrap and must not
// allow a writable workspace mount to bypass an assessment's read-only bind.
let readOnly = false;

// Where the container helper keeps its socket, its images and the shim that
// the sandbox sees in place of the runtime.
const CONTAINER_DIR = join(TOOL_CACHE, "containers");
const CONTAINER_RUN = join(CONTAINER_DIR, "run");
const CONTAINER_BIN = join(CONTAINER_DIR, "bin");
const CONTAINER_SOCKET = join(CONTAINER_RUN, `${SESSION_ID}.sock`);

const FORBIDDEN: Array<[RegExp, string]> = [
	[/\bgit\s+push\b/i, "git push"],
	[/\bgit\s+merge\b/i, "git merge"],
	[/\bgit\s+rebase\b/i, "git rebase"],
	[/\bgit\s+reset\s+--hard\b/i, "git reset --hard"],
	[/\bgit\s+clean\b/i, "git clean"],
	[/\bgit\s+config\b.*\b(user\.|credential\.)/i, "git config user/credential"],
	[/\bgh\s+pr\s+(create|merge|close|edit|ready|review|delete)\b/i, "gh pr write"],
	[/\bgh\s+(issue|release|gist)\s+(create|edit|close|delete)\b/i, "gh write"],
	[/\bgh\s+api\b[^\n]*\b(POST|PUT|PATCH|DELETE)\b/i, "gh api write"],
	[/\bgh\s+auth\s+(login|logout|refresh)\b/i, "gh auth"],
	[/\bsudo\b/i, "sudo"],
	[/\bsystemctl\b/i, "systemctl"],
	[/\bcurl\b[^|;&]*\|\s*(ba)?sh/i, "curl | sh"],
	[/\beval\b/i, "eval"],
	[/\bnc\b[^|;&]*\s-l/i, "netcat listener"],
];

// What a container must never be allowed to do. A rootless container is
// already confined to the user's own files; these rules stop it reaching
// further - the host namespaces, the runtime socket, or anything outside the
// workspace.
//
// The rules are owned by sadoc.policy and handed over in the environment, so
// there is one list of them rather than one here and one there.
const CONTAINER_FORBIDDEN: Array<[RegExp, string]> = readPolicy().container;
const RUNTIME_PATTERNS: Array<[string, RegExp, boolean]> = readPolicy().runtimes;

interface Policy {
	container: Array<[RegExp, string]>;
	runtimes: Array<[string, RegExp, boolean]>;
}

/**
 * The rules are owned by sadoc.policy and handed over in the environment, so
 * there is one list of them rather than one here and one there.
 */
function readPolicy(): Policy {
	const empty: Policy = { container: [], runtimes: [] };
	const raw = process.env.SADOC_CONTAINER_POLICY;
	if (!raw) {
		return empty;
	}
	try {
		const parsed = JSON.parse(raw);
		const container = Array.isArray(parsed?.container)
			? parsed.container
					.filter((rule) => Array.isArray(rule) && typeof rule[0] === "string")
					.map((rule) => [new RegExp(rule[0], "i"), String(rule[1] ?? "that")])
			: [];
		const runtimes = Array.isArray(parsed?.runtimes)
			? parsed.runtimes
					.filter((rule) => Array.isArray(rule) && typeof rule[0] === "string")
					.map((rule) => [
						String(rule[0]),
						new RegExp(rule[1], "i"),
						rule[2] !== false,
					])
			: [];
		return { container, runtimes };
	} catch {
		return empty;
	}
}

function q(s: string): string {
	return "'" + s.replace(/'/g, `'\\''`) + "'";
}

// Resolve symlinks in every existing parent of a path, including for new files.
function resolvedPath(path: string): string {
	let ancestor = resolve(path);
	while (true) {
		try {
			lstatSync(ancestor);
			break;
		} catch (error) {
			if ((error as NodeJS.ErrnoException).code !== "ENOENT") throw error;
			ancestor = dirname(ancestor);
		}
	}
	return resolve(realpathSync(ancestor), relative(ancestor, resolve(path)));
}

function within(root: string, path: string): boolean {
	const suffix = relative(resolvedPath(root), resolvedPath(path));
	return !isAbsolute(suffix) && suffix !== ".." && !suffix.startsWith(".." + sep);
}

/**
 * A mount whose source is outside the workspace and the cache.
 *
 * A container may have the repository and the tool cache, and nothing else.
 * A source that is relative, or that the shell expands, is inside the sandbox
 * already; a source that names a host directory is not.
 */
function mountSourceViolation(command: string | string[], roots: string[] = [WORKSPACE, TOOL_CACHE], cwd = WORKSPACE): string | null {
	const sources: string[] = [];
	if (Array.isArray(command)) {
		// The shim already supplies expanded argv. Joining it loses spaces and
		// literal quotes in paths; these are data here, not shell delimiters.
		for (let i = 0; i < command.length; i++) {
			const arg = command[i];
			let volume: string | undefined;
			let mount: string | undefined;
			if (arg === "-v" || arg === "--volume") volume = command[++i];
			else if (arg.startsWith("--volume=")) volume = arg.slice(9);
			else if (arg.startsWith("-v") && arg.length > 2) volume = arg.slice(2);
			else if (arg === "--mount") mount = command[++i];
			else if (arg.startsWith("--mount=")) mount = arg.slice(8);
			if (volume) sources.push(volume.split(":")[0]);
			if (mount) {
				for (const field of mount.split(",")) {
					const match = /^(?:source|src)=(.*)$/.exec(field);
					if (match) sources.push(match[1]);
				}
			}
		}
	} else {
		const patterns = [
			/(?:-v|--volume)[= ]+("[^"]*"|'[^']*'|[^\s:]+)/g,
			/--mount[= ][^\n]*?\bsource=("[^"]*"|'[^']*'|[^\s,]+)/g,
		];
		for (const pattern of patterns) {
			for (const match of command.matchAll(pattern)) {
				sources.push((match[1] ?? "").replace(/^["']|["']$/g, "").split(":")[0]);
			}
		}
	}
	for (const source of sources) {
		if (!source) {
			continue;
		}
		if (APP_SANDBOX && Array.isArray(command)) {
			// The host helper receives expanded arguments and an explicit cwd.
			// A plain volume name is not a bind mount.
			if (/^[a-zA-Z0-9][a-zA-Z0-9_.-]*$/.test(source)) continue;
			if (!roots.some((root) => within(root, resolve(cwd, source)))) {
				return "a directory outside the workspace";
			}
			continue;
		}
		// Expanded by the shell inside the sandbox: the scratch home, the
		// working directory, a variable the recipe sets itself.
		if (source.startsWith("$") || source.startsWith("~")) {
			continue;
		}
		// Relative to the working directory, which is the workspace.
		if (!source.startsWith("/")) {
			continue;
		}
		if (roots.some((root) => source === root || source.startsWith(root + "/"))) {
			continue;
		}
		return "a directory outside the workspace";
	}
	return null;
}

// ---------------------------------------------------------------------
// The container helper.
//
// bubblewrap empties the capability bounding set, so `newuidmap` cannot work
// inside it and a rootless runtime falls back to a single id mapping. Images
// that run as a non-root user - a database, most of them - need a normal
// mapping, so the runtime runs outside the sandbox instead.
//
// The sandbox sees a shim in place of the runtime. The shim hands the request
// to this helper, which applies the same policy before running anything, so
// nothing reaches the machine that the policy forbids. The rest of the recipe
// stays inside bubblewrap.

const SHIM = `#!/usr/bin/env python3
"""Hands a container command to the helper that runs outside the sandbox."""
import json
import os
import socket
import sys


def main():
    path = os.environ.get("SADOC_CONTAINER_SOCKET")
    if not path:
        sys.stderr.write("sadoc: the container helper is not running\\n")
        return 127
    request = json.dumps({"argv": sys.argv[1:], "cwd": os.getcwd(), "timeout": float(os.environ.get("SADOC_COMMAND_TIMEOUT", "1800"))}).encode()
    try:
        conn = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
        conn.connect(path)
        conn.sendall(request + b"\\n")
        conn.shutdown(socket.SHUT_WR)
        chunks = []
        while True:
            data = conn.recv(65536)
            if not data:
                break
            chunks.append(data)
    except OSError as exc:
        sys.stderr.write("sadoc: cannot reach the container helper: %s\\n" % exc)
        return 127
    try:
        response = json.loads(b"".join(chunks))
    except ValueError:
        sys.stderr.write("sadoc: the container helper sent nonsense\\n")
        return 127
    sys.stdout.write(response.get("stdout", ""))
    sys.stderr.write(response.get("stderr", ""))
    return int(response.get("code", 1))


if __name__ == "__main__":
    sys.exit(main())
`;

/** The reason a runtime invocation is not allowed, or null if it is fine. */
export function containerReason(argv: string | string[], cwd = WORKSPACE): string | null {
	if (readOnly) return "Containers are disabled during read-only assessment";
	const command = Array.isArray(argv) ? argv.join(" ") : argv;
	for (const [pattern, label] of CONTAINER_FORBIDDEN) {
		if (pattern.test(command)) {
			return label;
		}
	}
	return mountSourceViolation(argv, [WORKSPACE, TOOL_CACHE], cwd);
}

function containerEnvironment(): NodeJS.ProcessEnv {
	return {
		...process.env,
		// The images and the containers live in the tool cache, not in the
		// real home.
		XDG_DATA_HOME: join(CONTAINER_DIR, "data"),
		XDG_RUNTIME_DIR: CONTAINER_RUN,
		TMPDIR: "/tmp",
		// The shim must not be found again by the helper itself.
		PATH: (process.env.PATH ?? "").split(":").filter((dir) => dir !== CONTAINER_BIN).join(":"),
	};
}

function handleContainerRequest(conn: Socket, chunk: Buffer): void {
	try {
		serveContainerRequest(conn, chunk);
	} catch (exc) {
		process.stderr.write(`sadoc: the container helper failed: ${exc}\n`);
		try {
			conn.end(
				JSON.stringify({ code: 1, stdout: "", stderr: `sadoc: the container helper failed: ${exc}\n` }),
			);
		} catch {
			/* the agent went away */
		}
	}
}

function serveContainerRequest(conn: Socket, chunk: Buffer): void {
	let request: { argv?: unknown; cwd?: unknown; timeout?: unknown } = {};
	try {
		request = JSON.parse(chunk.toString());
	} catch {
		conn.end(JSON.stringify({ code: 1, stdout: "", stderr: "sadoc: broken request\n" }));
		return;
	}
	const argv = Array.isArray(request.argv) ? request.argv.map((arg) => String(arg)) : [];
	const cwd = typeof request.cwd === "string" ? request.cwd : WORKSPACE;
	const reason = APP_SANDBOX && !within(WORKSPACE, cwd)
		? "a working directory outside the workspace"
		: containerReason(argv, cwd);
	if (reason) {
		conn.end(
			JSON.stringify({
				code: 1,
				stdout: "",
				stderr: `Blocked by sadoc policy: ${reason}\n`,
			}),
		);
		return;
	}
	// Labels are assigned by the orchestrator's helper, never by the model.
	// The orchestrator can remove these even if pi is forcibly terminated.
	const verbIndex = argv[0] === "container" ? 1 : 0;
	if (argv[verbIndex] === "run" || argv[verbIndex] === "create") {
		argv.splice(verbIndex + 1, 0, "--label", `io.sadoc.session=${SESSION_ID}`);
	}
	const seconds = Number(request.timeout);
	const limit = Number.isFinite(seconds) && seconds > 0 ? Math.min(seconds, 1800) : COMMAND_TIMEOUT;
	let child;
	try {
		child = spawn("timeout", ["--foreground", "--kill-after=5s", `${limit}s`, ...RUNTIME_COMMAND, ...argv], { cwd, env: containerEnvironment() });
	} catch (exc) {
		conn.end(
			JSON.stringify({ code: 1, stdout: "", stderr: `sadoc: cannot run ${RUNTIME}: ${exc}\n` }),
		);
		return;
	}
	let stdout = "";
	let stderr = "";
	child.stdout?.on("data", (data) => {
		stdout = (stdout + String(data)).slice(-1000000);
	});
	child.stderr?.on("data", (data) => {
		stderr = (stderr + String(data)).slice(-1000000);
	});
	child.on("error", (exc) => {
		stderr += `sadoc: ${exc}\n`;
	});
	child.on("close", (code) => {
		conn.end(
			JSON.stringify({
				code: code ?? 1,
				stdout: stdout.slice(-1000000),
				stderr: stderr.slice(-1000000),
			}),
		);
	});
}

/** Start the helper and put the shim where the sandbox will find it. */
export function startContainerHelper(): void {
	mkdirSync(join(CONTAINER_DIR, "data"), { recursive: true });
	mkdirSync(CONTAINER_RUN, { recursive: true });
	mkdirSync(CONTAINER_BIN, { recursive: true });
	// Another session can execute the shared shim during startup. Publish a
	// complete executable in one rename instead of truncating it in place.
	const staging = mkdtempSync(join(CONTAINER_BIN, ".shim-"));
	try {
		const shim = join(staging, RUNTIME);
		writeFileSync(shim, SHIM, { mode: 0o755 });
		chmodSync(shim, 0o755);
		renameSync(shim, join(CONTAINER_BIN, RUNTIME));
	} finally {
		rmSync(staging, { recursive: true, force: true });
	}
	if (existsSync(CONTAINER_SOCKET)) {
		unlinkSync(CONTAINER_SOCKET);
	}
	// allowHalfOpen: the shim closes its end of the connection once it has
	// sent the request, and waits for the answer. Without this the server
	// would close the connection the moment it sees that end, and the answer
	// would never arrive.
	const server = createServer({ allowHalfOpen: true }, (conn) => {
		const chunks: Buffer[] = [];
		let total = 0;
		let readDone = false;
		const finishReadError = (payload: { code: number; stdout: string; stderr: string }) => {
			if (readDone) return;
			readDone = true;
			clearTimeout(readDeadline);
			chunks.length = 0;
			try {
				conn.once("finish", () => conn.destroy());
				conn.end(JSON.stringify(payload));
			} catch {
				conn.destroy();
			}
		};
		// Bound the body read so a stalled or dribbling client cannot retain
		// memory or hold an open socket indefinitely.
		const readDeadline = setTimeout(() => {
			finishReadError({ code: 1, stdout: "", stderr: "sadoc: request timed out\n" });
		}, 15_000);
		readDeadline.unref();
		conn.on("data", (chunk: Buffer) => {
			if (readDone) return;
			total += chunk.length;
			if (total > 256 * 1024) {
				finishReadError({ code: 1, stdout: "", stderr: "sadoc: request too large\n" });
				return;
			}
			chunks.push(chunk);
		});
		conn.on("end", () => {
			if (readDone) return;
			if (chunks.length === 0) {
				finishReadError({ code: 1, stdout: "", stderr: "sadoc: broken request\n" });
				return;
			}
			readDone = true;
			clearTimeout(readDeadline);
			const body = Buffer.concat(chunks);
			chunks.length = 0;
			handleContainerRequest(conn, body);
		});
		conn.on("close", () => {
			clearTimeout(readDeadline);
			if (!readDone) {
				readDone = true;
				chunks.length = 0;
			}
		});
		conn.on("error", () => {
			clearTimeout(readDeadline);
			if (!readDone) {
				readDone = true;
				chunks.length = 0;
			}
			/* the agent went away mid-request */
		});
	});
	server.on("error", (exc) => {
		process.stderr.write(`sadoc: the container helper could not start: ${exc}\n`);
	});
	server.listen(CONTAINER_SOCKET);
}

/**
 * The reason a command is not allowed, or null if it is fine.
 *
 * `allowedRuntime` is the one container runtime that may be used, if any.
 * Every other runtime is refused like any other command, and Docker always
 * is: its socket is root-equivalent, so reaching the daemon would be
 * reaching root.
 *
 * The runtime that is allowed is still bound by the container rules: no host
 * namespaces, no runtime socket, no host directories, no extra capabilities.
 */
export function policyReason(command: string, allowedRuntime: string | null): string | null {
	for (const [pattern, label] of FORBIDDEN) {
		if (pattern.test(command)) {
			return label;
		}
	}
	for (const [name, pattern, mayEnable] of RUNTIME_PATTERNS) {
		if (mayEnable && allowedRuntime && name === allowedRuntime) {
			continue;
		}
		if (pattern.test(command)) {
			return name;
		}
	}
	if (allowedRuntime) {
		for (const [pattern, label] of CONTAINER_FORBIDDEN) {
			if (pattern.test(command)) {
				return label;
			}
		}
		const outside = mountSourceViolation(command);
		if (outside) {
			return outside;
		}
	}
	return null;
}

/** Build the bubblewrap argv for a single command. */
export function buildSandbox(command: string, cwd: string, timeoutSeconds: number = COMMAND_TIMEOUT): string {
	const scratch = "/tmp/depsbot-scratch";
	const cache = TOOL_CACHE;
	const realHome = process.env.SADOC_REAL_HOME || "/root";
	// NOTE: /bin/sh is bash in POSIX mode on this box, where sourcing a missing
	// file aborts the whole script. Use bash explicitly and guard every source.
	const inner = [
		"set +e",
		"[ -r /etc/profile ] && . /etc/profile",
		`[ -r ${q(realHome)}/.profile ] && . ${q(realHome)}/.profile`,
		`export HOME=${q(scratch)}`,
		`export XDG_CACHE_HOME=${q(scratch)}/.cache`,
		// An inherited XDG_DATA_HOME points pnpm back at the read-only host
		// store even after HOME is redirected. Keep package data persistent.
		`export XDG_DATA_HOME=${q(cache)}/data`,
		// The persistent cache, named so the agent can install tools into it
		// instead of into a temporary directory that is thrown away each run.
		`export SADOC_TOOL_CACHE=${q(cache)}`,
		`export SADOC_COMMAND_TIMEOUT=${timeoutSeconds}`,
		// The package managers' caches live in the persistent cache directory,
		// not in the scratch tmpfs, so a run does not re-download the registry.
		`export CARGO_HOME=${q(cache)}/cargo`,
		`export npm_config_cache=${q(cache)}/npm`,
		`export PNPM_HOME=${q(cache)}/pnpm`,
		`export npm_config_store_dir=${q(cache)}/pnpm/store`,
		`export COREPACK_HOME=${q(cache)}/corepack`,
		`export GOCACHE=${q(cache)}/go-build`,
		`export GOPATH=${q(cache)}/go`,
		`export GOMODCACHE=${q(cache)}/go/pkg/mod`,
		`export PIP_CACHE_DIR=${q(cache)}/pip`,
		`export UV_CACHE_DIR=${q(cache)}/uv`,
		`export BUN_INSTALL_CACHE_DIR=${q(cache)}/bun`,
		`export PLAYWRIGHT_BROWSERS_PATH=${q(cache)}/ms-playwright`,
		// The runtime the agent should use, so it does not have to guess.
		...(ALLOW_CONTAINERS
			? [
				`export SADOC_CONTAINER_RUNTIME=${q(RUNTIME)}`,
				`export SADOC_CONTAINER_SOCKET=${q(CONTAINER_SOCKET)}`,
				// The shim stands in for the runtime: the real one runs outside
				// the sandbox, because bubblewrap takes away the capabilities a
				// rootless runtime needs. The path is set after the profile
				// files, which may replace it.
				`export PATH=${q(CONTAINER_BIN)}:$PATH`,
			]
			: []),
		command,
	].join("\n");
	const argv = [
		"timeout", "--kill-after=5s", `${timeoutSeconds}s`, "bwrap",
		...(ALLOW_NET ? [] : ["--unshare-net"]),
		"--unshare-pid",
		"--unshare-ipc",
		"--unshare-uts",
		"--die-with-parent",
		"--ro-bind / /",
		// Only the checked extension can contact the recipe transport. Recipe
		// shells use the normal per-session shim, including read-only checks.
		...(process.env.SADOC_HOST_TRANSPORT === "1" ? ["--tmpfs /run"] : []),
		// --dev /dev must come *after* --ro-bind / /, otherwise the read-only
		// bind of / shadows it and /dev/null is not writable.
		"--dev /dev",
		"--proc /proc",
		// Mount order matters: --tmpfs /tmp replaces /tmp entirely, so the
		// workspace bind has to come *after* it or it is shadowed away.
		"--tmpfs /tmp",
		// Custom tasks only need the checkout and tool cache from the operator's home.
		...(process.env.SADOC_RESTRICT_CHECKOUT === "1" ? [`--tmpfs ${q(realHome)}`, "--tmpfs /run/user"] : []),
		...(RELEASE_INPUTS ? [
			`--ro-bind ${q(RELEASE_INPUTS)} ${q(RELEASE_INPUT_MOUNT)}`,
			`--setenv SADOC_RELEASE_INPUTS ${q(RELEASE_INPUT_MOUNT)}`,
		] : []),
		`--dir ${q(scratch)}`,
		`--dir ${q(cache)}`,
		`--bind ${q(cache)} ${q(cache)}`,
		// Bind the workspace last so a cache inside it cannot reopen writes.
		`${readOnly ? "--ro-bind" : "--bind"} ${q(WORKSPACE)} ${q(WORKSPACE)}`,
		// Explicit chdir: without it bubblewrap may fall back to $HOME, which
		// would put the agent in the scratch dir and lose repo writes.
		`--chdir ${q(WORKSPACE)}`,
		"--setenv HOME /tmp/depsbot-scratch",
		"--setenv TMPDIR /tmp",
		"--setenv SADOC_SANDBOX 1",
		// NOTE: the inner script must be quoted, otherwise the *outer* shell that
		// pi spawns splits it on ";" / "||" and runs parts outside the sandbox.
		"bash", "-c", q(inner),
	];
	return argv.join(" ");
}

export default function (pi: ExtensionAPI) {
	let reportOnly = false;
	let toolsBeforeRestriction: string[] = [];
	pi.on("before_agent_start", (event: any) => {
		// Custom continuations/retries must not lift a turn's restrictions.
		if (event.messageType !== "user") return;
		const prompt = String(event.prompt ?? "");
		const nextReport = prompt.startsWith("[SADOC_REPORT_ONLY]\n");
		const nextReadOnly = prompt.startsWith("[SADOC_READ_ONLY]\n");
		if (!reportOnly && !readOnly && (nextReport || nextReadOnly)) {
			toolsBeforeRestriction = pi.getActiveTools();
		}
		if (nextReport) pi.setActiveTools([]);
		else if (nextReadOnly) pi.setActiveTools(toolsBeforeRestriction.filter(name => READ_ONLY_TOOLS.has(name)));
		else if (reportOnly || readOnly) pi.setActiveTools(toolsBeforeRestriction);
		reportOnly = nextReport;
		readOnly = nextReadOnly;
	});
	const failures = new Map<string, number>();
	const commands = new Map<string, string>();
	pi.on("tool_execution_end", (event: any) => {
		const command = commands.get(event.toolCallId);
		commands.delete(event.toolCallId);
		if (command === undefined) return;
		if (event.isError) failures.set(command, (failures.get(command) || 0) + 1);
		else failures.delete(command);
	});
	if (ALLOW_CONTAINERS) {
		// The runtime runs outside the sandbox; the shim inside it hands the
		// request over here.
		startContainerHelper();
	}
	// RPC `bash` is a user command, not a model tool call. It does not pass
	// through tool_call, but runs the same discovered, untrusted build recipe.
	pi.on("user_bash", (event: any) => {
		const command = String(event.command ?? "");
		const label = policyReason(command, ALLOW_CONTAINERS ? RUNTIME : null);
		if (label) {
			return { result: {
				output: `Blocked by sadoc policy: ${label}`,
				exitCode: 1, cancelled: false, truncated: false,
			} };
		}
		const local = createLocalBashOperations();
		return { operations: {
			exec(command: string, cwd: string, options: any) {
				return local.exec(buildSandbox(command, cwd, 1800), cwd, options);
			},
		} };
	});

	pi.on("tool_call", async (event: any) => {
		if (reportOnly) {
			return { block: true, reason: "Report formatting only: return the complete report without tools." };
		}
		if (readOnly && !READ_ONLY_TOOLS.has(event.toolName)) {
			return { block: true, reason: "Read-only assessment: inspect sources without modifying the checkout." };
		}
		if (SHELL_TOOLS.has(event.toolName)) {
			const command = String(event.input.command ?? "");
			// The runtime is allowed here too when it has been enabled: the model
			// has to be able to build and run a container while it works out how
			// the project builds, or it can never discover such a recipe.
			const label = policyReason(command, ALLOW_CONTAINERS ? RUNTIME : null);
			if (label) {
				return {
					block: true,
					reason:
						`Blocked by sadoc policy: "${label}" is not allowed in the agent sandbox. ` +
						`The orchestrator owns all remote state (push, PR create, PR merge).`,
				};
			}
			const running = [...commands.values()].filter(value => value === command).length;
			if (DISCOVERY && (failures.get(command) || 0) + running >= 2) {
				return { block: true, reason: "Two attempts of this command failed or are still running. Inspect their results and fix the cause, or report blocked/baseline_failed; do not repeat it." };
			}
			if (DISCOVERY) commands.set(event.toolCallId, command);
			const requested = Number(event.input.timeout);
			const limit = Number.isFinite(requested) && requested > 0 ? Math.min(requested, COMMAND_TIMEOUT) : COMMAND_TIMEOUT;
			// Mutate in place: pi executes the (mutated) command and timeout.
			event.input.timeout = limit;
			event.input.command = buildSandbox(command, String(event.input.cwd ?? WORKSPACE), limit);
			return undefined;
		}

		if (APP_SANDBOX && ["read", "grep", "find", "ls", "write", "edit"].includes(event.toolName)) {
			const target = resolve(WORKSPACE, String(event.input.path ?? "."));
			try {
				if (!within(WORKSPACE, target) || within(join(WORKSPACE, ".git"), target)) {
					return { block: true, reason: "File tools are restricted to the checkout." };
				}
			} catch {
				return { block: true, reason: "Could not validate the requested path." };
			}
		}
		if (event.toolName === "write" || event.toolName === "edit") {
			const path = String(event.input.path ?? "");
			const abs = path.startsWith("/") ? path : `${WORKSPACE}/${path}`;
			if (!abs.startsWith(WORKSPACE)) {
				return { block: true, reason: `Writes are restricted to the workspace (${WORKSPACE}).` };
			}
		}
		return undefined;
	});
}
