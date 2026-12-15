/**
 * Steady state (issue 0038): signed-in learners read the busiest routes at a constant rate, and
 * each virtual user renews its session through the backend, as the dashboard does.
 *
 *   k6 run -e BASE_URL=https://staging.mulearn.org loadtest/k6/steady_state.js
 *
 * Settings (-e NAME=value):
 *   BASE_URL       the backend's origin; staging or this machine only (lib/target.js). Required.
 *   USERS_FILE     the seeded load-test users, relative to this folder (loadtest/README.md).
 *                  Default users.json.
 *   ALLOW_HOST     more hosts to allow, separated by commas: private addresses or internal names
 *                  only, such as a staging box reached by its private address (lib/target.js).
 *   RATE           learner requests a second, a whole number. Default 20.
 *   DURATION       how long. Default 30m.
 *   RENEW_SECONDS  how often each session is renewed, counted from its sign-in. Default 600: access
 *                  tokens last 15 min.
 *   MAX_VUS        the most virtual users k6 may start to keep the rate, a whole number. Default 200.
 *
 * Passes when learner requests answer within 300 ms at the 95th percentile and fewer than 0.5% of
 * all requests fail.
 */
import { check } from "k6";
import http from "k6/http";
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
const USERS = readUsers((path) => open(path), __ENV.USERS_FILE);
const RATE = positiveInteger(__ENV.RATE, 20, "RATE");
const DURATION = __ENV.DURATION || "30m";
durationSeconds(DURATION, "DURATION");
const RENEW_SECONDS = positiveNumber(__ENV.RENEW_SECONDS, 600, "RENEW_SECONDS");
const MAX_VUS = positiveInteger(__ENV.MAX_VUS, 200, "MAX_VUS");

export const SIGN_IN = "/api/v1/auth/user-authentication/";
export const REFRESH = "/api/v1/auth/refresh-token/";
const JSON_HEADERS = { "Content-Type": "application/json" };

export const options = {
  scenarios: {
    learners: {
      executor: "constant-arrival-rate",
      rate: RATE,
      timeUnit: "1s",
      duration: DURATION,
      preAllocatedVUs: Math.min(MAX_VUS, RATE),
      maxVUs: MAX_VUS,
    },
  },
  thresholds: {
    "http_req_duration{kind:learner}": ["p(95)<300"],
    http_req_failed: ["rate<0.005"],
  },
};

/** The token pair in a sign-in or refresh answer, or empty strings when it has none. */
function tokensFrom(res) {
  if (res.status !== 200) return { access: "", refresh: "" };
  try {
    return tokensOf(res.json());
  } catch {
    return { access: "", refresh: "" };
  }
}

/**
 * Signs each test user in once, noting when: each session is renewed on that clock. A user is named
 * by position only, never by email or muid.
 */
export function setup() {
  return USERS.map((user, index) => {
    const res = http.post(`${BASE}${SIGN_IN}`, JSON.stringify(user), {
      headers: JSON_HEADERS,
      tags: { kind: "auth", name: "sign-in" },
    });
    const tokens = tokensFrom(res);
    if (!tokens.access || !tokens.refresh) {
      throw new Error(`Test user ${index} couldn't sign in (HTTP ${res.status}).`);
    }
    return { ...tokens, signedInAt: Date.now() };
  });
}

// Each virtual user's session: its tokens, and when they were issued. k6 gives every virtual user a
// module of its own; the key keeps them apart where one module serves them all (the tests).
const sessions = new Map();

/** Renews a session through the backend's refresh route; whether it got a new access token. */
function renew(session) {
  const res = http.post(
    `${BASE}${REFRESH}`,
    JSON.stringify({ refreshToken: session.refresh }),
    { headers: JSON_HEADERS, tags: { kind: "auth", name: "refresh" } },
  );
  session.renewedAt = Date.now();
  const tokens = tokensFrom(res);
  if (!tokens.access) return false;
  session.access = tokens.access;
  if (tokens.refresh) session.refresh = tokens.refresh;
  return true;
}

/**
 * Whether a read was refused for a lapsed token: 401, or 403 with statusCode 1000 ("Token Expired or
 * Invalid", utils/permission.py). Any other 403 is a refusal another token wouldn't change.
 */
function lapsed(res) {
  if (res.status === 401) return true;
  if (res.status !== 403) return false;
  try {
    return res.json().statusCode === 1000;
  } catch (_) {
    return false;
  }
}

function read(session, route) {
  return http.get(`${BASE}${route.path}`, {
    headers: { Authorization: `Bearer ${session.access}` },
    tags: { kind: "learner", name: route.name },
  });
}

export default function (signedIn) {
  let session = sessions.get(__VU);
  if (!session) {
    const user = signedIn[(__VU - 1) % signedIn.length];
    // Its tokens date from setup's sign-in, not from now: k6 starts virtual users late in a run
    // when the backend slows, to keep the rate.
    session = { access: user.access, refresh: user.refresh, renewedAt: user.signedInAt };
    sessions.set(__VU, session);
  }
  if (Date.now() - session.renewedAt >= RENEW_SECONDS * 1000) renew(session);
  const route = pickRoute(Math.random());
  let res = read(session, route);
  // A token that lapsed early: renew once and read again, as the dashboard does.
  if (lapsed(res) && renew(session)) res = read(session, route);
  check(res, { "learner route answered 200": (r) => r.status === 200 });
}
