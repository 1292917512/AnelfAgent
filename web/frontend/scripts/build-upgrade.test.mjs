import assert from "node:assert/strict";
import { execSync } from "node:child_process";
import { copyFile, mkdir, mkdtemp, readFile, rm, writeFile } from "node:fs/promises";
import os from "node:os";
import path from "node:path";
import test from "node:test";

test("a deployed build picks up the pulled lockfile with its existing node_modules", async (t) => {
  const root = await mkdtemp(path.join(os.tmpdir(), "anelf-web-upgrade-"));
  t.after(async () => {
    assert.equal(path.dirname(root), path.resolve(os.tmpdir()));
    assert.ok(path.basename(root).startsWith("anelf-web-upgrade-"));
    await rm(root, { recursive: true, force: true });
  });
  const frontend = path.join(root, "web/frontend");
  for (const dir of ["web/frontend/scripts", "entities", "channels"]) {
    await mkdir(path.join(root, dir), { recursive: true });
  }
  const { scripts } = JSON.parse(await readFile(new URL("../package.json", import.meta.url), "utf8"));
  await copyFile(new URL("./module-links.mjs", import.meta.url), path.join(frontend, "scripts/module-links.mjs"));
  for (const name of ["old-package", "new-runtime", "new-compiler"]) {
    const dir = path.join(root, name);
    await mkdir(dir);
    await writeFile(path.join(dir, "package.json"), JSON.stringify({ name, version: "1.0.0" }));
  }
  const manifest = {
    name: "build-fixture", version: "1.0.0", private: true,
    scripts: { prebuild: scripts.prebuild, build: "node verify.cjs" },
    dependencies: { "old-package": "file:../../old-package" },
  };
  const manifestPath = path.join(frontend, "package.json");
  const lockPath = path.join(frontend, "package-lock.json");
  const options = {
    cwd: frontend,
    env: { ...process.env, NODE_ENV: "production", npm_config_offline: "true", npm_config_cache: path.join(root, "cache") },
  };
  await writeFile(manifestPath, JSON.stringify(manifest));
  execSync("npm install --no-audit --no-fund", options);

  manifest.dependencies["new-runtime"] = "file:../../new-runtime";
  manifest.devDependencies = { "new-compiler": "file:../../new-compiler" };
  await writeFile(manifestPath, JSON.stringify(manifest));
  execSync("npm install --package-lock-only --include=dev --no-audit --no-fund", options);
  const pulledLock = await readFile(lockPath, "utf8");
  await assert.rejects(readFile(path.join(frontend, "node_modules/new-runtime/package.json")), { code: "ENOENT" });
  await writeFile(path.join(frontend, "verify.cjs"),
    'for (const name of ["old-package", "new-runtime", "new-compiler"]) require.resolve(name + "/package.json");\n');

  execSync("npm run build", options);
  assert.equal(await readFile(lockPath, "utf8"), pulledLock);
});
