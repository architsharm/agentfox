import { NextRequest } from "next/server";
import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";

vi.mock("next/headers", () => ({
  cookies: vi.fn(async () => ({ get: vi.fn() })),
}));

const { middleware } = await import("./middleware");
const { SESSION_COOKIE } = await import("@/lib/product/api");

function req(path = "/app") {
  return new NextRequest(`http://localhost:3000${path}`);
}

function location(res: Response) {
  return new URL(res.headers.get("location")!);
}

describe("development session helpers", () => {
  beforeEach(() => {
    vi.stubEnv("NODE_ENV", "development");
    vi.stubEnv("AGENTFOX_DEV_SESSION_TOKEN", "admin-token");
    vi.stubEnv("AGENTFOX_DEV_FRESH_TOKEN", "fresh-token");
    vi.stubEnv("AGENTFOX_DEV_AUTO_LOGIN", "");
  });

  afterEach(() => {
    vi.unstubAllEnvs();
  });

  it("does not auto-login when only the session token is set", () => {
    const res = middleware(req());

    expect(location(res).pathname).toBe("/login");
    expect(res.cookies.get(SESSION_COOKIE)).toBeUndefined();
  });

  it("restores auto-login when the opt-in flag is set", () => {
    vi.stubEnv("AGENTFOX_DEV_AUTO_LOGIN", "1");

    const res = middleware(req());

    expect(location(res).pathname).toBe("/app");
    expect(res.cookies.get(SESSION_COOKIE)?.value).toBe("admin-token");
  });

  it("keeps the admin account switch working without the auto-login flag", () => {
    const res = middleware(req("/dev/as/admin"));

    expect(location(res).pathname).toBe("/app");
    expect(res.cookies.get(SESSION_COOKIE)?.value).toBe("admin-token");
  });

  it("keeps the fresh-workspace switch working without the auto-login flag", () => {
    const res = middleware(req("/dev/as/fresh"));

    expect(location(res).pathname).toBe("/app");
    expect(res.cookies.get(SESSION_COOKIE)?.value).toBe("fresh-token");
  });
});
