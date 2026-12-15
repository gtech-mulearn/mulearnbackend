/**
 * Slow dependency (issue 0038): the auth server answers LATENCY_MS late for SLOW_FOR while learners
 * read at 60% of the steady rate, then it recovers.
 *
 *   k6 run -e BASE_URL=https://staging.mulearn.org -e ALLOW_HOST=toxiproxy.internal \
 *          -e TOXIPROXY_URL=http://toxiproxy.internal:8474 loadtest/k6/slow_dependency.js
 *
 * Needs toxiproxy between the backend and the auth server, the backend's AUTH_DOMAIN pointed at the
 * proxy (loadtest/README.md). The users sign in first, before the auth server is slowed.
 *
 * Settings (-e NAME=value), besides BASE_URL, USERS_FILE and ALLOW_HOST as in steady_state.js:
 *   TOXIPROXY_URL  toxiproxy's API; staging or this machine only. Required.
 *   PROXY          the toxiproxy proxy in front of the auth server. Default "authserver".
 *   RATE           the steady rate, a whole number; learners read at LOAD_SHARE of it. Default 20.
 *   LOAD_SHARE     the share of RATE, at most 1. Default 0.6.
 *   AUTH_RATE      session renewals a second while slow, and from 60 s after recovery, a whole
 *                  number. Default 1.
 *   LATENCY_MS     how late the auth server answers. Default 5000, at most 30000.
 *   SLOW_FOR       how long it stays slow. Default 5m, at most 10m: the run must end within the
 *                  15 minutes the access tokens from the sign-in last.
 *
 * Passes when:
 *   - learner requests answer within 1 s at the 99th percentile, while auth is slow and after, and
 *     fewer than 0.5% of them fail (a fast 500 or 403 still fails);
 *   - every renewal while auth is slow ends within 2.5 s, as a 503 (fail fast, never a 30 s hang);
 *   - renewals work again from 60 s after auth recovers.
 */
import { check } from "k6";
import http from "k6/http";
import { Rate } from "k6/metrics";
import {
  durationSeconds,
  pickRoute,
  positiveInteger,
  positiveNumber,
  readUsers,
  tokensOf,
} from "./lib/settings.js";
import { checkTarget } from "./lib/target.js";

const BASE = checkTarget(__ENV.BASE_URL, __ENV.ALLOW_HOST, "BASE_URL");
const TOXIPROXY = checkTarget(__ENV.TOXIPROXY_URL, __ENV.ALLOW_HOST, "TOXIPROXY_URL");
const USERS = readUsers((path) => open(path), __ENV.USERS_FILE);
const PROXY = __ENV.PROXY || "authserver";
if (!/^[A-Za-z0-9_.-]+$/.test(PROXY)) {
  throw new Error(`PROXY must be a toxiproxy proxy name, not ${JSON.stringify(PROXY)}.`);
}
const RATE = positiveInteger(__ENV.RATE, 20, "RATE");
const LOAD_SHARE = positiveNumber(__ENV.LOAD_SHARE, 0.6, "LOAD_SHARE");
if (LOAD_SHARE > 1) throw new Error(`LOAD_SHARE is a share of RATE, at most 1, not ${LOAD_SHARE}.`);
const AUTH_RATE = positiveInteger(__ENV.AUTH_RATE, 1, "AUTH_RATE");
const LATENCY_MS = positiveNumber(__ENV.LATENCY_MS, 5000, "LATENCY_MS");
if (LATENCY_MS > 30000) throw new Error(`LATENCY_MS can be at most 30000, not ${LATENCY_MS}.`);
const SLOW_SECONDS = durationSeconds(__ENV.SLOW_FOR || "5m", "SLOW_FOR");
if (SLOW_SECONDS > 600) {
  throw new Error("SLOW_FOR can be at most 10m: the run must end before the access tokens lapse.");
}
// The toxic comes off once the last renewal sent while auth was slow has had its whole latency to
// end: toxiproxy lets held answers through at once when a toxic goes, and a renewal still in flight
// would then come back late but not as a 503, and count against auth_failed_fast.
const LIFT_SECONDS = SLOW_SECONDS + Math.ceil(LATENCY_MS / 1000) + 1;
// After the auth server recovers: 60 s to recover, then 60 s in which renewals must work.
const RECOVER_SECONDS = 60;
const CHECK_SECONDS = 60;

export const SIGN_IN = "/api/v1/auth/user-authentication/";
export const REFRESH = "/api/v1/auth/refresh-token/";
export const TOXIC = "loadtest-latency";
const JSON_HEADERS = { "Content-Type": "application/json" };

// Renewals while auth is slow that ended as a 503 within 2.5 s.
const failedFast = new Rate("auth_failed_fast");
// Renewals from 60 s after auth recovered that worked.
const recovered = new Rate("auth_recovered");

