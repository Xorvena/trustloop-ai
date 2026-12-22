import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";
import { auth, logout } from "@/lib/api";

describe("logout", () => {
  beforeEach(() => { window.localStorage.clear(); auth.set("tok123"); });
  afterEach(() => { vi.unstubAllGlobals(); });

  it("asks the server to revoke the token, then clears it locally", async () => {
    const fetchMock = vi.fn().mockResolvedValue(new Response(JSON.stringify({ status: "logged_out" }), { status: 200 }));
    vi.stubGlobal("fetch", fetchMock);
    await logout();
    const [url, init] = fetchMock.mock.calls[0];
    expect(String(url)).toMatch(/\/api\/auth\/logout$/);
    expect(init.method).toBe("POST");
    expect(init.headers.Authorization).toBe("Bearer tok123");
    expect(auth.get()).toBeNull();
  });

  it("still clears the local token when the server is unreachable", async () => {
    vi.stubGlobal("fetch", vi.fn().mockRejectedValue(new TypeError("network down")));
    await expect(logout()).resolves.toBeUndefined();
    expect(auth.get()).toBeNull();
  });

  it("still clears the local token when the token was already revoked (401)", async () => {
    vi.stubGlobal("fetch", vi.fn().mockResolvedValue(new Response(JSON.stringify({ detail: "Token has been revoked." }), { status: 401 })));
    await logout();
    expect(auth.get()).toBeNull();
  });
});
