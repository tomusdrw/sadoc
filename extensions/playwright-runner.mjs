// Execute from the repository/package directory after a locked dependency install:
// node "$SADOC_PLAYWRIGHT_RUNNER" [--database NAME | --network NAME] [--postgres-env NAME] [--browser ENGINE] -- COMMAND...
// node "$SADOC_PLAYWRIGHT_RUNNER" --image-only (for a separately validated container recipe)
// The runtime is the policy-enforcing shim installed by sandbox.ts, never Docker.
import { spawnSync } from "node:child_process";
import { readFileSync, realpathSync } from "node:fs";
import { createRequire } from "node:module";
import { isAbsolute, join, relative } from "node:path";
import { parseArgs } from "node:util";

// Serialized into the container so no mount outside workspace/cache is needed.
async function preflight(packageName, expectedVersion, browsers, postgresEnv) {
    async function withCleanup(check, close) {
        try {
            await check();
        } catch (error) {
            try { await close(); }
            catch (cleanupError) { console.error("Preflight cleanup failed:", cleanupError); }
            throw error;
        }
        await close();
    }
    const require = (await import("node:module")).createRequire(process.cwd() + "/package.json");
    const actual = require(packageName + "/package.json").version;
    if (actual !== expectedVersion) throw Error(`Playwright changed: ${expectedVersion} -> ${actual}`);
    const playwright = require(packageName);
    for (const name of browsers) {
        const browser = await playwright[name].launch({
            headless: true, timeout: 30000,
            ...(name === "chromium" ? { chromiumSandbox: true } : {}),
        });
        await withCleanup(async () => {
            const page = await browser.newPage();
            await page.setContent("<title>sadoc</title>", { timeout: 10000 });
            if (await page.title() !== "sadoc") throw Error(`${name} did not render`);
            console.log(`${name}: launch/render passed`);
        }, () => browser.close());
    }
    if (postgresEnv) {
        let pg;
        try { pg = require.resolve("pg"); }
        catch (error) { if (error.code !== "MODULE_NOT_FOUND") throw error; }
        if (!pg) {
            const postgres = require("postgres");
            const sql = postgres(process.env[postgresEnv], {
                max: 1, connect_timeout: 10, connection: { statement_timeout: 10000 },
            });
            await withCleanup(async () => {
                await sql`SELECT 1`;
                console.log("PostgreSQL: authenticated query passed");
            }, () => sql.end({ timeout: 1 }));
            return;
        }
        const { Client } = require(pg);
        const client = new Client({ connectionString: process.env[postgresEnv],
            connectionTimeoutMillis: 10000, query_timeout: 10000 });
        await withCleanup(async () => {
            await client.connect();
            await client.query("SELECT 1");
            console.log("PostgreSQL: authenticated query passed");
        }, () => client.end());
    }
}

try {
    const { values, positionals } = parseArgs({
        options: { network: { type: "string" }, database: { type: "string" },
            browser: { type: "string", multiple: true }, "postgres-env": { type: "string" },
            "image-only": { type: "boolean" } },
        allowPositionals: true,
    });
    if (process.env.SADOC_SANDBOX !== "1" || process.env.SADOC_CONTAINER_RUNTIME !== "podman") {
        throw Error("The Playwright runner requires Sadoc's sandbox with Podman enabled");
    }
    if (values["image-only"] && (positionals.length || values.network || values.database || values.browser || values["postgres-env"])) {
        throw Error("--image-only cannot be combined with a test command or container options");
    }
    if (!values["image-only"] && !positionals.length) throw Error("Supply the test command after --");
    const workspace = realpathSync(process.env.SADOC_WORKSPACE);
    const cache = realpathSync(process.env.SADOC_TOOL_CACHE);
    const cwd = realpathSync(process.cwd());
    const rel = relative(workspace, cwd);
    if (rel === ".." || rel.startsWith("../") || isAbsolute(rel)) {
        throw Error("Run from a package inside the disposable workspace");
    }
    if ([workspace, cache].some(path => path.includes(":"))) throw Error("Mount paths cannot contain ':'");
    const require = createRequire(join(cwd, "package.json"));
    let packageName;
    let version;
    for (const name of ["playwright", "@playwright/test"]) {
        let path;
        try { path = require.resolve(name + "/package.json"); }
        catch (error) { if (error.code === "MODULE_NOT_FOUND") continue; throw error; }
        const installed = JSON.parse(readFileSync(path, "utf8")).version;
        if (packageName && installed !== version) {
            throw Error("Installed playwright and @playwright/test have different versions; use a consistent locked install");
        }
        packageName ??= name;
        version = installed;
    }
    if (!packageName) throw Error("Install the project's locked Playwright dependencies first");
    if (typeof version !== "string" || !/^\d+\.\d+\.\d+$/.test(version)) {
        throw Error("A stable, exact installed Playwright version is required");
    }
    const image = `mcr.microsoft.com/playwright:v${version}-noble`;
    if (values["image-only"]) {
        console.log(image);
        process.exit(0);
    }
    const engines = ["chromium", "firefox", "webkit"];
    const browsers = [...new Set(values.browser ?? engines)];
    if (browsers.some(name => !engines.includes(name))) throw Error("Unknown Playwright browser engine");
    if (values.network && values.database) throw Error("Choose one database or network namespace");
    const network = values.database ? "container:" + values.database : values.network;
    const postgresEnv = values["postgres-env"];
    if (postgresEnv && (!/^[A-Za-z_][A-Za-z_0-9]*$/.test(postgresEnv) || !process.env[postgresEnv])) {
        throw Error("--postgres-env must name a nonempty local test database variable");
    }
    const smoke = `(${preflight.toString()})(${JSON.stringify(packageName)}, ${JSON.stringify(version)}, ${JSON.stringify(browsers)}, ${JSON.stringify(postgresEnv ?? null)}).catch(e => { console.error(e); process.exitCode = 1; });`;
    let argv;
    if (process.env.SADOC_HOST_TRANSPORT === "1") {
        argv = ["sadoc-playwright", image, network ?? "none",
            postgresEnv ? `${postgresEnv}=${process.env[postgresEnv]}` : "", smoke, ...positionals];
    } else {
        const userns = values.database ? "container:" + values.database : "keep-id";
        argv = ["run", "--rm", "--init", "--userns=" + userns, "--user", `${process.getuid()}:${process.getgid()}`,
            "--shm-size=1g", "--volume", `${workspace}:${workspace}:rw`,
            "--volume", `${cache}:${cache}:rw`, "--workdir", cwd,
            "--env", "HOME=/tmp/sadoc-playwright", "--env", "PLAYWRIGHT_BROWSERS_PATH=/ms-playwright",
            "--env", `SADOC_TOOL_CACHE=${cache}`, "--env", `COREPACK_HOME=${cache}/corepack`,
            "--env", `npm_config_cache=${cache}/npm`];
        if (network) argv.push("--network", network);
        if (postgresEnv) argv.push("--env", `${postgresEnv}=${process.env[postgresEnv]}`);
        argv.push(image, "bash", "-e", "-o", "pipefail", "-c",
            'mkdir -p "$HOME"\nnode -e "$1"\nshift\nexec "$@"', "sadoc-playwright", smoke, ...positionals);
    }
    console.log(`Playwright ${version}: preflight and tests inside ${image}`);
    const child = spawnSync("podman", argv, { stdio: "inherit" });
    if (child.error) throw child.error;
    process.exitCode = child.status ?? 1;
} catch (error) {
    console.error(error.message);
    process.exitCode = 1;
}
