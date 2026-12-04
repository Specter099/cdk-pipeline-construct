// Authorization code flow with PKCE. The access token lives in memory only.
let token = null;
const redirectUri = `${location.origin}/`;

const base64url = (bytes) =>
  btoa(String.fromCharCode(...new Uint8Array(bytes))).replace(/\+/g, "-").replace(/\//g, "_").replace(/=+$/, "");
const random = () => base64url(crypto.getRandomValues(new Uint8Array(32)));

export async function signIn(config) {
  const verifier = random();
  const state = random();
  const challenge = base64url(await crypto.subtle.digest("SHA-256", new TextEncoder().encode(verifier)));
  // one-time values for the round trip; the hash brings a deep link back
  sessionStorage.setItem("pkce", JSON.stringify({ verifier, state, hash: location.hash }));
  const query = new URLSearchParams({
    response_type: "code",
    client_id: config.clientId,
    redirect_uri: redirectUri,
    scope: "openid",
    state,
    code_challenge: challenge,
    code_challenge_method: "S256",
  });
  location.assign(`https://${config.authDomain}/oauth2/authorize?${query}`);
}

// Returns the access token, or null after starting a redirect to sign in.
export async function accessToken(config) {
  if (token) return token;
  const params = new URLSearchParams(location.search);
  const saved = JSON.parse(sessionStorage.getItem("pkce") || "null");
  if (params.has("code") && saved && params.get("state") === saved.state) {
    sessionStorage.removeItem("pkce");
    history.replaceState(null, "", `/${saved.hash}`);
    const response = await fetch(`https://${config.authDomain}/oauth2/token`, {
      method: "POST",
      headers: { "content-type": "application/x-www-form-urlencoded" },
      body: new URLSearchParams({
        grant_type: "authorization_code",
        client_id: config.clientId,
        code: params.get("code"),
        redirect_uri: redirectUri,
        code_verifier: saved.verifier,
      }),
    });
    if (!response.ok) throw new Error("Sign-in failed. Reload to try again.");
    token = (await response.json()).access_token;
    return token;
  }
  if (params.has("error")) throw new Error("Sign-in was refused. Reload to try again.");
  await signIn(config);
  return null;
}

export function forgetToken() {
  token = null;
}
