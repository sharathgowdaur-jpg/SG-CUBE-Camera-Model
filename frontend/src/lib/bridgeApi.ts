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
    const response = await fetch(tokenUrl);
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
  return fetch(request);
}
