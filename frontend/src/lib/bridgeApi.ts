interface BridgeTokenResponse {
  token: string;
  expires_in: number;
}

interface CachedToken {
  value: string;
  expiresAt: number;
}

const tokenCache = new Map<string, CachedToken>();
const pendingTokens = new Map<string, Promise<string>>();

// Ephemeral per-tab client identifier kept strictly in memory (never in localStorage/URL).
const ephemeralClientId = (() => {
  if (typeof crypto !== "undefined" && typeof crypto.randomUUID === "function") {
    return crypto.randomUUID();
  }
  return `client-${Math.random().toString(36).slice(2)}-${Date.now().toString(36)}`;
})();

export function getBridgeClientId(): string {
  return ephemeralClientId;
}

export async function getBridgeToken(apiBase = ""): Promise<string> {
  const base = new URL(apiBase || window.location.href, window.location.href).origin;
  const cached = tokenCache.get(base);
  if (cached && Date.now() < cached.expiresAt) {
    return cached.value;
  }

  const pending = pendingTokens.get(base);
  if (pending) {
    return pending;
  }

  const tokenRequest = (async () => {
    const tokenUrl = new URL("/api/bridge-token", base);
    const response = await fetch(tokenUrl, { credentials: "same-origin" });
    if (!response.ok) {
      throw new Error("Unable to authenticate with the local bridge.");
    }

    const data = (await response.json()) as BridgeTokenResponse;
    if (typeof data.token !== "string" || !data.token || !Number.isFinite(data.expires_in)) {
      throw new Error("The local bridge returned an invalid authentication token.");
    }
    tokenCache.set(base, {
      value: data.token,
      expiresAt: Date.now() + Math.max(0, data.expires_in * 1000 - 20_000),
    });
    return data.token;
  })();
  pendingTokens.set(base, tokenRequest);
  try {
    return await tokenRequest;
  } finally {
    pendingTokens.delete(base);
  }
}

export async function bridgeFetch(input: RequestInfo | URL, init?: RequestInit): Promise<Response> {
  const request = new Request(input, init);
  const base = new URL(request.url, window.location.href).origin;
  const token = await getBridgeToken(base);
  request.headers.set("Authorization", `Bearer ${token}`);
  request.headers.set("X-Client-Id", ephemeralClientId);
  return fetch(request);
}

export type VaultOperation =
  | "LIST_RECORDS"
  | "SAVE_RECORD"
  | "REVEAL_RECORD"
  | "DELETE_RECORD"
  | "CHANGE_PASSWORD";

export async function authorizeVaultOperation(
  apiBase: string,
  masterPassword: string,
  operation: VaultOperation
): Promise<string> {
  const res = await bridgeFetch(`${apiBase}/api/vault/authorize`, {
    method: "POST",
    headers: { "Content-Type": "application/json" },
    body: JSON.stringify({ master_password: masterPassword, operation }),
  });
  const data = await res.json();
  if (!res.ok || data.status !== "ok" || typeof data.vault_auth_token !== "string") {
    throw new Error(data.message || "Vault operation authorization denied.");
  }
  return data.vault_auth_token;
}
