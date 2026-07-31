// Runtime configuration read from Vite environment variables. All values are
// injected at build time from a `.env` file (see `.env.example`) or the shell
// environment. Nothing here is a secret: a Cognito app-client id and hosted-UI
// domain are public by design in a browser SPA (the security boundary is the
// Cognito JWT authorizer on the API, not obscurity of these values).
//
// Required variables:
//   VITE_API_URL        Base URL of the HTTP API v2 (no trailing slash needed).
//   VITE_USER_POOL_ID   Cognito user pool id, e.g. "ap-south-1_ABC123".
//   VITE_CLIENT_ID      Cognito app-client id (public SPA client, no secret).
//   VITE_COGNITO_DOMAIN Hosted-UI domain, e.g. "https://myapp.auth.ap-south-1.amazoncognito.com".
//   VITE_REDIRECT_URI   The URL Cognito redirects back to after sign-in.

const env = import.meta.env;

/** Trim a trailing slash so URL joins stay predictable. */
function trimTrailingSlash(value) {
  return typeof value === 'string' ? value.replace(/\/+$/, '') : value;
}

export const config = {
  apiUrl: trimTrailingSlash(env.VITE_API_URL || ''),
  userPoolId: env.VITE_USER_POOL_ID || '',
  clientId: env.VITE_CLIENT_ID || '',
  cognitoDomain: trimTrailingSlash(env.VITE_COGNITO_DOMAIN || ''),
  redirectUri: env.VITE_REDIRECT_URI || (typeof window !== 'undefined' ? window.location.origin + '/' : ''),
};

/**
 * Return the list of config keys that are missing a value. The app uses this to
 * render a helpful setup message instead of failing with an opaque auth error.
 */
export function missingConfigKeys() {
  const required = ['apiUrl', 'userPoolId', 'clientId', 'cognitoDomain', 'redirectUri'];
  return required.filter((key) => !config[key]);
}
