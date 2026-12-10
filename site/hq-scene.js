/* Meridian HQ — 3D headquarters renderer.
   Pure view: it has no network code. The page that loads it supplies a data adapter:
     { load(): Promise<State>, subscribe(onEvent): unsubscribe, label: "LIVE" | "DEMO · sample data" }
   State = the engine's headquarters-state shape: { floors:[{floor,name,health,agents:[{agent,state,task,department,responsibility}]}], overall, execution, market }
   Agent visuals follow their reported state only; nothing animates as "work" unless the backend says so. */
import * as THREE from "three";
import {OrbitControls} from "three/addons/controls/OrbitControls.js";
import {RoomEnvironment} from "three/addons/environments/RoomEnvironment.js";
import {RoundedBoxGeometry} from "three/addons/geometries/RoundedBoxGeometry.js";
import {GLTFLoader} from "three/addons/loaders/GLTFLoader.js";
import {MeshoptDecoder} from "three/addons/libs/meshopt_decoder.module.js";

const FLOOR_H = 4.6, W = 32, D = 20, SLAB = 0.42;
const HEALTH = {healthy:0x3ad29f, maintenance:0x6aa8ff, degraded:0xf2b84b, offline:0x7d8597, error:0xff5a4e};
const STATE_COL = {IDLE:0x8a93a6, ANALYSING:0x6aa8ff, RESEARCHING:0xb48cff, TRADING:0x3ad29f, RISK_ALERT:0xff5a4e, ERROR:0xff5a4e, OFFLINE:0x4a5160, DISABLED:0x4a5160};
const BUSY = new Set(["ANALYSING","RESEARCHING","TRADING","RISK_ALERT"]);
const FLOOR_ROUTES = {ORDER_FILLED:[3,4], ORDER_SUBMITTED:[3,6], RISK_REJECTED:[5,3], RISK_APPROVED:[5,3], TRADE_PROPOSED:[3,5],
  OPPORTUNITY_IDENTIFIED:[2,3], SCAN_COMPLETED:[2,1], NEWS_ALERT_RECEIVED:[2,3], ALERT_TRIGGERED:[5,1], BACKTEST_COMPLETED:[4,1],
  RECONCILED:[6,5], RECONCILIATION_BREAK:[6,5], SYSTEM_HEALTH:[6,1], KILL_SWITCH:[5,3], TRADE_CLOSED:[3,4]};

