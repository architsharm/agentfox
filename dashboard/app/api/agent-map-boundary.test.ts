/**
 * The agent map is server-rendered data: server components call the gateway
 * directly, so exposing the same path as a browser proxy would only create a
 * second API surface to keep in step with the gateway.
 */

import { existsSync, readFileSync, readdirSync } from "node:fs";
import { join } from "node:path";

import { describe, expect, it } from "vitest";

const ROOT = process.cwd();
const MAP_PROXY_ROUTE_DIR = join(ROOT, "app", "api", "agents", "[slug]", "map");

function sourceFiles(dir: string): string[] {
  return readdirSync(dir, { withFileTypes: true }).flatMap((entry) => {
    const path = join(dir, entry.name);
    if (entry.isDirectory()) return sourceFiles(path);
    return /\.tsx?$/.test(entry.name) ? [path] : [];
  });
}

function isClientModule(path: string): boolean {
  return /^["']use client["']/.test(readFileSync(path, "utf8").trimStart());
}

describe("the agent map API boundary", () => {
  it("has no browser proxy: server components read the map from the gateway directly", () => {
    expect(existsSync(MAP_PROXY_ROUTE_DIR)).toBe(false);
  });

  it("has no client module fetching the map through the dashboard origin", () => {
    const files = ["app", "components", "lib"].flatMap((dir) => sourceFiles(join(ROOT, dir)));
    const hits = files.filter(
      (path) => isClientModule(path) && /\/api\/agents\/[^\n]*\/map/.test(readFileSync(path, "utf8")),
    );

    expect(hits).toEqual([]);
  });
});
