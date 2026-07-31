// Authentication against the Cognito hosted UI using the implicit (token) grant.
//
// A static single-page app has no server to keep a client secret, so we use the
// hosted UI's implicit flow: we redirect the browser to Cognito's `/login`
// endpoint with `response_type=token`, and Cognito redirects back with the
// id/access tokens in the URL hash fragment. We then wrap those raw JWTs with
// the `amazon-cognito-identity-js` token types so expiry checks and the stored
// session use the library's own `CognitoUserSession` model rather than ad-hoc
// JWT parsing.
//
// The stored id token is sent as `Authorization: Bearer <jwt>` on every API
// call (see api.js); the API's Cognito JWT authorizer validates it and exposes
// the `sub` claim the backend scopes every read/write to (Requirements 20.1).

import {
  CognitoIdToken,
  CognitoAccessToken,
  CognitoRefreshToken,
  CognitoUserSession,
} from 'amazon-cognito-identity-js';
import { config } from './config.js';

const STORAGE_KEY = 'r2s.session';

/** Build the hosted-UI login URL for the implicit (token) grant. */
function loginUrl() {
  const params = new URLSearchParams({
    client_id: config.clientId,
    response_type: 'token',
    scope: 'openid email profile',
    redirect_uri: config.redirectUri,
  });
  return `${config.cognitoDomain}/login?${params.toString()}`;
}

/** Build the hosted-UI logout URL that clears the Cognito session cookie. */
function logoutUrl() {
  const params = new URLSearchParams({
    client_id: config.clientId,
    logout_uri: config.redirectUri,
  });
  return `${config.cognitoDomain}/logout?${params.toString()}`;
}

/** Persist the raw token strings so a page reload keeps the session. */
function storeTokens(tokens) {
  localStorage.setItem(STORAGE_KEY, JSON.stringify(tokens));
}

/** Read the stored token strings, or null when none are present. */
function readTokens() {
  const raw = localStorage.getItem(STORAGE_KEY);
  if (!raw) return null;
  try {
    return JSON.parse(raw);
  } catch {
    return null;
  }
}

/** Remove the stored session. */
function clearTokens() {
  localStorage.removeItem(STORAGE_KEY);
}

/**
 * Build a `CognitoUserSession` from stored raw tokens, or null when absent.
 * The refresh token is empty under the implicit grant, which is fine: the
 * session validity is driven entirely by the id/access token expiry.
 */
function buildSession(tokens) {
  if (!tokens || !tokens.idToken) return null;
  return new CognitoUserSession({
    IdToken: new CognitoIdToken({ IdToken: tokens.idToken }),
    AccessToken: new CognitoAccessToken({ AccessToken: tokens.accessToken || tokens.idToken }),
    RefreshToken: new CognitoRefreshToken({ RefreshToken: tokens.refreshToken || '' }),
  });
}

/**
 * If the current page load is a hosted-UI redirect callback (tokens in the URL
 * hash), capture and store the tokens, then strip the hash from the URL.
 * Returns true when a callback was handled.
 */
export function handleRedirectCallback() {
  const hash = window.location.hash.startsWith('#')
    ? window.location.hash.slice(1)
    : window.location.hash;
  if (!hash) return false;

  const parsed = new URLSearchParams(hash);
  const idToken = parsed.get('id_token');
  const accessToken = parsed.get('access_token');
  if (!idToken) return false;

  storeTokens({ idToken, accessToken });

  // Remove the tokens from the address bar so they are not left in history.
  const cleanUrl = window.location.pathname + window.location.search;
  window.history.replaceState({}, document.title, cleanUrl);
  return true;
}

/** Redirect the browser to the hosted UI sign-in page. */
export function login() {
  window.location.assign(loginUrl());
}

/** Clear the local session and redirect to the hosted UI sign-out. */
export function logout() {
  clearTokens();
  window.location.assign(logoutUrl());
}

/** True when a stored session exists and its tokens have not expired. */
export function isAuthenticated() {
  const session = buildSession(readTokens());
  return Boolean(session && session.isValid());
}

/**
 * Return the id-token JWT to send as `Authorization: Bearer <jwt>`, or null
 * when there is no valid session. The id token carries the `sub` claim the API
 * uses to scope every request to the caller (Requirement 20.1).
 */
export function getIdToken() {
  const session = buildSession(readTokens());
  if (!session || !session.isValid()) return null;
  return session.getIdToken().getJwtToken();
}

/** Return the access-token JWT, or null when there is no valid session. */
export function getAccessToken() {
  const session = buildSession(readTokens());
  if (!session || !session.isValid()) return null;
  return session.getAccessToken().getJwtToken();
}

/** Return a display label for the signed-in user (email or sub), or null. */
export function currentUserLabel() {
  const session = buildSession(readTokens());
  if (!session || !session.isValid()) return null;
  const payload = session.getIdToken().decodePayload();
  return payload.email || payload['cognito:username'] || payload.sub || null;
}
