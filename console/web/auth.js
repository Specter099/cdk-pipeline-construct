// Authorization code flow with PKCE. The access token lives in memory only. The refresh token is kept
// in localStorage, so a reload or a new tab stays signed in until it expires (sign_in_hours).
let token = null;
let renewAt = 0;
const REFRESH_TOKEN = "refreshToken";
const SAVED_VIEW = "savedView";
const redirectUri = `${location.origin}/`;

const base64url = (bytes) =>
  btoa(String.fromCharCode(...new Uint8Array(bytes))).replace(/\+/g, "-").replace(/\//g, "_").replace(/=+$/, "");
const random = () => base64url(crypto.getRandomValues(new Uint8Array(32)));

// fresh: ask for the passkey again even if the sign-in page remembers you (needed to approve)
export async function signIn(config, { fresh = false } = {}) {
  const verifier = random();
  const state = random();
  const challenge = base64url(await crypto.subtle.digest("SHA-256", new TextEncoder().encode(verifier)));
  // one-time values for the round trip; the hash brings a deep link back
  sessionStorage.setItem("pkce", JSON.stringify({ verifier, state, hash: location.hash, fresh }));
  const query = new URLSearchParams({
    response_type: "code",
    client_id: config.clientId,
    redirect_uri: redirectUri,
    scope: "openid",
    state,
    code_challenge: challenge,
    code_challenge_method: "S256",
  });
  if (fresh) query.set("prompt", "login");
  location.assign(`https://${config.authDomain}/oauth2/authorize?${query}`);
}

const requestTokens = (config, fields) =>
  fetch(`https://${config.authDomain}/oauth2/token`, {
    method: "POST",
    headers: { "content-type": "application/x-www-form-urlencoded" },
    body: new URLSearchParams({ client_id: config.clientId, ...fields }),
  });

async function keep(response) {
  const data = await response.json();
  token = data.access_token;
  renewAt = Date.now() + (data.expires_in - 60) * 1000; // a minute early, so no request carries an expired one
  // a renewal returns no new refresh token: the hours count from the sign-in
  if (data.refresh_token) localStorage.setItem(REFRESH_TOKEN, data.refresh_token);
  return token;
}

// Returns the access token, or null after starting a redirect to sign in.
export async function accessToken(config) {
  if (token && Date.now() < renewAt) return token;
  const params = new URLSearchParams(location.search);
  const saved = JSON.parse(sessionStorage.getItem("pkce") || "null");
  if (params.has("code") && saved && params.get("state") === saved.state) {
    sessionStorage.removeItem("pkce");
    history.replaceState(null, "", `/${saved.hash}`);
    const response = await requestTokens(config, {
      grant_type: "authorization_code",
      code: params.get("code"),
      redirect_uri: redirectUri,
      code_verifier: saved.verifier,
    });
    if (!response.ok) throw new Error("Sign-in failed. Reload to try again.");
    if (saved.fresh) sessionStorage.setItem("freshSignIn", String(Date.now()));
    return keep(response);
  }
  if (params.has("error")) throw new Error("Sign-in was refused. Reload to try again.");
  const refreshToken = localStorage.getItem(REFRESH_TOKEN);
  if (refreshToken) {
    const response = await requestTokens(config, { grant_type: "refresh_token", refresh_token: refreshToken });
    if (response.ok) return keep(response);
    // only a 400 means the sign-in is over; anything else may pass, and the page tries again
    if (response.status !== 400) throw new Error(`Could not renew your sign-in (${response.status}).`);
  }
  forgetSignIn();
  await signIn(config);
  return null;
}

export function forgetToken() {
  token = null;
}

// The API refused a token that should be valid: start over instead of renewing it. What the page had
// saved goes with the sign-in that could read it.
export function forgetSignIn({ keepView = false } = {}) {
  forgetToken();
  localStorage.removeItem(REFRESH_TOKEN);
  if (!keepView) forgetView();
}

// The last list of pipelines, kept in this browser so that the page can show it while it asks for the
// current one. The caller reads it only once the sign-in is known to be valid.
export function saveView(view) {
  try {
    localStorage.setItem(SAVED_VIEW, JSON.stringify(view));
  } catch {
    forgetView(); // full or refused: the page works without it
  }
}

export function savedView() {
  try {
    return JSON.parse(localStorage.getItem(SAVED_VIEW) || "null");
  } catch {
    return null;
  }
}

export function forgetView() {
  localStorage.removeItem(SAVED_VIEW);
}

// True right after a sign-in that was asked to be fresh: stops a loop if the sign-in page did not
// actually ask again and the server still finds the sign-in too old.
export function signedInRecently() {
  const at = Number(sessionStorage.getItem("freshSignIn") || 0);
  sessionStorage.removeItem("freshSignIn");
  return Date.now() - at < 2 * 60 * 1000;
}