export const options = {
  scenarios: {
    learners: {
      executor: "constant-arrival-rate",
      rate: Math.max(1, Math.round(RATE * LOAD_SHARE)),
      timeUnit: "1s",
      duration: `${LIFT_SECONDS + RECOVER_SECONDS + CHECK_SECONDS}s`,
      preAllocatedVUs: RATE,
      maxVUs: RATE * 10,
      exec: "learner",
    },
    auth_slow: {
      executor: "constant-arrival-rate",
      rate: AUTH_RATE,
      timeUnit: "1s",
      duration: `${SLOW_SECONDS}s`,
      preAllocatedVUs: 5,
      // Each call may take up to the whole latency when the backend doesn't fail fast.
      maxVUs: Math.ceil(AUTH_RATE * (LATENCY_MS / 1000 + 1)) + 5,
      exec: "authWhileSlow",
    },
    lift: {
      executor: "shared-iterations",
      iterations: 1,
      vus: 1,
      startTime: `${LIFT_SECONDS}s`,
      exec: "lift",
    },
    recovery: {
      executor: "constant-arrival-rate",
      rate: AUTH_RATE,
      timeUnit: "1s",
      startTime: `${LIFT_SECONDS + RECOVER_SECONDS}s`,
      duration: `${CHECK_SECONDS}s`,
      preAllocatedVUs: 5,
      maxVUs: 20,
      exec: "authAfterRecovery",
    },
  },
  thresholds: {
    "http_req_duration{kind:learner}": ["p(99)<1000"],
    // A fast error passes the duration threshold, so learner reads must also succeed, as in the
    // steady-state run (k6 counts any answer outside 200-399 as failed).
    "http_req_failed{kind:learner}": ["rate<0.005"],
    "http_req_duration{scenario:auth_slow}": ["max<2500"],
    auth_failed_fast: ["rate>=0.99"],
    auth_recovered: ["rate>=0.99"],
  },
};

const TOXICS = () => `${TOXIPROXY}/proxies/${PROXY}/toxics`;

/** Takes off the latency toxic; a toxic that isn't there (404) is fine. */
function removeToxic() {
  return http.del(`${TOXICS()}/${TOXIC}`, null, {
    tags: { kind: "control" },
    responseCallback: http.expectedStatuses(204, 404),
  });
}

function tokensFrom(res) {
  if (res.status !== 200) return { access: "", refresh: "" };
  try {
    return tokensOf(res.json());
  } catch {
    return { access: "", refresh: "" };
  }
}

/** Signs the users in while auth is healthy, then slows the auth server. */
export function setup() {
  const signedIn = USERS.map((user, index) => {
    const res = http.post(`${BASE}${SIGN_IN}`, JSON.stringify(user), {
      headers: JSON_HEADERS,
      tags: { kind: "auth", name: "sign-in" },
    });
    const tokens = tokensFrom(res);
    if (!tokens.access || !tokens.refresh) {
      throw new Error(`Test user ${index} couldn't sign in (HTTP ${res.status}).`);
    }
    return tokens;
  });
  removeToxic();
  const added = http.post(
    TOXICS(),
    JSON.stringify({
      name: TOXIC,
      type: "latency",
      stream: "downstream",
      toxicity: 1,
      attributes: { latency: LATENCY_MS, jitter: 0 },
    }),
    { headers: JSON_HEADERS, tags: { kind: "control" } },
  );
  if (added.status !== 200) {
    throw new Error(`toxiproxy refused the latency toxic on proxy ${PROXY} (HTTP ${added.status}).`);
  }
  return signedIn;
}

function userFor(signedIn) {
  return signedIn[(__VU - 1) % signedIn.length];
}

export function learner(signedIn) {
  const route = pickRoute(Math.random());
  const res = http.get(`${BASE}${route.path}`, {
    headers: { Authorization: `Bearer ${userFor(signedIn).access}` },
    tags: { kind: "learner", name: route.name },
  });
  check(res, { "learner route answered 200": (r) => r.status === 200 });
}

function renewal(signedIn, name) {
  return http.post(
    `${BASE}${REFRESH}`,
    JSON.stringify({ refreshToken: userFor(signedIn).refresh }),
    {
      headers: JSON_HEADERS,
      tags: { kind: "auth", name },
      // A 503 is the answer wanted while auth is slow: it isn't a failed request here.
      responseCallback: http.expectedStatuses({ min: 200, max: 299 }, 503),
    },
  );
}

export function authWhileSlow(signedIn) {
  const res = renewal(signedIn, "refresh-while-slow");
  failedFast.add(res.status === 503 && res.timings.duration < 2500);
}

export function lift() {
  const res = removeToxic();
  check(res, { "latency toxic removed": (r) => r.status === 204 || r.status === 404 });
}

export function authAfterRecovery(signedIn) {
  const res = renewal(signedIn, "refresh-after-recovery");
  recovered.add(res.status === 200 && tokensFrom(res).access !== "");
}

/** Takes the toxic off whatever happened, so a failed run never leaves auth slow. */
export function teardown() {
  removeToxic();
}
