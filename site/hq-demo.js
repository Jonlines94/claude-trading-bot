/* Demo adapter for the public preview: replays hq-demo.json (sample data recorded from a simulated run).
   No network calls other than loading that file. */
let data = null, state = null, listeners = [], ready = null;
const clone = o => JSON.parse(JSON.stringify(o));
function init() {
  return ready ||= fetch("hq-demo.json").then(r => r.json()).then(d => { data = d; state = clone(d.state); play(); });
}
function play() {
  let i = 0;
  const step = () => {
    const ev = data.events[i % data.events.length];
    if (i % data.events.length === 0) state = clone(data.state);
    if (ev.type === "AGENT_STATE") {
      for (const f of state.floors) for (const a of f.agents) if (a.agent === ev.payload.agent) { a.state = ev.payload.state; a.task = ev.payload.task; }
    }
    const e = {...ev, ts: Date.now() / 1000};
    listeners.forEach(f => f(e));
    i++;
    setTimeout(step, ev.type === "AGENT_STATE" ? 900 : 1400);
  };
  setTimeout(step, 800);
}
export const adapter = {
  label: "DEMO · sample data", demo: true, assetBase: "assets/models/",
  async load() { await init(); return clone(state); },
  subscribe(f) { listeners.push(f); init(); return () => { listeners = listeners.filter(x => x !== f); }; }
};
