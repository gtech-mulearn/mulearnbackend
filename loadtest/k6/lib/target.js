/**
 * Where a load test may run (issue 0038): this machine, or staging. Never production and never the
 * shared development server, which real people use and whose database is theirs
 * (docs/architecture/09-performance-and-caching.md#load-tests).
 *
 * The rule allows rather than refuses: a host is used only when it is this machine, a staging
 * host of ours (the label right before mulearn.org has "staging" in it: staging.mulearn.org,
 * be-staging.mulearn.org, api.staging.mulearn.org; not staging.dev.mulearn.org, which is in dev's
 * zone), or a host named in ALLOW_HOST. ALLOW_HOST lists hosts separated by
 * commas, and each must be private: an RFC 1918, shared (100.64/10) or IPv6 unique-local address,
 * or a name no public DNS answers (one label, or one ending in .internal, .local, .lan,
 * .home.arpa, .test or .localhost). So a public address, which production's could be, is never
 * allowed. Every other mulearn.org host is refused, whatever ALLOW_HOST says.
 *
 * It checks names and addresses, not where they lead: a staging name pointed at production would
 * pass, and so would a private address or internal name that reaches production (a VPC, a
 * tailnet, internal DNS). Check what a name resolves to before a run.
 *
 * Plain JavaScript with no k6 imports, so node runs its tests (tests/test_loadtest.py).
 */

const OUR_DOMAIN = "mulearn.org";
const LOCAL_HOSTS = new Set(["localhost", "::1", "0.0.0.0", "host.docker.internal"]);
// Names under these no public DNS answers (RFC 6761, RFC 6762, RFC 8375, ICANN's .internal).
const PRIVATE_SUFFIXES = [".internal", ".local", ".lan", ".home.arpa", ".test", ".localhost"];

// An origin only: scheme, a plain host (letters, digits, dots, hyphens, or an IPv6 literal) and a
// port. No user info ("http://localhost@example.org"), path, query or encoded characters.
const ORIGIN = /^(https?):\/\/(\[[0-9a-f:.]+\]|[a-z0-9.-]+)(?::(\d{1,5}))?\/?$/i;

/** A URL's scheme, host and port, or null when it isn't a plain http(s) origin. */
export function parseOrigin(url) {
  const match = ORIGIN.exec(typeof url === "string" ? url.trim() : "");
  if (!match) return null;
  const host = match[2]
    .toLowerCase()
    .replace(/^\[|\]$/g, "")
    .replace(/\.+$/, "");
  if (!host) return null;
  return {
    scheme: match[1].toLowerCase(),
    host,
    hostText: match[2].toLowerCase(),
    port: match[3] ?? null,
  };
}

/** Whether a host is ours. */
function ours(host) {
  return host === OUR_DOMAIN || host.endsWith(`.${OUR_DOMAIN}`);
}

/** Whether one of ours is a staging host: the label right before mulearn.org has "staging" in it. */
function staging(host) {
  if (!ours(host) || host === OUR_DOMAIN) return false;
  const zone = host.slice(0, -(OUR_DOMAIN.length + 1)).split(".").at(-1);
  return zone.split("-").includes("staging");
}

function local(host) {
  if (LOCAL_HOSTS.has(host)) return true;
  // 127.0.0.0/8 in plain dotted decimal: 127.000.000.001 or 127.1.2.999 isn't an address to k6,
  // which would look it up as a name.
  const v4 = /^127\.(0|[1-9]\d{0,2})\.(0|[1-9]\d{0,2})\.(0|[1-9]\d{0,2})$/.exec(host);
  return Boolean(v4) && v4.slice(1).every((part) => Number(part) <= 255);
}

/** Whether a host can only be reached from a private network: see the rule above. */
export function privateHost(host) {
  // Dotted decimal only: a leading zero reads as octal to some resolvers (010 is 8).
  const v4 = /^(0|[1-9]\d{0,2})\.(0|[1-9]\d{0,2})\.(0|[1-9]\d{0,2})\.(0|[1-9]\d{0,2})$/.exec(host);
  if (v4) {
    const [a, b] = [Number(v4[1]), Number(v4[2])];
    if (v4.slice(1).some((part) => Number(part) > 255)) return false;
    return (
      a === 10 ||
      (a === 172 && b >= 16 && b <= 31) ||
      (a === 192 && b === 168) ||
      (a === 100 && b >= 64 && b <= 127)
    );
  }
  // fc00::/7: the first group written in full, fc00 to fdff ("fc::" is 00fc).
  if (host.includes(":")) return /^f[cd][0-9a-f]{2}:/.test(host);
  // Any other form of an address: short (10.1), octal (010.0.0.1), whole (167772161) or hex.
  if (/^[0-9.]+$/.test(host) || /^0x[0-9a-f]+$/.test(host) || /^\d/.test(host.split(".").at(-1))) {
    return false;
  }
  return !host.includes(".") || PRIVATE_SUFFIXES.some((suffix) => host.endsWith(suffix));
}

/**
 * The origin a run may load, as `scheme://host[:port]`; throws an Error saying why when it may not.
 * `name` is the setting it came from, for the message. `allowHost` names more hosts on purpose,
 * separated by commas, such as a staging box reached by its private address and its toxiproxy;
 * each must be private, and none can allow one of ours that isn't staging.
 */
export function checkTarget(url, allowHost = "", name = "BASE_URL") {
  const origin = parseOrigin(url);
  if (!origin) {
    throw new Error(
      `${name} must be an http(s) origin such as http://localhost:8000, not ${JSON.stringify(url ?? "")}.`,
    );
  }
  const { scheme, host, hostText, port } = origin;
  if (ours(host) && !staging(host)) {
    throw new Error(
      `Refusing ${host} in ${name}: load tests run against staging or this machine, never production or the shared development server (loadtest/README.md).`,
    );
  }
  if (local(host) || staging(host)) {
    return `${scheme}://${hostText}${port ? `:${port}` : ""}`;
  }
  const named = String(allowHost ?? "")
    .split(",")
    .map((entry) => entry.trim().toLowerCase().replace(/^\[|\]$/g, "").replace(/\.+$/, ""))
    .filter(Boolean);
  if (!named.includes(host)) {
    throw new Error(
      `Refusing ${host} in ${name}: it isn't this machine or a staging host. If it is a private staging host, name it with -e ALLOW_HOST=${host}.`,
    );
  }
  if (!privateHost(host)) {
    throw new Error(
      `Refusing ${host} in ${name}: ALLOW_HOST takes only private addresses and internal names, and a public one could be production's. Use the staging host's name (loadtest/README.md).`,
    );
  }
  return `${scheme}://${hostText}${port ? `:${port}` : ""}`;
}
