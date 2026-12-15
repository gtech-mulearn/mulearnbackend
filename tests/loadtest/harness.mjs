// Runs a k6 scenario under node with k6's modules stubbed, for tests/test_loadtest.py (issue 0038).
//
// Input on stdin, JSON:
//   script     the scenario's file name in loadtest/k6/, or a lib file to load ("lib/target.js")
//   env        k6's __ENV
//   files      what open(path) gives, by path
//   responses  [{ method, url, status, body, duration, times }]: url is a regex; the first match
//              answers, at most `times` times when given; a request nothing matches gets 599
//   random     the values Math.random() gives, in order (then 0)
//   steps      [{ call, advanceMs, vu }]: call is "setup", "default", "teardown" or another
//              export; advanceMs moves the clock first; vu is __VU (1 by default, 0 for setup)
//   probe      [{ fn, args }]: an export to call with args, or to read when it isn't a function;
//              each result or error is reported
// Output on stdout, JSON: { options, requests, checks, metrics, probes, error }.
//
// The scenario's files are copied to a temporary folder and their k6 imports pointed at stubs
// there, so this runs on any node with ES modules, without loader hooks.
import {
  cpSync,
  mkdtempSync,
  readdirSync,
  readFileSync,
  rmSync,
  writeFileSync,
} from "node:fs";
import { tmpdir } from "node:os";
import { dirname, join, resolve } from "node:path";
import { fileURLToPath, pathToFileURL } from "node:url";

const repo = resolve(dirname(fileURLToPath(import.meta.url)), "..", "..");
const input = JSON.parse(readFileSync(0, "utf8"));

const state = { requests: [], checks: [], metrics: [] };
const rules = input.responses ?? [];
state.request = (method, url, body, params) => {
  state.requests.push({
    method,
    url,
    body: body ?? null,
    headers: params.headers ?? {},
    tags: params.tags ?? {},
    expected: params.responseCallback?.expectedStatuses ?? null,
  });
  const rule = rules.find(
    (r) =>
      r.method === method &&
      new RegExp(r.url).test(url) &&
      (r.times === undefined || r.times > 0),
  );
  if (rule?.times !== undefined) rule.times -= 1;
  const answer = rule ?? { status: 599 };
  const text =
    answer.body === undefined
      ? ""
      : typeof answer.body === "string"
        ? answer.body
        : JSON.stringify(answer.body);
  return {
    status: answer.status,
    body: text,
    timings: { duration: answer.duration ?? 10 },
    json() {
      return JSON.parse(text);
    },
  };
};
globalThis.__k6 = state;

const STUBS = {
  "k6": `const s = globalThis.__k6;
export function check(value, sets) {
  for (const [name, fn] of Object.entries(sets)) s.checks.push({ name, ok: Boolean(fn(value)) });
  return true;
}
export function sleep() {}
export function fail(message) { throw new Error(message); }
`,
  "k6/http": `const s = globalThis.__k6;
const call = (method) => (url, body, params) => s.request(method, url, body, params ?? {});
export default {
  get: (url, params) => s.request("GET", url, null, params ?? {}),
  post: call("POST"),
  put: call("PUT"),
  patch: call("PATCH"),
  del: call("DELETE"),
  expectedStatuses: (...statuses) => ({ expectedStatuses: statuses }),
};
`,
  "k6/metrics": `const s = globalThis.__k6;
class Metric {
  constructor(name) { this.name = name; }
  add(value) { s.metrics.push({ name: this.name, value }); }
}
export class Rate extends Metric {}
export class Trend extends Metric {}
export class Counter extends Metric {}
`,
};

/** Every scenario and lib file under a folder, so a k6 import in any of them reaches a stub. */
function scripts(folder) {
  return readdirSync(folder, { withFileTypes: true }).flatMap((entry) => {
    const path = join(folder, entry.name);
    if (entry.isDirectory()) return scripts(path);
    return entry.name.endsWith(".js") && !entry.name.startsWith("__stub_") ? [path] : [];
  });
}

const work = mkdtempSync(join(tmpdir(), "k6-harness-"));
let output;
try {
  cpSync(join(repo, "loadtest", "k6"), work, { recursive: true });
  writeFileSync(join(work, "package.json"), '{"type": "module"}\n');
  const stubFiles = {};
  for (const [name, text] of Object.entries(STUBS)) {
    const file = join(work, `__stub_${name.replace("/", "_")}.js`);
    writeFileSync(file, text);
    stubFiles[name] = pathToFileURL(file).href;
  }
  for (const file of scripts(work)) {
    let text = readFileSync(file, "utf8");
    for (const [spec, url] of Object.entries(stubFiles)) {
      text = text.replaceAll(`from "${spec}";`, `from "${url}";`);
    }
    writeFileSync(file, text);
  }

  globalThis.__ENV = input.env ?? {};
  globalThis.__VU = 0;
  const files = input.files ?? {};
  globalThis.open = (path) => {
    if (Object.hasOwn(files, path)) return files[path];
    throw new Error(`open: no file ${path}`);
  };
  const randoms = [...(input.random ?? [])];
  Math.random = () => (randoms.length ? randoms.shift() : 0);
  const realNow = Date.now;
  let offset = 0;
  Date.now = () => realNow() + offset;

  let module = null;
  let error = null;
  const probes = [];
  try {
    module = await import(pathToFileURL(join(work, input.script)).href);
    for (const probe of input.probe ?? []) {
      try {
        const member = module[probe.fn];
        probes.push({
          value:
            typeof member === "function"
              ? member(...(probe.args ?? []))
              : member,
        });
      } catch (e) {
        probes.push({ error: String(e.message ?? e) });
      }
    }
    let data;
    for (const step of input.steps ?? []) {
      offset += step.advanceMs ?? 0;
      const setupOrTeardown = step.call === "setup" || step.call === "teardown";
      globalThis.__VU = step.vu ?? (setupOrTeardown ? 0 : 1);
      if (step.call === "setup") {
        data = await module.setup();
      } else {
        const fn = step.call === "default" ? module.default : module[step.call];
        if (typeof fn !== "function") throw new Error(`no export ${step.call}`);
        await fn(data);
      }
    }
  } catch (e) {
    error = String(e.message ?? e);
  }
  output = {
    options: module?.options ?? null,
    requests: state.requests,
    checks: state.checks,
    metrics: state.metrics,
    probes,
    error,
  };
} finally {
  rmSync(work, { recursive: true, force: true });
}
process.stdout.write(JSON.stringify(output));
