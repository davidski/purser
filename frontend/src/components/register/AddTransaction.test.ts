import { describe, expect, it } from "vitest";
import { entryMode } from "./AddTransaction";

describe("entryMode", () => {
  it.each([
    ["checking", "simplefin", "waits"],
    ["checking", null, "posts"],
    ["loan", "simplefin", "posts"],
    ["loan", null, "posts"],
    ["property", "simplefin", "posts"],
  ] as const)("a one-sided entry on a %s account fed by %s: %s", (type, feed_provider, mode) => {
    expect(entryMode({ type, feed_provider })).toBe(mode);
  });
});
