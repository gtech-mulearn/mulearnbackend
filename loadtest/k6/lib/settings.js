/**
 * The scenarios' settings, read from k6's -e values (issue 0038), and the route mix.
 *
 * Plain JavaScript with no k6 imports, so node runs its tests (tests/test_loadtest.py).
 */

/**
 * The busiest learner routes, each with its share of the requests in percent. Every one is a GET
 * a signed-in learner's dashboard makes. Before a run that gates a release, compare the shares with
 * a day of production's nginx access log and adjust them here.
 */
export const LEARNER_ROUTES = [
  { name: "profile", path: "/api/v1/dashboard/profile/user-profile/", share: 30 },
  { name: "leaderboard", path: "/api/v1/leaderboard/students/", share: 25 },
  { name: "tasks", path: "/api/v1/dashboard/task/list/", share: 25 },
  { name: "interest_groups", path: "/api/v1/dashboard/ig/list/", share: 20 },
];

/** The route for a number in [0, 1), by the shares above. */
export function pickRoute(random) {
  const total = LEARNER_ROUTES.reduce((sum, route) => sum + route.share, 0);
  let point = random * total;
  for (const route of LEARNER_ROUTES) {
    if (point < route.share) return route;
    point -= route.share;
  }
  return LEARNER_ROUTES[LEARNER_ROUTES.length - 1];
}

/** A positive number from a setting, or `fallback` when it is unset; throws on anything else. */
export function positiveNumber(raw, fallback, name) {
  if (raw === undefined || raw === "") return fallback;
  const value = Number(raw);
  if (!Number.isFinite(value) || value <= 0) {
    throw new Error(`${name} must be a positive number, not ${JSON.stringify(raw)}.`);
  }
  return value;
}

/** A whole positive number, as k6 needs for a rate or a count of virtual users; see positiveNumber. */
export function positiveInteger(raw, fallback, name) {
  const value = positiveNumber(raw, fallback, name);
  if (!Number.isInteger(value)) {
    throw new Error(`${name} must be a whole number, not ${JSON.stringify(raw)}.`);
  }
  return value;
}

/** Seconds in a k6 duration such as "30m", "90s" or "1h30m"; throws on anything else. */
export function durationSeconds(raw, name) {
  const text = String(raw ?? "").trim();
  const match = /^(?:(\d+)h)?(?:(\d+)m)?(?:(\d+)s)?$/.exec(text);
  if (!text || !match) {
    throw new Error(`${name} must be a duration such as 30m or 90s, not ${JSON.stringify(raw)}.`);
  }
  const [, hours = "0", minutes = "0", seconds = "0"] = match;
  const total = Number(hours) * 3600 + Number(minutes) * 60 + Number(seconds);
  if (total <= 0) throw new Error(`${name} must be longer than 0 s.`);
  return total;
}

/**
 * The test users from the users file: a JSON list of {"emailOrMuid": ..., "password": ...}, one per
 * seeded load-test account (loadtest/README.md). Throws when it is empty or a field is missing.
 */
export function parseUsers(text) {
  let users;
  try {
    users = JSON.parse(text);
  } catch {
    throw new Error("USERS_FILE isn't JSON: a list of {\"emailOrMuid\", \"password\"}.");
  }
  if (!Array.isArray(users) || users.length === 0) {
    throw new Error("USERS_FILE must list at least one seeded load-test user.");
  }
  users.forEach((user, index) => {
    if (
      !user ||
      typeof user.emailOrMuid !== "string" ||
      !user.emailOrMuid ||
      typeof user.password !== "string" ||
      !user.password
    ) {
      throw new Error(`USERS_FILE entry ${index} needs "emailOrMuid" and "password".`);
    }
  });
  return users.map(({ emailOrMuid, password }) => ({ emailOrMuid, password }));
}

/**
 * The test users in the users file: USERS_FILE, or users.json in loadtest/k6/ when it is unset.
 * `read` is k6's open(), passed from the scenario so a relative path is read from the scenario's
 * folder. Throws with what to do when the file can't be read.
 */
export function readUsers(read, raw) {
  const path = raw || "users.json";
  let text;
  try {
    text = read(path);
  } catch {
    throw new Error(
      `Can't read the users file ${path}. Put the seeded load-test users in loadtest/k6/users.json, or name the file with -e USERS_FILE (loadtest/README.md).`,
    );
  }
  return parseUsers(text);
}

/** The token pair in an auth proxy's answer (`response.accessToken`, `response.refreshToken`). */
export function tokensOf(body) {
  const answer = body && typeof body === "object" ? body.response : null;
  const access = answer && typeof answer.accessToken === "string" ? answer.accessToken : "";
  const refresh = answer && typeof answer.refreshToken === "string" ? answer.refreshToken : "";
  return { access, refresh };
}
