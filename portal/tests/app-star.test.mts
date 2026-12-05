// Checks for the "Star on GitHub" invitation's rules (src/app/lib/star.ts):
// X hides it for a week then for good, it glows once after a first answer,
// a click counts as done, and the brand can turn it off.
//   node --experimental-strip-types tests/app-star.test.mts
import assert from "node:assert/strict";
import {
  ANSWERED_KEY,
  HIDE_FOR_NOW_DAYS,
  LEGACY_KEY,
  dismissed,
  hasAnswerText,
  inMenu,
  isVisible,
  loadState,
  markAnswered,
  parseState,
  shouldGlow,
  starAllowed,
  stateKey,
} from "../src/app/lib/star.ts";

const DAY = 86_400_000;
const now = Date.UTC(2026, 11, 5);

// someone new: shown, in the menu, no glow until a first answer
let s = parseState(null, null, now);
assert.equal(isVisible(s, now), true);
assert.equal(inMenu(s, now), true);
assert.equal(shouldGlow(s, false, now), false);
assert.equal(shouldGlow(s, true, now), true);

// first X: hidden for a week, back after it
s = dismissed(s, now);
assert.equal(s.dismissals, 1);
assert.equal(isVisible(s, now + (HIDE_FOR_NOW_DAYS - 1) * DAY), false);
assert.equal(inMenu(s, now + DAY), false);
const back = now + HIDE_FOR_NOW_DAYS * DAY;
assert.equal(isVisible(s, back), true);
assert.equal(inMenu(s, back), true);

// second X: gone for good
s = dismissed(s, back);
assert.equal(s.dismissals, 2);
assert.equal(isVisible(s, back + 3650 * DAY), false);
assert.equal(shouldGlow(s, true, back + 3650 * DAY), false);

// a click: no glow, not in the menu, the Settings link stays
s = { ...parseState(null, null, now), clicked: true };
assert.equal(isVisible(s, now), true);
assert.equal(inMenu(s, now), false);
assert.equal(shouldGlow(s, true, now), false);

// the glow is spent once shown, and waits while the star is hidden
s = { ...parseState(null, null, now), glowed: true };
assert.equal(shouldGlow(s, true, now), false);
s = dismissed(parseState(null, null, now), now);
assert.equal(shouldGlow(s, true, now + DAY), false);
assert.equal(shouldGlow(s, true, back), true);

// the old "hidden" flag counts as one X, made now
s = parseState(null, "1", now);
assert.equal(s.dismissals, 1);
assert.equal(isVisible(s, now + DAY), false);
assert.equal(isVisible(s, back), true);
// saved state wins over the old flag; bad JSON starts over
assert.equal(parseState(JSON.stringify({ dismissals: 0, hideUntil: 0, clicked: true, glowed: false }), "1", now).clicked, true);
assert.equal(parseState("{nope", null, now).dismissals, 0);
assert.equal(parseState(JSON.stringify({ dismissals: "x", hideUntil: null }), null, now).dismissals, 0);

// who sees it: only with the version (people who manage the deployment), and not when the brand hides it
assert.equal(starAllowed("2.1.4", []), true);
assert.equal(starAllowed("2.1.4", undefined), true);
assert.equal(starAllowed(undefined, []), false);
assert.equal(starAllowed("2.1.4", ["github_star"]), false);

// storage: the carried-over old flag is saved once, so its week doesn't restart
const store = new Map<string, string>();
(globalThis as any).localStorage = {
  getItem: (k: string) => store.get(k) ?? null,
  setItem: (k: string, v: string) => void store.set(k, v),
};
store.set(LEGACY_KEY, "1");
const first = loadState("u_1", now);
const later = loadState("u_1", now + 3 * DAY);
assert.equal(later.hideUntil, first.hideUntil);
assert.ok(store.has(stateKey("u_1")));
// each person has their own state in a shared browser
assert.equal(stateKey("u_1") === stateKey("u_2"), false);
assert.equal(stateKey(undefined), "hz.star.local");
// a complete answer arms the glow once
markAnswered();
assert.equal(store.get(ANSWERED_KEY), "1");

// only a reply with some answer text counts
assert.equal(hasAnswerText("Here you go"), true);
assert.equal(hasAnswerText("   "), false);
assert.equal(hasAnswerText([{ type: "text", text: "" }, { type: "reasoning", text: "thinking" }]), false);
assert.equal(hasAnswerText([{ type: "tool-call", toolName: "x" }, { type: "text", text: " Done. " }]), true);
assert.equal(hasAnswerText([]), false);
assert.equal(hasAnswerText(null), false);

console.log("star checks passed");
