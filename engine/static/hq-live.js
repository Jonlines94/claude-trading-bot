/* Live data adapter for the private headquarters: real state from /api/hq/state and real events from
   the authenticated WebSocket. If the engine can't be reached, every department is shown OFFLINE
   rather than frozen in its last state. */
let last = null, connListeners = [];
function offline(st) {
  if (!st) return {floors: [], overall: "offline"};
  return {...st, overall: "offline", floors: st.floors.map(f => ({...f, health: "offline",
    agents: f.agents.map(a => ({...a, state: "OFFLINE", task: "No contact with the engine"}))}))};
}
export const adapter = {
  label: "LIVE",
  assetBase: "/assets/models/",
  demo: false,
  async load() {
    try {
      const r = await fetch("/api/hq/state", {cache: "no-store"});
      if (r.status === 401) { location.href = "/login?next=/hq"; return last; }
      if (!r.ok) throw new Error("HTTP " + r.status);
      last = await r.json();
      return last;
    } catch (e) {
      connListeners.forEach(f => f(false));
      return offline(last);
    }
  },
  subscribe(onEvent) {
    let ws, stop = false, wait = 1000;
    const open = () => {
      ws = new WebSocket((location.protocol === "https:" ? "wss://" : "ws://") + location.host + "/ws/events");
      ws.onopen = () => { wait = 1000; connListeners.forEach(f => f(true)); };
      ws.onmessage = m => { try { onEvent(JSON.parse(m.data)); } catch (e) {} };
      ws.onclose = () => { if (stop) return; connListeners.forEach(f => f(false)); setTimeout(open, wait); wait = Math.min(wait * 2, 30000); };
    };
    open();
    return () => { stop = true; ws && ws.close(); };
  },
  onConnection(f) { connListeners.push(f); }
};