export function mount(root, adapter, opts = {}) {
  const reduced = matchMedia("(prefers-reduced-motion: reduce)").matches;
  const canvas = document.createElement("canvas");
  canvas.className = "hq-canvas";
  root.appendChild(canvas);
  let renderer;
  try {
    renderer = new THREE.WebGLRenderer({canvas, antialias: true, powerPreference: "high-performance"});
  } catch (e) {
    canvas.remove();
    opts.onFallback && opts.onFallback("WebGL is not available in this browser, so the 3D building is off. Every department is listed below.");
    return {dispose(){}};
  }
  const small = innerWidth < 700;
  const low = small || (navigator.hardwareConcurrency || 8) <= 4;     // lower-cost materials on small/weak devices
  renderer.setPixelRatio(Math.min(small ? 1.5 : 1.75, devicePixelRatio));
  renderer.shadowMap.enabled = true; renderer.shadowMap.type = THREE.PCFSoftShadowMap;
  renderer.toneMapping = THREE.ACESFilmicToneMapping; renderer.toneMappingExposure = 1.0;
  renderer.outputColorSpace = THREE.SRGBColorSpace;
  const scene = new THREE.Scene();
  const pm = new THREE.PMREMGenerator(renderer);
  scene.environment = pm.fromScene(new RoomEnvironment(), 0.03).texture;
  scene.environmentIntensity = 0.55;
  scene.background = skyTexture();
  scene.fog = new THREE.Fog(0x0c1424, 160, 520);

  const cam = new THREE.PerspectiveCamera(36, 1, 0.5, 900);
  const HOME = {pos: new THREE.Vector3(46, 22, 58), target: new THREE.Vector3(-1, 12.5, 0)};
  cam.position.copy(HOME.pos);
  const controls = new OrbitControls(cam, canvas);
  controls.target.copy(HOME.target);
  controls.enableDamping = true; controls.dampingFactor = 0.08;
  controls.minDistance = 14; controls.maxDistance = 230; controls.maxPolarAngle = 1.42;

  // light: low warm sun + cool sky, building interiors lit by their own fixtures
  scene.add(new THREE.HemisphereLight(0x9fb7e8, 0x1a1f2b, 0.55));
  const sun = new THREE.DirectionalLight(0xffd6a8, 2.2);
  sun.position.set(-70, 90, 60); sun.castShadow = true;
  sun.shadow.mapSize.set(small ? 1024 : 2048, small ? 1024 : 2048);
  Object.assign(sun.shadow.camera, {left: -40, right: 40, top: 45, bottom: -10, near: 10, far: 260});
  sun.shadow.bias = -0.0003; sun.shadow.normalBias = 0.04;
  scene.add(sun);

  const M = (c, o = {}) => new THREE.MeshStandardMaterial({color: c, roughness: 0.6, metalness: 0.05, ...o});
  const aniso = Math.min(8, renderer.capabilities.getMaxAnisotropy());
  const carpetN = noiseNormal(256, 2.2, 11), stoneN = noiseNormal(256, 0.6, 3), wood = veneer();
  [carpetN, stoneN].forEach(t => { t.wrapS = t.wrapT = THREE.RepeatWrapping; t.anisotropy = aniso; });
  carpetN.repeat.set(14, 9); stoneN.repeat.set(6, 4); wood.anisotropy = aniso;
  const mats = {
    concrete: M(0xb9b6ae, {roughness: 0.85}), slabEdge: M(0x2b2f38, {roughness: 0.4, metalness: 0.6}),
    floor: new THREE.MeshPhysicalMaterial({color: 0xcfc9bf, roughness: 0.18, metalness: 0, normalMap: stoneN, normalScale: new THREE.Vector2(0.15, 0.15), clearcoat: low ? 0 : 0.6, clearcoatRoughness: 0.12}),
    carpet: M(0x3a4150, {roughness: 0.97, normalMap: carpetN, normalScale: new THREE.Vector2(0.6, 0.6)}),
    glass: new THREE.MeshPhysicalMaterial({color: 0xa9c9e8, roughness: 0.02, metalness: 0.0, transparent: true, opacity: 0.22,
      envMapIntensity: 2.2, clearcoat: 1, clearcoatRoughness: 0.02, ior: 1.5, specularIntensity: 1, side: THREE.DoubleSide, depthWrite: false}),
    mullion: M(0x2d3138, {roughness: 0.35, metalness: 0.8}), core: M(0xd7d2c8, {roughness: 0.8}),
    desk: new THREE.MeshPhysicalMaterial({map: wood, roughness: 0.42, clearcoat: 0.35, clearcoatRoughness: 0.3}), deskLeg: M(0x3b3f47, {roughness: 0.3, metalness: 0.7}),
    chair: M(0x1f232b, {roughness: 0.7}), screenBack: M(0x15181e, {roughness: 0.3, metalness: 0.4}),
    plaza: M(0x5d6066, {roughness: 0.9}), road: M(0x23262c, {roughness: 0.95}), wood: M(0x7a5a3c, {roughness: 0.5}),
    plant: M(0x2f6b42, {roughness: 0.85}), pot: M(0xd9d4ca, {roughness: 0.6}), skin: [0xe9c3a4,0xc99a77,0x9c6a4b,0x6e4a33].map(c=>M(c,{roughness:0.6})),
    suit: [0x22283a,0x2e3340,0x3a3f4a,0x51473f,0x6f7680,0x1f2a33].map(c=>M(c,{roughness:0.8})), shirt: M(0xe8ebef,{roughness:0.8}),
    hair: [0x1d1712,0x3b2a1e,0x6b4f37,0x9a9a9a].map(c=>M(c,{roughness:0.9})), shoe: M(0x111214,{roughness:0.4}),
  };

  // ---------------- site: plaza, roads, surrounding city
  const plaza = new THREE.Mesh(new THREE.BoxGeometry(110, 0.4, 90), mats.plaza);
  plaza.position.y = -0.2; plaza.receiveShadow = true; scene.add(plaza);
  const road = new THREE.Mesh(new THREE.PlaneGeometry(1200, 1200), mats.road);
  road.rotation.x = -Math.PI / 2; road.position.y = -0.41; road.receiveShadow = true; scene.add(road);
  city(scene);
  trees(scene, mats);

  // ---------------- tower
  const tower = new THREE.Group(); scene.add(tower);
  const floors = [];
  const glassGeo = new THREE.PlaneGeometry(1, 1);
  const mullGeo = new THREE.BoxGeometry(0.12, 1, 0.12);
  const mullMesh = new THREE.InstancedMesh(mullGeo, mats.mullion, 2000);
  mullMesh.castShadow = true; let mi = 0;
  const m4 = new THREE.Matrix4();
  for (let f = 1; f <= 6; f++) {
    const g = new THREE.Group(); g.position.y = (f - 1) * FLOOR_H; tower.add(g);
    const slab = new THREE.Mesh(new THREE.BoxGeometry(W + 1.2, SLAB, D + 1.2), mats.concrete);
    slab.position.y = SLAB / 2; slab.castShadow = slab.receiveShadow = true; g.add(slab);
    const fin = new THREE.Mesh(new THREE.BoxGeometry(W + 1.3, 0.16, D + 1.3), mats.slabEdge); fin.position.y = SLAB + 0.02; g.add(fin);
    const inner = new THREE.Mesh(new THREE.PlaneGeometry(W - 0.6, D - 0.6), f === 1 ? mats.floor : mats.carpet);
    inner.rotation.x = -Math.PI / 2; inner.position.y = SLAB + 0.11; inner.receiveShadow = true; g.add(inner);
    // health strip along the two visible edges
    const hs = new THREE.MeshBasicMaterial({color: HEALTH.healthy, toneMapped: false});
    const s1 = new THREE.Mesh(new THREE.BoxGeometry(W + 1.32, 0.07, 0.07), hs); s1.position.set(0, SLAB - 0.02, D / 2 + 0.66); g.add(s1);
    const s2 = new THREE.Mesh(new THREE.BoxGeometry(0.07, 0.07, D + 1.32), hs); s2.position.set(W / 2 + 0.66, SLAB - 0.02, 0); g.add(s2);
    // core (lifts, stairs) on the back wall
    const core = new THREE.Mesh(new THREE.BoxGeometry(9, FLOOR_H - SLAB, 4.5), mats.core);
    core.position.set(-W / 2 + 7, SLAB + (FLOOR_H - SLAB) / 2, -D / 2 + 2.5); core.castShadow = core.receiveShadow = true; g.add(core);
    // back + left glass with mullions (front and right are the cutaway)
    for (const side of ["back", "left"]) {
      const len = side === "back" ? W : D;
      const pane = new THREE.Mesh(glassGeo, mats.glass);
      pane.scale.set(len, FLOOR_H - SLAB, 1);
      if (side === "back") pane.position.set(0, SLAB + (FLOOR_H - SLAB) / 2, -D / 2);
      else { pane.position.set(-W / 2, SLAB + (FLOOR_H - SLAB) / 2, 0); pane.rotation.y = Math.PI / 2; }
      g.add(pane);
      for (let x = -len / 2; x <= len / 2 + 0.01; x += 1.9) {
        const p = side === "back" ? new THREE.Vector3(x, (f - 1) * FLOOR_H + SLAB + (FLOOR_H - SLAB) / 2, -D / 2) :
                                    new THREE.Vector3(-W / 2, (f - 1) * FLOOR_H + SLAB + (FLOOR_H - SLAB) / 2, x);
        m4.compose(p, new THREE.Quaternion(), new THREE.Vector3(1, FLOOR_H - SLAB, 1)); mullMesh.setMatrixAt(mi++, m4);
      }
    }
    // ceiling light panels (lit interiors)
    const lightMat = new THREE.MeshBasicMaterial({color: 0xfff3dd, toneMapped: false});
    for (let x = -14; x <= 14; x += 7) for (let z = -6; z <= 6; z += 6) {
      const l = new THREE.Mesh(new THREE.PlaneGeometry(2.6, 0.5), lightMat); l.rotation.x = Math.PI / 2;
      l.position.set(x, FLOOR_H - 0.02, z); g.add(l);
    }
    const pl = new THREE.PointLight(0xffe7c4, small ? 0 : 14, 30, 1.6); pl.position.set(4, FLOOR_H - 0.6, 2); g.add(pl);
    // video wall on the core
    const vw = makeDisplay(1024, 384);
    const wall = new THREE.Mesh(new THREE.PlaneGeometry(8.4, 3.15), new THREE.MeshBasicMaterial({map: vw.tex, toneMapped: false}));
    wall.position.set(-W / 2 + 7, SLAB + 2.1, -D / 2 + 4.78); g.add(wall);
    floors.push({f, g, hsMat: hs, display: vw, wall, people: [], lift: 0, fade: 1, pane: g.children.filter(c => c.material === mats.glass)});
  }
  mullMesh.count = mi; tower.add(mullMesh);
  // roof and crown
  const roof = new THREE.Mesh(new THREE.BoxGeometry(W + 1.2, 0.6, D + 1.2), mats.concrete);
  roof.position.y = 6 * FLOOR_H + 0.3; roof.castShadow = true; tower.add(roof);
  const crown = new THREE.Mesh(new RoundedBoxGeometry(14, 3, 9, 2, 0.4), mats.core);
  crown.position.set(-6, 6 * FLOOR_H + 2.1, -4); crown.castShadow = true; tower.add(crown);
  const sign = makeDisplay(1024, 160, true);
  const signMesh = new THREE.Mesh(new THREE.PlaneGeometry(13, 2.03), new THREE.MeshBasicMaterial({map: sign.tex, toneMapped: false, transparent: true}));
  signMesh.position.set(-6, 6 * FLOOR_H + 2.1, 0.52); tower.add(signMesh);
  drawSign(sign, "MERIDIAN");
  // lobby entrance canopy


  // ---------------- furniture & people, laid out from the agents on each floor
  const deskGeo = new RoundedBoxGeometry(1.8, 0.06, 0.9, 2, 0.02);
  const pick = [];
  function buildFloor(fl, agents) {
    fl.people.forEach(p => fl.g.remove(p.root));
    fl.people = [];
    const n = agents.length;
    const cols = Math.min(4, Math.max(1, Math.ceil(Math.sqrt(n * 1.6))));
    agents.forEach((a, i) => {
      const c = i % cols, r = Math.floor(i / cols);
      const x = -4 + (c - (cols - 1) / 2) * 6.2 + 6, z = -2 + r * 4.6;
      const root = new THREE.Group(); root.position.set(x, SLAB + 0.11, z); fl.g.add(root);
      const desk = new THREE.Mesh(deskGeo, mats.desk); desk.position.y = 0.74; desk.castShadow = desk.receiveShadow = true; root.add(desk);
      for (const sx of [-0.82, 0.82]) { const leg = new THREE.Mesh(new THREE.BoxGeometry(0.05, 0.72, 0.8), mats.deskLeg); leg.position.set(sx, 0.36, 0); root.add(leg); }
      const disp = makeDisplay(256, 160);
      const scrMat = new THREE.MeshBasicMaterial({map: disp.tex, toneMapped: false});
      for (const sx of (n > 2 ? [-0.36, 0.36] : [0])) {
        const mon = new THREE.Group(); mon.position.set(sx, 0.77, -0.3); mon.rotation.y = -sx * 0.35; root.add(mon);
        const back = new THREE.Mesh(new THREE.BoxGeometry(0.66, 0.4, 0.03), mats.screenBack); back.position.y = 0.32; mon.add(back);
        const scr = new THREE.Mesh(new THREE.PlaneGeometry(0.62, 0.36), scrMat); scr.position.set(0, 0.32, 0.017); mon.add(scr);
        const st = new THREE.Mesh(new THREE.BoxGeometry(0.05, 0.14, 0.05), mats.deskLeg); st.position.y = 0.07; mon.add(st);
      }
      const kb = new THREE.Mesh(new THREE.BoxGeometry(0.44, 0.02, 0.14), mats.screenBack); kb.position.set(0, 0.785, 0.1); root.add(kb);
      const chair = officeChair(mats); chair.position.set(0, 0, 0.75); chair.rotation.y = Math.PI; root.add(chair);
      const person = human(mats, i + fl.f * 7); person.root.position.set(0, 0, 0.72); root.add(person.root);
      const ring = new THREE.Mesh(new THREE.TorusGeometry(0.11, 0.025, 8, 24), new THREE.MeshBasicMaterial({color: STATE_COL.IDLE, toneMapped: false}));
      ring.rotation.x = Math.PI / 2; ring.position.set(0.74, 0.79, 0.28); root.add(ring);
      const beacon = new THREE.PointLight(0xff5a4e, 0, 4, 2); beacon.position.set(0, 2.4, 0); root.add(beacon);
      const hit = new THREE.Mesh(new THREE.BoxGeometry(2, 2.2, 2.2), new THREE.MeshBasicMaterial({visible: false}));
      hit.position.y = 1.1; hit.userData = {agent: a.agent, floor: fl.f}; root.add(hit); pick.push(hit);
      fl.people.push({root, agent: a.agent, person, disp, ring, beacon, state: "IDLE", task: null, phase: i * 1.7 + fl.f});
    });
    if (fl.f === 1) { const r = reception(mats); r.position.set(8, SLAB + 0.11, 7.2); fl.g.add(r); }
    if (fl.f === 1 || fl.f === 4) { const t = meetingTable(mats, fl.f !== 1); t.position.set(10.5, SLAB + 0.11, -6.5); fl.g.add(t); }
  }

  // ---------------- licensed GLB models (manifest-driven; procedural fallbacks stay if anything fails)
  const assetBase = opts.assetBase ?? "/assets/models/";
  const loader = new GLTFLoader(); loader.setMeshoptDecoder(MeshoptDecoder);
  const modelCache = {};
  let manifest = null;
  const getModel = async name => {
    if (!manifest) manifest = await (await fetch(assetBase + "manifest.json")).json();
    const e = manifest.models[name]; if (!e) throw new Error("no model " + name);
    modelCache[name] ||= loader.loadAsync(assetBase + e.file).then(g => {
      const root = g.scene;
      root.traverse(o => { if (!o.isMesh) return; o.castShadow = true; o.receiveShadow = true;
        for (const mt of [].concat(o.material || [])) {
          mt.envMapIntensity = 1.1;
          // transmission forces a second full-scene render pass every frame: too costly for a whole building
          if (mt.transmission) { mt.transmission = 0; mt.thickness = 0; }
          if (low && mt.clearcoat) mt.clearcoat = 0;
        } });
      const b = new THREE.Box3().setFromObject(root), sz = b.getSize(new THREE.Vector3());
      const k = e.fit.width ? e.fit.width / Math.max(sz.x, sz.z) : e.fit.height / sz.y;
      root.scale.setScalar(k);
      const b2 = new THREE.Box3().setFromObject(root), c = b2.getCenter(new THREE.Vector3());
      const wrap = new THREE.Group(); root.position.set(-c.x, -b2.min.y, -c.z); wrap.add(root); return wrap;
    });
    return (await modelCache[name]).clone(true);
  };
  const place = async (name, parent, x, y, z, ry = 0, fallback = null) => {
    try { const m = await getModel(name); m.position.set(x, y, z); m.rotation.y = ry; parent.add(m); return m; }
    catch (err) { if (fallback) { const f = fallback(); f.position.set(x, y, z); f.rotation.y = ry; parent.add(f); } return null; }
  };
  async function furnish() {
    const fy = SLAB + 0.11, f1 = floors[0].g;
    try { if (!manifest) manifest = await (await fetch(assetBase + "manifest.json")).json();
          await Promise.allSettled(Object.keys(manifest.models).map(getModel)); } catch (e) { /* procedural fallbacks remain */ }
    // ground-floor lobby: lounge in front of reception, lamps over the desk
    await place("sofa", f1, -2, fy, 6.8, 0);
    await place("sofa", f1, 2.6, fy, 6.8, 0);
    await place("loungeChair", f1, -5, fy, 4.6, Math.PI / 2.4);
    await place("loungeChair", f1, 5.6, fy, 4.6, -Math.PI / 2.4);
    for (const lx of [6.2, 9.8]) await place("lamp", f1, lx, fy + 1.15, 7.2, Math.PI);
    // boardroom chairs on the executive floor's meeting table
    for (let i = 0; i < 6; i++) await place("boardChair", f1, 8.7 + (i % 3) * 1.8, fy, -6.5 + (i < 3 ? -1.3 : 1.3), i < 3 ? 0 : Math.PI);
    for (const fl of floors) {
      for (const [px, pz] of [[W / 2 - 1.4, -D / 2 + 1.4], [-W / 2 + 13, D / 2 - 1.4], [W / 2 - 1.4, D / 2 - 1.4]])
        await place("plant", fl.g, px, fy, pz, (px + pz) % 3, () => pottedPlant(mats));
      if (fl.f === 4 || fl.f === 5) await place("leatherSofa", fl.g, W / 2 - 3.2, fy, -D / 2 + 1.6, 0);
    }
    opts.onAssets && opts.onAssets(manifest);
  }

  // ---------------- labels
  const labels = document.createElement("div"); labels.className = "hq-labels"; root.appendChild(labels);
  const floorTags = [];
  for (let f = 1; f <= 6; f++) {
    const el = document.createElement("button"); el.className = "hq-floor-tag"; el.type = "button";
    el.addEventListener("click", () => selectFloor(f)); labels.appendChild(el); floorTags.push(el);
  }
  const personTag = document.createElement("div"); personTag.className = "hq-person-tag"; labels.appendChild(personTag);

  // ---------------- state
  let STATE = null, selected = null, selAgent = null;
  const pulses = [];
  async function refresh() {
    try { apply(await adapter.load()); } catch (e) { opts.onError && opts.onError(e); }
  }
  function apply(st) {
    const first = !STATE;
    STATE = st;
    for (const fd of st.floors) {
      const fl = floors[fd.floor - 1];
      if (first || fl.people.length !== fd.agents.length) buildFloor(fl, fd.agents);
      fl.hsMat.color.setHex(HEALTH[fd.health] ?? HEALTH.degraded);
      fl.name = fd.name; fl.health = fd.health;
      for (const a of fd.agents) {
        const p = fl.people.find(x => x.agent === a.agent);
        if (!p) continue;
        p.state = a.state; p.task = a.task; p.info = a;
        p.ring.material.color.setHex(STATE_COL[a.state] ?? STATE_COL.IDLE);
        drawScreen(p.disp, a);
      }
      drawWall(fl.display, fd, st.screens || {});
    }
    floorTags.forEach((el, i) => {
      const fd = st.floors[i], working = fd.agents.filter(a => BUSY.has(a.state)).length;
      el.innerHTML = `<b>${fd.floor}</b><span>${esc(fd.name)}</span><i class="h-${fd.health}">${working ? working + " working" : fd.health}</i>`;
      el.classList.toggle("on", selected === fd.floor);
    });
    opts.onState && opts.onState(st);
  }
  function onEvent(ev) {
    const route = FLOOR_ROUTES[ev.type];
    if (route && !reduced) pulses.push({from: route[0], to: route[1], t: 0, color: /REJECT|BREAK|KILL|ERROR/.test(ev.type) ? 0xff5a4e :
      /FILLED|APPROVED|RECONCILED/.test(ev.type) ? 0x3ad29f : 0x6aa8ff});
    if (ev.type === "AGENT_STATE" && STATE) {
      const fd = STATE.floors.find(f => f.agents.some(a => a.agent === ev.payload.agent));
      if (fd) { const a = fd.agents.find(a => a.agent === ev.payload.agent); Object.assign(a, {state: ev.payload.state, task: ev.payload.task}); apply(STATE); }
    }
    opts.onEvent && opts.onEvent(ev);
  }
  const unsub = adapter.subscribe(onEvent);
  refresh().then(() => furnish());
  const poll = setInterval(refresh, 15000);

  // ---------------- interaction
  const ray = new THREE.Raycaster(), ptr = new THREE.Vector2(); let down = null;
  canvas.addEventListener("pointerdown", e => down = [e.clientX, e.clientY]);
  canvas.addEventListener("pointerup", e => {
    if (!down || Math.hypot(e.clientX - down[0], e.clientY - down[1]) > 6) return;
    const r = canvas.getBoundingClientRect();
    ptr.set((e.clientX - r.left) / r.width * 2 - 1, -(e.clientY - r.top) / r.height * 2 + 1);
    ray.setFromCamera(ptr, cam);
    const hit = ray.intersectObjects(pick.filter(h => floors[h.userData.floor - 1].g.visible), false)[0];
    if (hit) { selectAgent(hit.object.userData.agent, hit.object.userData.floor); return; }
    const slabHit = ray.intersectObjects(floors.map(f => f.g.children[0]), false)[0];
    if (slabHit) { const f = floors.find(fl => fl.g.children[0] === slabHit.object); if (f) selectFloor(f.f); }
  });
  let tween = null;
  function flyTo(pos, target, ms = 1100) {
    if (reduced) { cam.position.copy(pos); controls.target.copy(target); return; }
    tween = {p0: cam.position.clone(), t0: controls.target.clone(), p1: pos, t1: target, start: performance.now(), ms};
  }
  function selectFloor(f) {
    selected = f; selAgent = null;
    const y = (f - 1) * FLOOR_H + 1.6;
    flyTo(new THREE.Vector3(22, y + 11, 27), new THREE.Vector3(1, y + 0.6, -1));
    opts.onSelect && opts.onSelect({floor: f, agent: null});
    STATE && apply(STATE);
  }
  function selectAgent(agent, f) {
    selected = f; selAgent = agent;
    const p = floors[f - 1].people.find(p => p.agent === agent);
    const wp = new THREE.Vector3(); p.root.getWorldPosition(wp);
    flyTo(new THREE.Vector3(wp.x + 4.5, wp.y + 3.2, wp.z + 5.5), new THREE.Vector3(wp.x, wp.y + 1.1, wp.z));
    opts.onSelect && opts.onSelect({floor: f, agent});
    STATE && apply(STATE);
  }
  function overview() { selected = null; selAgent = null; flyTo(HOME.pos.clone(), HOME.target.clone()); opts.onSelect && opts.onSelect({floor: null, agent: null}); STATE && apply(STATE); }

  // ---------------- render loop
  const clock = new THREE.Clock();
  const riserGeo = new THREE.SphereGeometry(0.35, 16, 12);
  const v = new THREE.Vector3();
  let raf;
  function frame() {
    const dt = Math.min(0.05, clock.getDelta()), t = clock.elapsedTime;
    if (tween) {
      const k = Math.min(1, (performance.now() - tween.start) / tween.ms), e = k < .5 ? 4 * k * k * k : 1 - Math.pow(-2 * k + 2, 3) / 2;
      cam.position.lerpVectors(tween.p0, tween.p1, e); controls.target.lerpVectors(tween.t0, tween.t1, e);
      if (k >= 1) tween = null;
    }
    for (const fl of floors) {
      const above = selected && fl.f > selected;
      fl.lift += ((above ? 16 + (fl.f - selected) * 2 : 0) - fl.lift) * Math.min(1, dt * 5);
      fl.g.position.y = (fl.f - 1) * FLOOR_H + fl.lift;
      fl.g.visible = fl.lift < 14;
      for (const p of fl.people) {
        const busy = BUSY.has(p.state) && !reduced;
        p.person.head.rotation.y = busy ? Math.sin(t * 0.6 + p.phase) * 0.18 : 0.25 * Math.sin(p.phase);
        p.person.head.rotation.x = busy ? 0.08 + Math.sin(t * 1.1 + p.phase) * 0.04 : -0.02;
        p.person.armL.rotation.x = -1.15 + (busy ? Math.sin(t * 13 + p.phase) * 0.06 : 0.25);
        p.person.armR.rotation.x = -1.15 + (busy ? Math.sin(t * 13 + p.phase + 1.4) * 0.06 : 0.25);
        p.person.torso.rotation.x = busy ? 0.1 : -0.08;
        const alert = p.state === "RISK_ALERT" || p.state === "ERROR";
        p.beacon.intensity = alert ? (reduced ? 6 : 4 + Math.sin(t * 6) * 3) : 0;
        p.ring.scale.setScalar(busy && !reduced ? 1 + Math.sin(t * 4 + p.phase) * 0.12 : 1);
      }
    }
    roof.position.y = 6 * FLOOR_H + 0.3 + (selected ? 30 : 0) * 0; roof.visible = !selected || selected === 6;
    crown.visible = signMesh.visible = roof.visible;
    for (let i = pulses.length - 1; i >= 0; i--) {
      const p = pulses[i];
      if (!p.mesh) { p.mesh = new THREE.Mesh(riserGeo, new THREE.MeshBasicMaterial({color: p.color, toneMapped: false})); p.light = new THREE.PointLight(p.color, 6, 10, 2); p.mesh.add(p.light); scene.add(p.mesh); }
      p.t += dt / 1.6;
      const y0 = (p.from - 1) * FLOOR_H + 2.2, y1 = (p.to - 1) * FLOOR_H + 2.2;
      p.mesh.position.set(W / 2 - 2.5, y0 + (y1 - y0) * Math.min(1, p.t), D / 2 - 2.5);
      if (p.t >= 1.15) { scene.remove(p.mesh); p.mesh.geometry !== riserGeo && p.mesh.geometry.dispose(); pulses.splice(i, 1); }
    }
    controls.update();
    renderer.render(scene, cam);
    placeLabels();
    raf = requestAnimationFrame(frame);
  }
  function placeLabels() {
    const r = canvas.getBoundingClientRect();
    floors.forEach((fl, i) => {
      const el = floorTags[i], wTag = el.offsetWidth || 220;
      v.set(W / 2 + 1.5, fl.g.position.y + 2.3, -D / 2 + 1).project(cam);
      let x = (v.x + 1) / 2 * r.width, y = (1 - v.y) / 2 * r.height, shift = "8px";
      if (x + wTag + 12 > r.width) {           // no room on the right: put it left of the tower
        v.set(-W / 2 - 1.5, fl.g.position.y + 2.3, D / 2).project(cam);
        x = Math.max(wTag + 8, (v.x + 1) / 2 * r.width); y = (1 - v.y) / 2 * r.height; shift = "calc(-100% - 8px)";
      }
      el.style.display = fl.g.visible && v.z < 1 ? "" : "none";
      el.style.transform = `translate(${x}px,${y}px) translate(${shift},-50%)`;
    });
    if (selAgent && selected) {
      const p = floors[selected - 1].people.find(p => p.agent === selAgent);
      if (p) {
        p.root.getWorldPosition(v); v.y += 2.6; v.project(cam);
        personTag.style.display = "";
        personTag.innerHTML = `<b>${esc(p.info?.agent || p.agent)}</b><span class="s-${p.state}">${p.state.replace("_", " ")}</span><em>${esc(p.task || "Waiting for work")}</em>`;
        personTag.style.transform = `translate(${(v.x + 1) / 2 * r.width}px,${(1 - v.y) / 2 * r.height}px) translate(-50%,-100%)`;
      }
    } else personTag.style.display = "none";
  }
  function resize() {
    const w = root.clientWidth, h = root.clientHeight;
    if (!w || !h) return;
    renderer.setSize(w, h, false); cam.aspect = w / h;
    cam.fov = w < 600 ? 48 : 36; cam.updateProjectionMatrix();
  }
  const ro = new ResizeObserver(resize); ro.observe(root); resize();
  frame();
  return {
    selectFloor, selectAgent, overview, refresh,
    zoom(f) { const d = cam.position.clone().sub(controls.target).multiplyScalar(f); cam.position.copy(controls.target).add(d); },
    dispose() { cancelAnimationFrame(raf); clearInterval(poll); unsub && unsub(); ro.disconnect(); renderer.dispose(); root.innerHTML = ""; }
  };
}

