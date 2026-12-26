const tokenKey = "planner.token";

export const tokenStore = {
  get(): string | null {
    try {
      return sessionStorage.getItem(tokenKey);
    } catch {
      return null;
    }
  },

  set(token: string): void {
    try {
      sessionStorage.setItem(tokenKey, token);
    } catch {
      // Ignore storage quota or private-mode restrictions.
    }
  },

  clear(): void {
    try {
      sessionStorage.removeItem(tokenKey);
    } catch {
      // Ignore restricted storage environments.
    }
  },

  ingestFragment(): string | null {
    const { hash, pathname, search } = window.location;
    if (hash.startsWith("#token=")) {
      try {
        const token = new URLSearchParams(hash.slice(1)).get("token")?.trim();
        if (token) tokenStore.set(token);
      } finally {
        history.replaceState(null, "", pathname + search);
      }
    }
    return tokenStore.get();
  },
};
