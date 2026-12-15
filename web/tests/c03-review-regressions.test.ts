import { readFileSync } from "node:fs";
import path from "node:path";
import { describe, expect, it } from "vitest";
import type { DocumentExecutionEvidence, ListProfiles } from "../src/api/types";

const WEB_ROOT = path.resolve(import.meta.dirname, "..");
const REPO_ROOT = path.resolve(WEB_ROOT, "..");

describe("C03 review regressions", () => {
  it("M1: web/src/api/types.ts has no empty interface declarations", () => {
    const source = readFileSync(path.join(WEB_ROOT, "src/api/types.ts"), "utf8");
    const emptyInterfaces = [...source.matchAll(/export\s+interface\s+\w+\s*\{\s*\}/g)];
    expect(emptyInterfaces).toEqual([]);

    const evidence: DocumentExecutionEvidence = {};
    const profiles: ListProfiles = {};
    expect(evidence).toEqual({});
    expect(profiles).toEqual({});
  });

  it("M2: pyproject.toml packages deploy/compose.local.yaml and web/dist into the wheel", () => {
    const pyproject = readFileSync(path.join(REPO_ROOT, "pyproject.toml"), "utf8");
    expect(pyproject).toContain('only-include = ["src/planner", "deploy/compose.local.yaml", "web/dist"]');
    expect(pyproject).toContain("[tool.hatch.build.targets.wheel.sources]");
    expect(pyproject).toContain('"deploy" = "planner/_deploy"');
    expect(pyproject).toContain('"web/dist" = "planner/_web"');
  });

  it("M3: compose files place --yes before the config subcommand", () => {
    for (const relPath of ["deploy/compose.yaml", "deploy/compose.hub.yaml"]) {
      const text = readFileSync(path.join(REPO_ROOT, relPath), "utf8");
      expect(text).not.toMatch(/planner\s+config\s+set[^\n]*(?:--yes|-y)\b/);
      expect(text).toMatch(/planner\s+--yes\s+config\s+set\b/);
    }
  });
});