// ---------------- builders
function human(m, seed) {
  const root = new THREE.Group();
  const suit = m.suit[seed % m.suit.length], skin = m.skin[(seed * 7) % 4], hair = m.hair[(seed * 3) % 4];
  const cap = (r, l, mat) => { const o = new THREE.Mesh(new THREE.CapsuleGeometry(r, l, 6, 14), mat); o.castShadow = true; return o; };
  const hips = cap(0.15, 0.2, suit); hips.rotation.z = Math.PI / 2; hips.position.y = 0.86; root.add(hips);
  const torso = new THREE.Group(); torso.position.y = 0.92; root.add(torso);
  const chest = cap(0.19, 0.34, suit); chest.position.y = 0.3; chest.scale.z = 0.74; torso.add(chest);
  const collar = new THREE.Mesh(new THREE.CylinderGeometry(0.07, 0.11, 0.08, 14), m.shirt); collar.position.y = 0.57; torso.add(collar);
  const head = new THREE.Group(); head.position.y = 0.76; torso.add(head);
  const h = new THREE.Mesh(new THREE.SphereGeometry(0.115, 24, 18), skin); h.scale.set(0.9, 1.1, 0.98); h.castShadow = true; head.add(h);
  const hr = new THREE.Mesh(new THREE.SphereGeometry(0.122, 24, 16, 0, Math.PI * 2, 0, Math.PI * (seed % 3 === 1 ? 0.62 : 0.5)), hair);
  hr.rotation.x = 0.3; hr.position.z = 0.012; head.add(hr);
  const nose = new THREE.Mesh(new THREE.SphereGeometry(0.018, 8, 6), skin); nose.position.set(0, -0.005, -0.112); head.add(nose);
  const arm = (s) => {
    const a = new THREE.Group(); a.position.set(0.22 * s, 0.48, 0); torso.add(a);
    const up = cap(0.055, 0.22, suit); up.position.y = -0.15; a.add(up);
    const fa = new THREE.Group(); fa.position.y = -0.3; a.add(fa);
    const lo = cap(0.048, 0.2, suit); lo.position.y = -0.13; fa.add(lo); fa.rotation.x = -0.9;
    const hand = new THREE.Mesh(new THREE.SphereGeometry(0.045, 10, 8), skin); hand.position.y = -0.27; fa.add(hand);
    return a;
  };
  const armL = arm(-1), armR = arm(1);
  for (const s of [-1, 1]) {
    const thigh = cap(0.075, 0.34, suit); thigh.rotation.x = Math.PI / 2; thigh.position.set(0.1 * s, 0.86, -0.22); root.add(thigh);
    const shin = cap(0.065, 0.36, suit); shin.position.set(0.1 * s, 0.5, -0.42); root.add(shin);
    const shoe = new THREE.Mesh(new RoundedBoxGeometry(0.11, 0.08, 0.26, 2, 0.03), m.shoe); shoe.position.set(0.1 * s, 0.26, -0.47); root.add(shoe);
  }
  root.rotation.y = Math.PI;      // faces the desk
  return {root, head, torso, armL, armR};
}
function officeChair(m) {
  const g = new THREE.Group();
  const seat = new THREE.Mesh(new RoundedBoxGeometry(0.5, 0.08, 0.48, 2, 0.03), m.chair); seat.position.y = 0.5; seat.castShadow = true; g.add(seat);
  const back = new THREE.Mesh(new RoundedBoxGeometry(0.46, 0.62, 0.06, 2, 0.03), m.chair); back.position.set(0, 0.86, 0.24); back.rotation.x = -0.1; back.castShadow = true; g.add(back);
  const pole = new THREE.Mesh(new THREE.CylinderGeometry(0.025, 0.025, 0.4, 10), m.deskLeg); pole.position.y = 0.28; g.add(pole);
  for (let i = 0; i < 5; i++) { const l = new THREE.Mesh(new THREE.BoxGeometry(0.3, 0.03, 0.04), m.deskLeg); l.rotation.y = i * 1.2566; l.translateX(0.15); l.position.y = 0.06; g.add(l); }
  return g;
}
function pottedPlant(m) {
  const g = new THREE.Group();
  const pot = new THREE.Mesh(new THREE.CylinderGeometry(0.32, 0.26, 0.6, 20), m.pot); pot.position.y = 0.3; pot.castShadow = true; g.add(pot);
  for (let i = 0; i < 11; i++) {
    const l = new THREE.Mesh(new THREE.IcosahedronGeometry(0.28, 1), m.plant);
    l.position.set(Math.cos(i * 2.4) * 0.22, 0.85 + i * 0.09, Math.sin(i * 2.4) * 0.22); l.scale.set(1, 1.5, 0.6); l.rotation.y = i; l.castShadow = true; g.add(l);
  }
  return g;
}
function reception(m) {
  const g = new THREE.Group();
  const desk = new THREE.Mesh(new RoundedBoxGeometry(5, 1.1, 1, 3, 0.1), m.wood); desk.position.y = 0.55; desk.castShadow = true; g.add(desk);
  const top = new THREE.Mesh(new THREE.BoxGeometry(5.1, 0.05, 1.1), new THREE.MeshStandardMaterial({color: 0xf1ece4, roughness: 0.2})); top.position.y = 1.12; g.add(top);
  return g;
}
function meetingTable(m, chairs = true) {
  const g = new THREE.Group();
  const t = new THREE.Mesh(new RoundedBoxGeometry(5, 0.07, 2, 3, 0.03), m.wood); t.position.y = 0.74; t.castShadow = true; g.add(t);
  const base = new THREE.Mesh(new THREE.BoxGeometry(3, 0.72, 0.4), m.deskLeg); base.position.y = 0.36; g.add(base);
  if (chairs) for (let i = 0; i < 6; i++) { const c = officeChair(m); c.position.set(-1.8 + (i % 3) * 1.8, 0, i < 3 ? -1.3 : 1.3); c.rotation.y = i < 3 ? 0 : Math.PI; g.add(c); }
  return g;
}
function city(scene) {
  const tex = windowsTexture();
  const geo = new THREE.BoxGeometry(1, 1, 1);
  const mats = [
    new THREE.MeshStandardMaterial({color: 0x3b4250, roughness: 0.7, emissive: 0xffffff, emissiveMap: tex, emissiveIntensity: 0.32, map: tex}),
    new THREE.MeshPhysicalMaterial({color: 0x2a3a52, roughness: 0.08, metalness: 0.6, envMapIntensity: 1.6, emissive: 0xffffff, emissiveMap: tex, emissiveIntensity: 0.22, clearcoat: 1})];
  const n = 130, ims = mats.map(mt => new THREE.InstancedMesh(geo, mt, n)), m = new THREE.Matrix4(), cnt = [0, 0];
  let rng = 7; const rnd = () => (rng = (rng * 16807) % 2147483647) / 2147483647;
  for (let i = 0; i < 600 && cnt[0] + cnt[1] < 2 * n - 2; i++) {
    const gx = Math.round((rnd() - 0.5) * 12) * 42, gz = Math.round((rnd() - 0.5) * 12) * 42;
    if (Math.hypot(gx, gz) < 150) continue;
    const w = 16 + rnd() * 18, d = 16 + rnd() * 18, h = 14 + Math.pow(rnd(), 2) * 110, k = h > 60 ? 1 : 0;
    if (cnt[k] >= n) continue;
    m.compose(new THREE.Vector3(gx, h / 2 - 0.4, gz), new THREE.Quaternion(), new THREE.Vector3(w, h, d)); ims[k].setMatrixAt(cnt[k]++, m);
  }
  ims.forEach((im, k) => { im.count = cnt[k]; im.receiveShadow = true; scene.add(im); });
  // streets with lamps around the plaza
  const lampMat = new THREE.MeshBasicMaterial({color: 0xffd9a0, toneMapped: false}), pole = new THREE.MeshStandardMaterial({color: 0x2b2f38, metalness: 0.7, roughness: 0.4});
  for (let i = -5; i <= 5; i++) for (const z of [-50, 50]) {
    const p = new THREE.Mesh(new THREE.CylinderGeometry(0.08, 0.1, 6, 8), pole); p.position.set(i * 11, 3, z); scene.add(p);
    const b = new THREE.Mesh(new THREE.SphereGeometry(0.28, 12, 8), lampMat); b.position.set(i * 11, 6.1, z); scene.add(b);
  }
}
function trees(scene, m) {
  const trunk = new THREE.MeshStandardMaterial({color: 0x4a3a2c, roughness: 0.9});
  const leaf = new THREE.MeshStandardMaterial({color: 0x2c5a37, roughness: 0.85});
  for (const [x, z] of [[-34, 30], [-20, 34], [26, 34], [40, 28], [44, 6], [44, -14], [-44, -6], [-44, 16]]) {
    const t = new THREE.Mesh(new THREE.CylinderGeometry(0.2, 0.28, 3, 8), trunk); t.position.set(x, 1.5, z); t.castShadow = true; scene.add(t);
    const c = new THREE.Mesh(new THREE.IcosahedronGeometry(2.2, 1), leaf); c.position.set(x, 4.4, z); c.scale.y = 1.25; c.castShadow = true; scene.add(c);
  }
}
function skyTexture() {
  const c = document.createElement("canvas"); c.width = 16; c.height = 512;
  const x = c.getContext("2d"), g = x.createLinearGradient(0, 0, 0, 512);
  g.addColorStop(0, "#0a1222"); g.addColorStop(0.55, "#1c2b47"); g.addColorStop(0.8, "#4a4a5a"); g.addColorStop(1, "#c98b5e");
  x.fillStyle = g; x.fillRect(0, 0, 16, 512);
  const t = new THREE.CanvasTexture(c); t.colorSpace = THREE.SRGBColorSpace; return t;
}
function windowsTexture() {
  const c = document.createElement("canvas"); c.width = 128; c.height = 256;
  const x = c.getContext("2d"); x.fillStyle = "#0d1018"; x.fillRect(0, 0, 128, 256);
  for (let r = 0; r < 32; r++) for (let k = 0; k < 16; k++) if (((r * 31 + k * 17) % 7) < 2) { x.fillStyle = (r + k) % 3 ? "#f3d9a4" : "#cfe0ff"; x.fillRect(k * 8 + 2, r * 8 + 2, 4, 4); }
  const t = new THREE.CanvasTexture(c); t.colorSpace = THREE.SRGBColorSpace; t.wrapS = t.wrapT = THREE.RepeatWrapping; return t;
}
function noiseNormal(n, strength, seed) {
  const c = document.createElement("canvas"); c.width = c.height = n; const x = c.getContext("2d"), img = x.createImageData(n, n);
  const h = new Float32Array(n * n); let r = seed * 9301 + 49297;
  const rnd = () => (r = (r * 16807) % 2147483647) / 2147483647;
  for (let i = 0; i < n * n; i++) h[i] = rnd();
  for (let pass = 0; pass < 2; pass++) for (let i = 0; i < n * n; i++) h[i] = (h[i] + h[(i + 1) % (n * n)] + h[(i + n) % (n * n)]) / 3;
  for (let y = 0; y < n; y++) for (let xx = 0; xx < n; xx++) {
    const i = y * n + xx, dx = (h[y * n + (xx + 1) % n] - h[i]) * strength, dy = (h[((y + 1) % n) * n + xx] - h[i]) * strength;
    const l = Math.hypot(dx, dy, 1); img.data.set([(-dx / l * 0.5 + 0.5) * 255, (-dy / l * 0.5 + 0.5) * 255, (1 / l * 0.5 + 0.5) * 255, 255], i * 4);
  }
  x.putImageData(img, 0, 0); return new THREE.CanvasTexture(c);
}
function veneer() {
  const c = document.createElement("canvas"); c.width = 512; c.height = 256; const x = c.getContext("2d");
  x.fillStyle = "#cdb898"; x.fillRect(0, 0, 512, 256);
  for (let i = 0; i < 140; i++) { x.strokeStyle = `rgba(${110 + (i * 37) % 40},${80 + (i * 13) % 30},${50 + (i * 7) % 20},${0.08 + (i % 5) * 0.03})`;
    x.lineWidth = 1 + (i % 3); x.beginPath(); const y0 = (i * 53) % 256; x.moveTo(0, y0);
    for (let xx = 0; xx <= 512; xx += 32) x.lineTo(xx, y0 + Math.sin(xx / 70 + i) * 4); x.stroke(); }
  const t = new THREE.CanvasTexture(c); t.colorSpace = THREE.SRGBColorSpace; return t;
}
function makeDisplay(w, h, transparent = false) {
  const c = document.createElement("canvas"); c.width = w; c.height = h;
  const t = new THREE.CanvasTexture(c); t.colorSpace = THREE.SRGBColorSpace; t.anisotropy = 4;
  return {c, x: c.getContext("2d"), tex: t, transparent};
}
function drawSign(d, txt) {
  const {x, c} = d; x.clearRect(0, 0, c.width, c.height);
  x.fillStyle = "#eef2f8"; x.font = "600 96px Inter, Helvetica, Arial, sans-serif"; x.textAlign = "center"; x.textBaseline = "middle";
  x.letterSpacing = "18px"; x.fillText(txt, c.width / 2, c.height / 2 + 4); d.tex.needsUpdate = true;
}
function drawScreen(d, a) {
  const {x, c} = d, busy = BUSY.has(a.state), col = "#" + (STATE_COL[a.state] ?? 0x8a93a6).toString(16).padStart(6, "0");
  x.fillStyle = a.state === "OFFLINE" || a.state === "DISABLED" ? "#050608" : "#0b111c"; x.fillRect(0, 0, c.width, c.height);
  if (a.state !== "OFFLINE" && a.state !== "DISABLED") {
    x.fillStyle = col; x.fillRect(0, 0, c.width, 18);
    x.fillStyle = "#0b111c"; x.font = "700 12px Inter, Arial"; x.fillText(a.state.replace("_", " "), 8, 13);
    x.fillStyle = "#cfd7e6"; x.font = "600 13px Inter, Arial"; wrap(x, a.task || "Waiting for work", 8, 40, c.width - 16, 16, 3);
    if (busy) { x.strokeStyle = col; x.lineWidth = 2; x.beginPath(); for (let i = 0; i <= 24; i++) { const y = 130 - ((i * 37 + a.agent.length * 13) % 30); i ? x.lineTo(8 + i * 10, y) : x.moveTo(8, y); } x.stroke(); }
  }
  d.tex.needsUpdate = true;
}
function drawWall(d, fd, sc) {
  const {x, c} = d, W = c.width, H = c.height;
  const g = x.createLinearGradient(0, 0, 0, H); g.addColorStop(0, "#0b1322"); g.addColorStop(1, "#070b14");
  x.fillStyle = g; x.fillRect(0, 0, W, H);
  const hc = "#" + (HEALTH[fd.health] ?? 0xf2b84b).toString(16).padStart(6, "0");
  x.fillStyle = hc; x.fillRect(0, 0, W, 6);
  x.fillStyle = "#eef2f8"; x.font = "600 34px Inter, Arial"; x.fillText(`${fd.floor} · ${fd.name}`, 28, 50);
  x.textAlign = "right"; x.font = "600 20px Inter, Arial"; x.fillStyle = hc; x.fillText(fd.health.toUpperCase() + (sc.mode ? " · " + sc.mode.toUpperCase() : ""), W - 28, 46); x.textAlign = "left";
  const rows = [], money = v => v == null ? "—" : (v < 0 ? "−$" : "$") + Math.abs(v).toLocaleString("en-US", {maximumFractionDigits: 0});
  if (fd.floor === 1 && sc.account) rows.push(["Equity", money(sc.account.equity)], ["Daily P&L", money(sc.account.daily_pnl)], ["Buying power", money(sc.account.buying_power)], ["System", Object.values(sc.health || {}).every(v => v === "healthy") ? "all healthy" : "attention needed"]);
  if (fd.floor === 2) (sc.opportunities || []).slice(0, 5).forEach(o => rows.push([o.symbol + " · " + o.setup, o.confidence != null ? Math.round(o.confidence * 100) + "% hist." : "—"]));
  if (fd.floor === 3) { (sc.positions || []).slice(0, 3).forEach(p => rows.push([p.symbol + " × " + p.qty, money(p.unrealised_pnl)])); (sc.orders || []).slice(0, 5 - Math.min(3, (sc.positions || []).length)).forEach(o => rows.push([`${o.side} ${o.qty} ${o.symbol}`, o.status])); }
  if (fd.floor === 4 && sc.research) rows.push(["Last backtest", sc.research.last_backtest || "none"], ["CAGR", sc.research.cagr_pct != null ? sc.research.cagr_pct + "%" : "—"], ["Live-eligible strategies", sc.research.live_eligible ? "yes" : "none"]);
  if (fd.floor === 5 && sc.risk) rows.push(["Kill switch", sc.risk.kill_switch ? "ON" : "off"], ["Broker state", sc.risk.broker_state], ["Live", sc.risk.live_armed ? "ARMED" : "disarmed"], ["Rejections 24h", String(sc.risk.rejections_24h)]);
  if (fd.floor === 6 && sc.health) Object.entries(sc.health).slice(0, 6).forEach(([k, v]) => rows.push([k.replace("_", " "), v]));
  if (!rows.length) fd.agents.slice(0, 5).forEach(a => rows.push([a.agent.replace("_", " "), (a.task || a.state.toLowerCase()).slice(0, 40)]));
  let y = 108;
  for (const [k, v] of rows.slice(0, 6)) {
    x.fillStyle = "#16213a"; x.fillRect(28, y - 30, W - 56, 40);
    x.fillStyle = "#c8d2e4"; x.font = "500 22px Inter, Arial"; x.fillText(String(k).slice(0, 40), 44, y - 3);
    x.textAlign = "right"; x.fillStyle = /ON|ARMED|offline|error|reject|blocked|uncertain|attention|−/.test(String(v)) ? "#ff8a80" : "#9ff0cf";
    x.font = "600 22px Inter, Arial"; x.fillText(String(v).slice(0, 24), W - 44, y - 3); x.textAlign = "left";
    y += 46;
  }
  const working = fd.agents.filter(a => BUSY.has(a.state)).length;
  x.fillStyle = "#7f8aa3"; x.font = "500 18px Inter, Arial"; x.fillText(`${working} of ${fd.agents.length} agents working`, 28, H - 14);
  d.tex.needsUpdate = true;
}
function wrap(x, text, px, py, w, lh, maxLines) {
  const words = String(text).split(" "); let line = "", n = 0;
  for (const wd of words) { const t = line ? line + " " + wd : wd; if (x.measureText(t).width > w && line) { x.fillText(line, px, py + n * lh); line = wd; if (++n >= maxLines) return; } else line = t; }
  x.fillText(line, px, py + n * lh);
}
function esc(v) { return String(v ?? "").replace(/[&<>"']/g, c => ({"&": "&amp;", "<": "&lt;", ">": "&gt;", '"': "&quot;", "'": "&#39;"}[c])); }
