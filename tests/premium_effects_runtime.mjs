import { pathToFileURL } from "node:url";

const bootstrap = process.argv[2];
if (!bootstrap) throw new Error("bootstrap path is required");

const calls = [];
function timeline() {
  let length = 0;
  return {
    fromTo(target, _from, to, start = 0) {
      calls.push({ kind: "fromTo", target, to, start });
      length = Math.max(length, start + (Number(to.duration) || 0));
      return this;
    },
    to(_target, to) {
      calls.push({ kind: "to", to });
      length += Number(to.duration) || 0;
      return this;
    },
    duration() { return length; },
  };
}

function root(id) {
  return {
    dataset: { compositionId: id, duration: "2" },
    querySelector() { return { id: `${id}-target` }; },
    querySelectorAll() { return [{ id: `${id}-a` }, { id: `${id}-b` }]; },
  };
}

const roots = [root("hook"), root("proof")];
globalThis.document = { querySelectorAll(selector) { return selector === "[data-composition-id]" ? roots : []; } };
globalThis.window = { gsap: { timeline }, __timelines: {} };
await import(pathToFileURL(bootstrap).href);

if (!window.__timelines.hook || !window.__timelines.proof) throw new Error("expected timelines were not registered");
if (window.__premiumEffects.length !== 2) throw new Error("expected two premium bindings");
if (!calls.some((call) => call.kind === "fromTo")) throw new Error("effects did not attach tweens");
console.log(JSON.stringify({ bindings: window.__premiumEffects, starts: calls.filter((call) => call.kind === "fromTo").map((call) => call.start) }));
