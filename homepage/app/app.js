// Slicer Station app: open a model, place it, slice on the home server, preview, print.
import * as THREE from "three";
import { OrbitControls } from "./vendor/OrbitControls.js";
import { STLLoader } from "./vendor/STLLoader.js";

const $ = (id) => document.getElementById(id);
const API = "../api/app/";
const KEY = "slicerStationAuth";               // shared with the upload page
const SLOT_COLORS = ["#F2A33A", "#2BB673", "#6AA9FF", "#E5534B", "#B07CFF", "#F0F0F0", "#3A3A3A", "#FFD23F"];
const FEATURES = ["Outer wall", "Inner wall", "Overhang wall", "Sparse infill", "Internal solid infill",
  "Solid infill", "Top surface", "Bottom surface", "Bridge", "Internal Bridge", "Gap infill", "Skirt", "Brim",
  "Support", "Support interface", "Support transition", "Prime tower", "Ironing", "Custom", "Other"];
const FEATURE_COLORS = ["#FF7A1A", "#FFD23F", "#3D7BFF", "#B3263B", "#9A4DDB", "#9A4DDB", "#FF3B3B", "#4DB3A8",
  "#5EA3E6", "#5EA3E6", "#F2F2F2", "#6E7781", "#6E7781", "#2BB673", "#1E7F4E", "#1E7F4E", "#AAAAAA", "#FF9BD2",
  "#555B61", "#555B61"];

// ---------------------------------------------------------------- state
let auth = null;
try { auth = localStorage.getItem(KEY) || sessionStorage.getItem(KEY); } catch (e) {}
let project = null;          // current project (server JSON)
let catalog = null;          // { printers, processes, filaments, defaults }
let printerInfo = null;      // bed size etc. from /resolve
const models = new Map();    // object id -> THREE.Mesh
let selected = null;
let mode = "move";
let layFlatArmed = false;
let view = "plate";
let preview = null;          // parsed preview data
let colorMode = "feature";

// ---------------------------------------------------------------- helpers
function toast(msg, bad = false, ms = 2600) {
  const t = $("toast");
  t.textContent = msg;
  t.classList.toggle("bad", bad);
  t.classList.remove("hidden");
  clearTimeout(toast.timer);
  toast.timer = setTimeout(() => t.classList.add("hidden"), ms);
}

function remember(v) {
  auth = v;
  try { v ? localStorage.setItem(KEY, v) : (localStorage.removeItem(KEY), sessionStorage.removeItem(KEY)); } catch (e) {}
}

async function api(path, opts = {}) {
  const headers = { Authorization: auth || "", ...(opts.headers || {}) };
  let body = opts.body;
  if (opts.json !== undefined) { body = JSON.stringify(opts.json); headers["Content-Type"] = "application/json"; }
  const res = await fetch(API + path, { method: opts.method || (body ? "POST" : "GET"), headers, body });
  if (res.status === 401) { remember(null); show("login"); throw new Error("Please log in again"); }
  if (opts.raw) {
    if (!res.ok) throw new Error((await res.json().catch(() => ({}))).error || `Error ${res.status}`);
    return res;
  }
  const data = await res.json().catch(() => ({}));
  if (!res.ok) throw new Error(data.error || "Something went wrong");
  return data;
}

function upload(path, file, onProgress) {
  return new Promise((resolve, reject) => {
    const xhr = new XMLHttpRequest();
    xhr.open("POST", API + path);
    xhr.setRequestHeader("Authorization", auth || "");
    xhr.upload.onprogress = (e) => e.lengthComputable && onProgress(e.loaded / e.total);
    xhr.onload = () => {
      let data = {};
      try { data = JSON.parse(xhr.responseText); } catch (e) {}
      if (xhr.status === 401) { remember(null); show("login"); return reject(new Error("Please log in again")); }
      xhr.status === 200 ? resolve(data) : reject(new Error(data.error || "Upload failed"));
    };
    xhr.onerror = () => reject(new Error("Can't reach the server"));
    xhr.send(file);
  });
}

const debounce = (fn, ms) => { let t; const d = (...a) => { clearTimeout(t); t = setTimeout(() => fn(...a), ms); }; d.flush = () => { clearTimeout(t); fn(); }; return d; };
const shortName = (n) => (n || "").replace(/\s*@.*$/, "");
const fmtTime = (s) => { s = Math.round(s || 0); const h = Math.floor(s / 3600), m = Math.floor((s % 3600) / 60);
  return h ? `${h} h ${String(m).padStart(2, "0")} m` : m ? `${m} m ${String(s % 60).padStart(2, "0")} s` : `${s} s`; };
const ago = (t) => { const d = (Date.now() / 1000 - t); if (d < 60) return "just now"; if (d < 3600) return `${Math.floor(d / 60)} min ago`;
  if (d < 86400) return `${Math.floor(d / 3600)} h ago`; return new Date(t * 1000).toLocaleDateString(); };
const esc = (s) => String(s).replace(/[&<>"']/g, (c) => ({ "&": "&amp;", "<": "&lt;", ">": "&gt;", '"': "&quot;", "'": "&#39;" }[c]));

function show(screen) {
  for (const id of ["login", "home", "work"]) $(id).classList.toggle("hidden", id !== screen);
  if (screen === "work") resize();
}
function openSheet(id) { $(id).classList.remove("hidden"); }
function closeSheet(id) { $(id).classList.add("hidden"); }
document.querySelectorAll(".overlay").forEach((o) => {
  o.addEventListener("click", (e) => { if (e.target === o || e.target.closest("[data-close]")) o.classList.add("hidden"); });
});

// ---------------------------------------------------------------- login
$("loginForm").addEventListener("submit", async (e) => {
  e.preventDefault();
  const token = "Basic " + btoa(unescape(encodeURIComponent($("u").value + ":" + $("p").value)));
  const res = await fetch(API + "status", { headers: { Authorization: token } }).catch(() => null);
  if (!res) return ($("loginMsg").textContent = "Can't reach the server.");
  if (res.status === 401) return ($("loginMsg").textContent = "Wrong user name or password.");
  if (!res.ok) return ($("loginMsg").textContent = "The slicer app isn't running yet. Try again in a minute.");
  remember(token);
  route();
});
$("logoutBtn").addEventListener("click", () => { remember(null); closeSheet("appMenu"); show("login"); });

// ---------------------------------------------------------------- routing
window.addEventListener("hashchange", route);
async function route() {
  if (!auth) return show("login");
  const m = location.hash.match(/^#p\/([a-f0-9]{12})(?:\/(preview))?/);
  if (m) {
    if (!project || project.id !== m[1]) {
      try { await openProject(m[1]); } catch (e) { toast(e.message, true); location.hash = ""; return; }
    }
    show("work");
    setView(m[2] ? "preview" : "plate");
  } else {
    saveNow();
    project = null;
    show("home");
    loadHome();
    homePrinterStatus();
  }
}

// ---------------------------------------------------------------- home
async function loadHome() {
  let data;
  try { data = await api("projects"); } catch (e) { return toast(e.message, true); }
  const grid = $("projectGrid");
  grid.innerHTML = "";
  $("noProjects").classList.toggle("hidden", data.projects.length > 0);
  for (const p of data.projects) {
    const el = document.createElement("div");
    el.className = "proj";
    let est = p.slice ? `${fmtTime(p.slice.time)} · ${p.slice.grams} g` : `${p.objects} model${p.objects === 1 ? "" : "s"}`;
    if (p.plates > 1) est = `${p.plates} plates · ${est}`;
    el.innerHTML = `<div class="thumb"><svg viewBox="0 0 24 24" style="width:40px;height:40px"><path d="M12 3l8 4.5v9L12 21l-8-4.5v-9z"/></svg></div>
      <div class="info"><div class="name">${esc(p.name)}</div><div class="meta">${esc(est)} · ${ago(p.updated)}</div></div>
      <button class="icon-btn more" aria-label="Project menu"><svg viewBox="0 0 24 24"><circle cx="12" cy="5" r="1.6"/><circle cx="12" cy="12" r="1.6"/><circle cx="12" cy="19" r="1.6"/></svg></button>`;
    el.addEventListener("click", (e) => {
      if (e.target.closest(".more")) return projectMenu(p);
      location.hash = `#p/${p.id}`;
    });
    grid.appendChild(el);
    if (p.thumb) {
      api(`projects/${p.id}/thumb?t=${Math.floor(p.updated)}`, { raw: true })
        .then((r) => r.blob()).then((b) => {
          const t = el.querySelector(".thumb");
          t.innerHTML = "";
          t.style.backgroundImage = `url(${URL.createObjectURL(b)})`;
        }).catch(() => {});
    }
  }
}

function projectMenu(p) {
  $("pmTitle").textContent = p.name;
  $("pmRename").onclick = async () => {
    const name = prompt("Project name", p.name);
    closeSheet("projectMenu");
    if (name && name.trim()) { await api(`projects/${p.id}`, { method: "PUT", json: { name: name.trim() } }).catch((e) => toast(e.message, true)); loadHome(); }
  };
  $("pmDuplicate").onclick = async () => {
    closeSheet("projectMenu");
    await api(`projects/${p.id}/duplicate`, { method: "POST" }).catch((e) => toast(e.message, true));
    loadHome();
  };
  $("pmDelete").onclick = async () => {
    closeSheet("projectMenu");
    if (!confirm(`Delete “${p.name}”? This can't be undone.`)) return;
    await api(`projects/${p.id}/delete`, { method: "POST" }).catch((e) => toast(e.message, true));
    loadHome();
  };
  openSheet("projectMenu");
}
$("menuBtn").addEventListener("click", async () => {
  openSheet("appMenu");
  try { const s = await api("status"); $("aboutLine").textContent = `Slicing with OrcaSlicer ${s.orca} on your server.`; } catch (e) {}
});

// ---- inbox: the iPad Share menu shortcut posts files to a private address
async function showInbox(reset) {
  try {
    const r = await api("inbox-key", reset ? { method: "POST" } : {});
    const site = location.origin;
    $("inboxUrl").value = `${site}/api/app/inbox?key=${encodeURIComponent(r.key)}&site=${encodeURIComponent(site)}`;
  } catch (e) { toast(e.message, true); }
}
$("inboxBtn").addEventListener("click", () => { closeSheet("appMenu"); openSheet("inboxSheet"); showInbox(false); });
$("inboxCopy").addEventListener("click", async () => {
  const t = $("inboxUrl");
  try { await navigator.clipboard.writeText(t.value); }
  catch (e) { t.focus(); t.select(); t.setSelectionRange(0, t.value.length); document.execCommand("copy"); }
  toast("Address copied");
});
$("inboxReset").addEventListener("click", async () => {
  if (!confirm("Make a new address? The shortcut stops working until you paste the new one into it.")) return;
  await showInbox(true);
  toast("New address made. Paste it into the shortcut.");
});

async function openFiles(files, intoProject) {
  const file = files && files[0];
  if (!file) return;
  const box = $("uploadBox");
  if (!intoProject) {
    box.classList.remove("hidden");
    $("uploadName").textContent = file.name;
  }
  const progress = (f) => {
    if (intoProject) return toast(f < 1 ? `Uploading… ${Math.round(f * 100)}%` : "Reading the model…", false, 60000);
    $("uploadBar").style.width = `${Math.round(f * 100)}%`;
    $("uploadPct").textContent = f < 1 ? `${Math.round(f * 100)}%` : "Reading the model…";
  };
  try {
    if (intoProject) {
      saveNow();
      const res = await upload(`projects/${project.id}/models?name=${encodeURIComponent(file.name)}`, file, progress);
      project = res.project;
      await syncModels();
      placeNew(res.added.filter((o) => !o.position).map((o) => o.id));
      resetView();
      updateSettingsLine();
      updateStatus();
      toast([`Added ${res.added.length} model${res.added.length === 1 ? "" : "s"}.`, ...(res.notes || [])].join(" "), false, (res.notes || []).length ? 8000 : 2600);
    } else {
      const p = await upload(`projects?name=${encodeURIComponent(file.name)}`, file, progress);
      location.hash = `#p/${p.id}`;
      if ((p.notes || []).length) setTimeout(() => toast(p.notes.join(" "), false, 9000), 1200);
    }
  } catch (e) {
    toast(e.message, true, 6000);
  } finally {
    box.classList.add("hidden");
    $("uploadBar").style.width = "0";
  }
}
$("openFile").addEventListener("change", (e) => { openFiles(e.target.files, false); e.target.value = ""; });
$("addFile").addEventListener("change", (e) => { openFiles(e.target.files, true); e.target.value = ""; });
const openCard = $("openCard");
openCard.addEventListener("dragover", (e) => { e.preventDefault(); openCard.classList.add("over"); });
openCard.addEventListener("dragleave", () => openCard.classList.remove("over"));
openCard.addEventListener("drop", (e) => { e.preventDefault(); openCard.classList.remove("over"); openFiles(e.dataTransfer.files, false); });

// ---------------------------------------------------------------- 3D scene
const renderer = new THREE.WebGLRenderer({ antialias: true, preserveDrawingBuffer: false });
renderer.setPixelRatio(Math.min(window.devicePixelRatio, 2));
renderer.setClearColor(0x111315);
$("viewport").appendChild(renderer.domElement);
const scene = new THREE.Scene();
const camera = new THREE.PerspectiveCamera(40, 1, 1, 5000);
camera.up.set(0, 0, 1);
const controls = new OrbitControls(camera, renderer.domElement);
controls.enableDamping = true;
controls.dampingFactor = 0.12;
controls.screenSpacePanning = true;
controls.maxPolarAngle = Math.PI * 0.96;
scene.add(new THREE.HemisphereLight(0xffffff, 0x30343a, 1.6));
const sun = new THREE.DirectionalLight(0xffffff, 1.6);
sun.position.set(-150, -250, 400);
scene.add(sun);
const bedGroup = new THREE.Group();
const modelGroup = new THREE.Group();
const previewGroup = new THREE.Group();
scene.add(bedGroup, modelGroup, previewGroup);
const loader = new STLLoader();
const raycaster = new THREE.Raycaster();
let needsRender = true;
const requestRender = () => (needsRender = true);
controls.addEventListener("change", requestRender);

function resize() {
  const el = $("viewport");
  const w = el.clientWidth || window.innerWidth, h = el.clientHeight || window.innerHeight;
  renderer.setSize(w, h, false);
  camera.aspect = w / h;
  camera.updateProjectionMatrix();
  requestRender();
}
window.addEventListener("resize", resize);
(function loop() {
  requestAnimationFrame(loop);
  if (controls.update() || needsRender) {
    needsRender = false;
    renderer.render(scene, camera);
  }
})();

function bedBounds() {
  const pts = printerInfo?.bed || [[0, 0], [256, 0], [256, 256], [0, 256]];
  const xs = pts.map((p) => p[0]), ys = pts.map((p) => p[1]);
  return { x0: Math.min(...xs), x1: Math.max(...xs), y0: Math.min(...ys), y1: Math.max(...ys), h: printerInfo?.height || 250 };
}

function buildBed() {
  bedGroup.clear();
  const b = bedBounds();
  const shape = new THREE.Shape((printerInfo?.bed || [[b.x0, b.y0], [b.x1, b.y0], [b.x1, b.y1], [b.x0, b.y1]]).map(([x, y]) => new THREE.Vector2(x, y)));
  const plate = new THREE.Mesh(new THREE.ShapeGeometry(shape), new THREE.MeshStandardMaterial({ color: 0x24282d, roughness: 0.9 }));
  plate.position.z = -0.05;
  bedGroup.add(plate);
  const grid = [];
  for (let x = Math.ceil(b.x0 / 10) * 10; x <= b.x1; x += 10) grid.push(x, b.y0, 0, x, b.y1, 0);
  for (let y = Math.ceil(b.y0 / 10) * 10; y <= b.y1; y += 10) grid.push(b.x0, y, 0, b.x1, y, 0);
  const gg = new THREE.BufferGeometry();
  gg.setAttribute("position", new THREE.Float32BufferAttribute(grid, 3));
  bedGroup.add(new THREE.LineSegments(gg, new THREE.LineBasicMaterial({ color: 0x343a41 })));
  const edge = new THREE.BufferGeometry().setFromPoints([...shape.getPoints(), shape.getPoints()[0]].map((p) => new THREE.Vector3(p.x, p.y, 0.02)));
  bedGroup.add(new THREE.Line(edge, new THREE.LineBasicMaterial({ color: 0x5b636c })));
  const ex = printerInfo?.exclude || [];
  if (ex.length >= 3) {
    const es = new THREE.Shape(ex.map(([x, y]) => new THREE.Vector2(x, y)));
    const m = new THREE.Mesh(new THREE.ShapeGeometry(es), new THREE.MeshBasicMaterial({ color: 0x5a2626, transparent: true, opacity: 0.8 }));
    m.position.z = 0.03;
    bedGroup.add(m);
  }
  const box = new THREE.Box3(new THREE.Vector3(b.x0, b.y0, 0), new THREE.Vector3(b.x1, b.y1, b.h));
  const helper = new THREE.Box3Helper(box, 0x2a2e33);
  bedGroup.add(helper);
  requestRender();
}

// Frame the models (or the whole bed when it's empty), looking from the front at 40°.
function resetView(wholeBed = false) {
  const b = bedBounds();
  const box = new THREE.Box3();
  if (!wholeBed) for (const m of models.values()) { m.updateMatrixWorld(true); box.expandByObject(m); }
  if (box.isEmpty()) box.set(new THREE.Vector3(b.x0, b.y0, 0), new THREE.Vector3(b.x1, b.y1, 0));
  const c = box.getCenter(new THREE.Vector3());
  const s = box.getSize(new THREE.Vector3());
  const r = Math.max(Math.hypot(s.x, s.y, s.z) / 2, 45);   // never closer than a ~90 mm area
  const vfov = THREE.MathUtils.degToRad(camera.fov);
  const hfov = 2 * Math.atan(Math.tan(vfov / 2) * camera.aspect);
  const dist = (r / Math.sin(Math.min(vfov, hfov) / 2)) * 1.05;
  const elev = THREE.MathUtils.degToRad(40);
  controls.target.copy(c);
  camera.position.set(c.x, c.y - dist * Math.cos(elev), c.z + dist * Math.sin(elev));
  // Shift the view down a little so the floating panels don't cover the models.
  camera.lookAt(c);
  camera.updateMatrixWorld();
  const up = new THREE.Vector3(0, 1, 0).applyQuaternion(camera.quaternion).multiplyScalar(-r * (camera.aspect < 1 ? 0.32 : 0.1));
  controls.target.add(up);
  camera.position.add(up);
  controls.update();
  requestRender();
}
let viewToggle = false;
$("viewBtn").addEventListener("click", () => { viewToggle = !viewToggle; resetView(viewToggle); });

// ---------------------------------------------------------------- project
async function openProject(id) {
  clearModels();
  previewGroup.clear();
  preview = null;
  project = await api(`projects/${id}`);
  $("projectName").textContent = project.name;
  await Promise.all([loadCatalog(), resolvePrinter()]);
  buildBed();
  resize();
  await syncModels();
  const unplaced = plateObjects().filter((o) => !o.position).map((o) => o.id);
  if (unplaced.length) placeNew(unplaced);
  resetView();
  updateSettingsLine();
  updateStatus();
  if (project.job && ["waiting", "slicing"].includes(project.job.state)) watchSlice(project.job.plate || 0);
}

// ---- plates: the editor shows one plate at a time; each plate is sliced on its own
const curPlate = () => (project && project.plate) || 0;
const plateObjects = () => project.objects.filter((o) => (o.plate || 0) === curPlate());
function unslice(plate = curPlate()) {
  if (project.slices) delete project.slices[plate];
  if (plate === curPlate()) project.slice = null;
}
function renderPlates() {
  const box = $("plates");
  if (!project) return;
  const n = project.plates || 1;
  box.innerHTML = "";
  box.classList.toggle("hidden", n === 1 && view === "preview");
  box.classList.toggle("right", view === "preview");   // the colour key sits on the left there
  const tool = (html, label, fn, cls = "") => {
    const b = document.createElement("button");
    b.className = "tool " + cls;
    b.innerHTML = html;
    b.setAttribute("aria-label", label);
    b.title = label;
    b.onclick = fn;
    box.appendChild(b);
  };
  for (let i = 0; i < n; i++) {
    const done = project.slices && project.slices[i] ? '<i class="done"></i>' : "";
    tool(`${i + 1}${done}`, `Plate ${i + 1}`, () => switchPlate(i), i === curPlate() ? "on" : "");
  }
  if (view !== "plate") return;
  if (n < 20) tool('<svg viewBox="0 0 24 24"><rect x="3" y="5" width="18" height="14" rx="2"/><path d="M12 9v6M9 12h6"/></svg>', "Add a plate", addPlate);
  if (n > 1) tool('<svg viewBox="0 0 24 24"><path d="M5 7h14M10 7V4h4v3M7 7l1 13h8l1-13"/></svg>', "Remove this plate", removePlate, "trash");
}
async function switchPlate(k) {
  if (!project || k === curPlate()) return;
  if (mode === "paint") await savePaintNow();
  select(null);
  project.plate = k;
  project.slice = (project.slices && project.slices[k]) || null;
  await syncModels();
  const unplaced = plateObjects().filter((o) => !o.position).map((o) => o.id);
  if (unplaced.length) placeNew(unplaced); else save();
  resetView();
  updateStatus();
  if (view === "preview") loadPreview();
}
function addPlate() {
  project.plates = (project.plates || 1) + 1;
  switchPlate(project.plates - 1);
  toast(`Plate ${project.plates} added. Add models with +, or move one here from its Move panel.`, false, 4000);
}
async function removePlate() {
  const k = curPlate(), n = plateObjects().length;
  if (!confirm(`Remove Plate ${k + 1}${n ? ` and its ${n} model${n === 1 ? "" : "s"}` : ""}?`)) return;
  select(null);
  for (const o of plateObjects()) paintData.delete(o.id);
  project.objects = project.objects.filter((o) => (o.plate || 0) !== k)
    .map((o) => ((o.plate || 0) > k ? { ...o, plate: o.plate - 1 } : o));
  project.plates -= 1;
  project.slices = {};             // plates were renumbered: the server drops all slices too
  project.plate = -1;              // force switchPlate to redraw
  await switchPlate(Math.max(0, k - 1));
}
async function moveToPlate(id, k) {
  const o = objById(id);
  if (!o || (o.plate || 0) === k) return;
  if (mode === "paint") await savePaintNow();
  if (k >= (project.plates || 1)) project.plates = k + 1;
  select(null);
  unslice();
  unslice(k);
  o.plate = k;
  o.position = null;               // it finds a free spot when that plate is opened
  const m = models.get(id);
  if (m) { modelGroup.remove(m); models.delete(id); }
  checkBounds();
  updateStatus();
  save();
  requestRender();
  toast(`Moved to Plate ${k + 1}`);
}

function clearModels() {
  for (const m of models.values()) { modelGroup.remove(m); m.geometry.dispose(); }
  models.clear();
  select(null);
}

const meshCache = new Map();
async function syncModels() {
  const want = new Set(plateObjects().map((o) => o.id));
  for (const [id, m] of models) if (!want.has(id)) { modelGroup.remove(m); models.delete(id); }
  for (const o of plateObjects()) {
    let mesh = models.get(o.id);
    if (!mesh) {
      let geom = meshCache.get(project.id + o.mesh);
      if (!geom) {
        const res = await api(`projects/${project.id}/mesh/${o.mesh}`, { raw: true });
        geom = loader.parse(await res.arrayBuffer());
        geom.computeBoundingBox();
        meshCache.set(project.id + o.mesh, geom);
      }
      if (o.parts && o.parts.length > 1) geom = geom.clone();   // its own part colours
      mesh = new THREE.Mesh(geom, new THREE.MeshStandardMaterial({ color: 0xcccccc, roughness: 0.55, metalness: 0.05 }));
      mesh.userData.id = o.id;
      models.set(o.id, mesh);
      modelGroup.add(mesh);
    }
    if (o.position) mesh.position.fromArray(o.position);
    mesh.quaternion.fromArray(o.quaternion || [0, 0, 0, 1]);
    mesh.scale.fromArray(o.scale || [1, 1, 1]);
    paintModel(o.id);
  }
  checkBounds();
  requestRender();
}

const objById = (id) => project.objects.find((o) => o.id === id);
function slotColor(i) {
  const f = project.settings.filaments || [];
  return (f[i] && f[i].color) || SLOT_COLORS[i % SLOT_COLORS.length];
}
const hasParts = (o) => !!(o && o.parts && o.parts.length > 1);
// A model made of parts in different filaments: colour each part through vertex colours.
function partColors(m, o) {
  const key = o.parts.map((p) => slotColor(p.slot || 0)).join();
  if (m.userData.partKey === key) return;
  m.userData.partKey = key;
  const g = m.geometry, n = g.attributes.position.count;
  let col = g.getAttribute("color");
  if (!col || col.count !== n) { col = new THREE.BufferAttribute(new Float32Array(n * 3), 3); g.setAttribute("color", col); }
  const c = new THREE.Color();
  let v = 0;
  for (const p of o.parts) {
    c.set(slotColor(p.slot || 0));
    for (let t = 0; t < p.triangles * 3 && v < n; t++, v++) col.setXYZ(v, c.r, c.g, c.b);
  }
  col.needsUpdate = true;
  if (!m.material.vertexColors) { m.material.vertexColors = true; m.material.needsUpdate = true; }
}
function paintModel(id) {
  const m = models.get(id), o = objById(id);
  if (!m || !o) return;
  let c;
  if (hasParts(o)) { partColors(m, o); c = new THREE.Color(0xffffff); }
  else c = new THREE.Color(slotColor(o.slot || 0));
  if (m.userData.out) c.lerp(new THREE.Color(0xe5534b), 0.75);
  m.material.color.copy(c);
  m.material.emissive.set(id === selected ? 0x3a2a10 : 0x000000);
}

function dropToBed(mesh) {
  mesh.updateMatrixWorld(true);
  const box = new THREE.Box3().setFromObject(mesh);
  mesh.position.z -= box.min.z;
  mesh.updateMatrixWorld(true);
}

function writeBack(id) {
  const m = models.get(id), o = objById(id);
  if (!m || !o) return;
  o.position = m.position.toArray().map((v) => +v.toFixed(4));
  o.quaternion = m.quaternion.toArray().map((v) => +v.toFixed(6));
  o.scale = m.scale.toArray().map((v) => +v.toFixed(5));
}

function changed(ids) {
  for (const id of ids) writeBack(id);
  unslice();
  checkBounds();
  updateStatus();
  save();
  requestRender();
}

const save = debounce(async () => {
  if (!project) return;
  const p = project;
  try {
    const res = await api(`projects/${p.id}`, { method: "PUT", json: savePayload(p) });
    if (project && project.id === p.id) {
      for (const o of project.objects) delete o.copy_of;
      project.slices = res.slices || {};
      project.slice = project.slices[curPlate()] || null;
      updateStatus();
    }
    saveThumb();
  } catch (e) { toast(e.message, true); }
}, 600);
function saveNow() { save.flush && project && save.flush(); }
function savePayload(p) {
  return {
    objects: p.objects.map(({ id, position, quaternion, scale, slot, name, copy_of, plate, parts }) => ({ id, position, quaternion, scale, slot, name, copy_of, plate: plate || 0,
      part_slots: parts ? parts.map((pt) => pt.slot || 0) : undefined })),
    settings: p.settings, plates: p.plates || 1, plate: p.plate || 0 };
}

const saveThumb = debounce(async () => {
  if (!project || !project.objects.length) return;
  const blob = await snapshot(256);
  if (blob) api(`projects/${project.id}/thumb`, { method: "POST", body: blob }).catch(() => {});
}, 1500);

function checkBounds() {
  const b = bedBounds();
  let bad = 0;
  for (const [id, m] of models) {
    m.updateMatrixWorld(true);
    const box = new THREE.Box3().setFromObject(m);
    let out = box.min.x < b.x0 - 0.01 || box.max.x > b.x1 + 0.01 || box.min.y < b.y0 - 0.01 || box.max.y > b.y1 + 0.01 || box.max.z > b.h + 0.01;
    const ex = printerInfo?.exclude || [];
    if (!out && ex.length >= 3) {
      const exs = ex.map((p) => p[0]), eys = ex.map((p) => p[1]);
      out = box.max.x > Math.min(...exs) && box.min.x < Math.max(...exs) && box.max.y > Math.min(...eys) && box.min.y < Math.max(...eys);
    }
    if (m.userData.out !== out) { m.userData.out = out; }
    paintModel(id);
    if (out) bad++;
  }
  return bad;
}

function updateStatus() {
  renderPlates();
  const st = $("plateStatus");
  const bad = [...models.values()].filter((m) => m.userData.out).length;
  st.classList.toggle("warn", bad > 0);
  const count = plateObjects().length;
  if (!count) st.textContent = project.objects.length ? "This plate is empty. Add a model with +." : "Add a model to start.";
  else if (bad) st.textContent = `${bad} model${bad === 1 ? " is" : "s are"} off the plate (shown in red).`;
  else if (project.slice) st.textContent = `Sliced · ${fmtTime(project.slice.summary.time)} · ${project.slice.summary.grams} g`;
  else st.textContent = `${count} model${count === 1 ? "" : "s"} on the plate`;
}

// ---- placing and arranging
function footprint(mesh) {
  mesh.updateMatrixWorld(true);
  const box = new THREE.Box3().setFromObject(mesh);
  return { w: box.max.x - box.min.x, d: box.max.y - box.min.y, ox: mesh.position.x - (box.min.x + box.max.x) / 2, oy: mesh.position.y - (box.min.y + box.max.y) / 2 };
}

function placeNew(ids) {
  const b = bedBounds();
  const gap = 6;
  const taken = [];
  for (const [id, m] of models) if (!ids.includes(id) && objById(id)?.position) {
    m.updateMatrixWorld(true);
    taken.push(new THREE.Box3().setFromObject(m));
  }
  const e = excludeBox();
  if (e) taken.push(new THREE.Box3(new THREE.Vector3(e.x0, e.y0, 0), new THREE.Vector3(e.x1, e.y1, 1)));
  const cx = (b.x0 + b.x1) / 2, cy = (b.y0 + b.y1) / 2;
  for (const id of ids) {
    const m = models.get(id);
    if (!m) continue;
    m.position.set(cx, cy, 0);
    dropToBed(m);
    const f = footprint(m);
    let best = null;
    // Search outward from the centre for a free spot.
    for (let r = 0; r < 400 && !best; r += 8) {
      const steps = r === 0 ? 1 : Math.ceil((2 * Math.PI * r) / 8);
      for (let s = 0; s < steps; s++) {
        const a = (s / steps) * Math.PI * 2;
        const x = cx + r * Math.cos(a), y = cy + r * Math.sin(a);
        const box = new THREE.Box3(new THREE.Vector3(x - f.w / 2 - gap / 2, y - f.d / 2 - gap / 2, 0), new THREE.Vector3(x + f.w / 2 + gap / 2, y + f.d / 2 + gap / 2, 1));
        if (box.min.x < b.x0 || box.max.x > b.x1 || box.min.y < b.y0 || box.max.y > b.y1) continue;
        if (taken.some((t) => t.intersectsBox(box))) continue;
        best = [x, y];
        taken.push(box);
        break;
      }
    }
    const [x, y] = best || [cx, cy];
    m.position.x = x + f.ox;
    m.position.y = y + f.oy;
  }
  changed(ids);
}

const ARRANGE_GAP = 8;
function excludeBox() {
  const ex = printerInfo?.exclude || [];
  if (ex.length < 3) return null;
  const xs = ex.map((p) => p[0]), ys = ex.map((p) => p[1]);
  return { x0: Math.min(...xs), x1: Math.max(...xs), y0: Math.min(...ys), y1: Math.max(...ys) };
}
// The bed area for arranging: when a no-print area sits at an edge (the CC2 has one in a
// front corner), leave out the strip along whichever side loses the least.
function arrangeBounds() {
  const b = bedBounds(), e = excludeBox();
  if (!e) return b;
  const opts = [];
  if (e.x1 >= b.x1 - 0.5) opts.push({ ...b, x1: e.x0 });
  if (e.x0 <= b.x0 + 0.5) opts.push({ ...b, x0: e.x1 });
  if (e.y0 <= b.y0 + 0.5) opts.push({ ...b, y0: e.y1 });
  if (e.y1 >= b.y1 - 0.5) opts.push({ ...b, y1: e.y0 });
  const area = (q) => (q.x1 - q.x0) * (q.y1 - q.y0);
  return opts.sort((p, q) => area(q) - area(p))[0] || b;
}
// Shelf packing: rows of models, biggest first. Returns one list of rows per plate needed.
function shelfPack(items, b, gap = ARRANGE_GAP) {
  const maxW = b.x1 - b.x0 - 4, maxD = b.y1 - b.y0 - 4;
  const depth = (rows) => rows.reduce((s, r) => s + r.d, 0) + gap * Math.max(0, rows.length - 1);
  const plates = [];
  let rows = [];
  for (const it of items) {
    const cur = rows[rows.length - 1];
    if (cur && cur.w + gap + it.f.w <= maxW && depth(rows) - cur.d + Math.max(cur.d, it.f.d) <= maxD) {
      cur.items.push(it); cur.w += gap + it.f.w; cur.d = Math.max(cur.d, it.f.d);
    } else if (!cur || depth(rows) + gap + it.f.d <= maxD) {
      rows.push({ items: [it], w: it.f.w, d: it.f.d });
    } else {
      plates.push(rows);
      rows = [{ items: [it], w: it.f.w, d: it.f.d }];
    }
  }
  if (rows.length) plates.push(rows);
  return plates;
}
function layRows(rows, b, gap = ARRANGE_GAP) {
  const total = rows.reduce((s, r) => s + r.d, 0) + gap * (rows.length - 1);
  let y = (b.y0 + b.y1) / 2 - total / 2;
  for (const r of rows) {
    let x = (b.x0 + b.x1) / 2 - r.w / 2;
    for (const it of r.items) {
      it.m.position.x = x + it.f.w / 2 + it.f.ox;
      it.m.position.y = y + r.d / 2 + it.f.oy;
      x += it.f.w + gap;
    }
    y += r.d + gap;
  }
}
const sortBySize = (items) => items.sort((a, c) => c.f.d * c.f.w - a.f.d * a.f.w);
// spill: "ask" (confirm first), true (just do it) or false (keep everything on this plate)
function arrange(spill = "ask") {
  const b = arrangeBounds();
  const items = sortBySize([...models.values()].map((m) => ({ m, f: footprint(m) })));
  let plates = shelfPack(items, b);
  if (plates.length > 1 && spill === "ask")
    spill = confirm(`Not everything fits on this plate. Put the rest on ${plates.length - 1} new plate${plates.length > 2 ? "s" : ""}?`);
  if (plates.length > 1 && !spill) {
    // old behaviour: everything on this plate, overflowing (shown in red)
    plates = [plates.flat()];
    toast("Not everything fits on one plate.", true);
  }
  layRows(plates[0], b);
  const moved = [], firstNew = (project.plates || 1) + 1;
  plates.slice(1).forEach((rows, i) => {
    const k = (project.plates || 1);
    project.plates = k + 1;
    layRows(rows, b);
    for (const r of rows) for (const it of r.items) {
      const id = it.m.userData.id;
      writeBack(id);
      objById(id).plate = k;
      modelGroup.remove(it.m);
      models.delete(id);
      moved.push(id);
    }
    unslice(k);
  });
  if (moved.length) {
    if (selected && !models.has(selected)) select(null);
    const last = project.plates, where = firstNew === last ? `Plate ${last}` : `Plates ${firstNew}–${last}`;
    toast(`${moved.length} model${moved.length === 1 ? "" : "s"} moved to ${where}`, false, 4000);
  }
  changed([...models.keys()]);
}
$("arrangeBtn").addEventListener("click", () => { if (models.size) { arrange(); resetView(); } });

// ---- selection & object panel
function select(id) {
  const prev = selected;
  selected = id;
  if (prev) paintModel(prev);
  if (id) paintModel(id);
  layFlatArmed = false;
  $("layFlatBtn").classList.remove("on");
  $("objectPanel").classList.toggle("hidden", !id);
  $("plateBar").classList.toggle("hidden", !!id);
  if (id) fillPanel();
  else if (mode === "paint") { savePaintSoon.flush(); refreshOverlays(); }
  requestRender();
}
function fillPanel() {
  const o = objById(selected), m = models.get(selected);
  if (!o || !m) return;
  $("objName").value = o.name;
  $("posX").value = m.position.x.toFixed(1);
  $("posY").value = m.position.y.toFixed(1);
  $("scalePct").value = Math.round(m.scale.x * 100);
  m.updateMatrixWorld(true);
  const box = new THREE.Box3().setFromObject(m), s = box.getSize(new THREE.Vector3());
  $("sizeLine").textContent = `Size: ${s.x.toFixed(1)} × ${s.y.toFixed(1)} × ${s.z.toFixed(1)} mm`;
  const slots = $("objSlots");
  slots.innerHTML = "";
  const multi = hasParts(o);
  const setAll = (i) => { o.slot = i; if (o.parts) for (const p of o.parts) p.slot = i; paintModel(o.id); changed([o.id]); fillPanel(); };
  (project.settings.filaments || []).forEach((f, i) => {
    const b = document.createElement("button");
    b.className = "slot-chip" + (!multi && (o.slot || 0) === i ? " on" : "");
    b.innerHTML = `<span class="dot" style="background:${esc(f.color || slotColor(i))}"></span>${i + 1} · ${esc(shortName(f.name))}`;
    b.onclick = () => setAll(i);
    slots.appendChild(b);
  });
  $("slotHint").textContent = multi
    ? `This model has ${o.parts.length} parts. Tap a filament above to print it all in one, or pick per part below.`
    : "Choose which filament prints this model. Add filaments in print settings.";
  const plist = $("objParts");
  plist.classList.toggle("hidden", !multi);
  plist.innerHTML = "";
  if (multi) o.parts.forEach((p, k) => {
    const row = document.createElement("div");
    row.className = "part-row";
    const dup = !p.name || o.parts.filter((q) => q.name === p.name).length > 1;
    row.innerHTML = `<span>${esc(dup ? `Part ${k + 1}` : p.name)}</span>`;
    (project.settings.filaments || []).forEach((f, i) => {
      const b = document.createElement("button");
      b.className = "slot-chip" + ((p.slot || 0) === i ? " on" : "");
      b.title = `Filament ${i + 1}`;
      b.innerHTML = `<span class="dot" style="background:${esc(f.color || slotColor(i))}"></span>`;
      b.onclick = () => { p.slot = i; paintModel(o.id); changed([o.id]); fillPanel(); };
      row.appendChild(b);
    });
    plist.appendChild(row);
  });
  const plates = $("objPlates");
  plates.innerHTML = "";
  const n = project.plates || 1;
  for (let i = 0; i <= Math.min(n, 19); i++) {
    const b = document.createElement("button");
    b.className = "slot-chip" + ((o.plate || 0) === i ? " on" : "");
    b.textContent = i < n ? String(i + 1) : "+ New";
    b.onclick = () => moveToPlate(o.id, i);
    plates.appendChild(b);
  }
  setMode(mode);
}
function setMode(m) {
  const was = mode;
  mode = m;
  if (m === "paint" && selected) enterPaint();
  else if (was === "paint") leavePaint();
  document.querySelectorAll("#modeSeg button").forEach((b) => b.classList.toggle("on", b.dataset.mode === m));
  document.querySelectorAll("#objectPanel .mode-body").forEach((b) => b.classList.toggle("hidden", b.dataset.for !== m));
}
$("modeSeg").addEventListener("click", (e) => { const b = e.target.closest("button"); if (b) setMode(b.dataset.mode); });
$("deselectBtn").addEventListener("click", () => select(null));
$("objName").addEventListener("change", () => { const o = objById(selected); if (o) { o.name = $("objName").value.trim() || o.name; save(); } });
for (const id of ["posX", "posY"]) $(id).addEventListener("change", () => {
  const m = models.get(selected);
  if (!m) return;
  const v = parseFloat($(id).value);
  if (!isNaN(v)) { m.position[id === "posX" ? "x" : "y"] = v; changed([selected]); fillPanel(); }
});
$("centerBtn").addEventListener("click", () => {
  const m = models.get(selected), b = bedBounds();
  if (!m) return;
  const f = footprint(m);
  m.position.x = (b.x0 + b.x1) / 2 + f.ox;
  m.position.y = (b.y0 + b.y1) / 2 + f.oy;
  changed([selected]); fillPanel();
});
document.querySelectorAll("[data-rot]").forEach((b) => b.addEventListener("click", () => {
  const m = models.get(selected);
  if (!m) return;
  const [axis, deg] = b.dataset.rot.split(",");
  const q = new THREE.Quaternion().setFromAxisAngle(new THREE.Vector3(axis === "x" ? 1 : 0, axis === "y" ? 1 : 0, axis === "z" ? 1 : 0), THREE.MathUtils.degToRad(+deg));
  m.quaternion.premultiply(q);
  dropToBed(m);
  changed([selected]); fillPanel();
}));
$("resetRotBtn").addEventListener("click", () => {
  const m = models.get(selected);
  if (!m) return;
  m.quaternion.identity();
  dropToBed(m);
  changed([selected]); fillPanel();
});
$("layFlatBtn").addEventListener("click", () => {
  layFlatArmed = !layFlatArmed;
  $("layFlatBtn").classList.toggle("on", layFlatArmed);
  $("layFlatBtn").textContent = layFlatArmed ? "Tap a face…" : "Lay on face";
});
function setScale(f) {
  const m = models.get(selected);
  if (!m || !(f > 0)) return;
  m.scale.setScalar(Math.max(0.01, Math.min(20, f)));
  dropToBed(m);
  changed([selected]); fillPanel();
}
$("scalePct").addEventListener("change", () => setScale(parseFloat($("scalePct").value) / 100));
document.querySelectorAll("[data-scale]").forEach((b) => b.addEventListener("click", () => {
  const m = models.get(selected);
  if (!m) return;
  setScale(b.dataset.scale === "reset" ? 1 : m.scale.x * parseFloat(b.dataset.scale));
}));
function makeCopy(o) {
  const id = Array.from(crypto.getRandomValues(new Uint8Array(5)), (x) => x.toString(16).padStart(2, "0")).join("");
  const copy = { ...JSON.parse(JSON.stringify(o)), id, copy_of: o.id, name: o.name };
  if (paintData.has(o.id)) {
    const src = paintData.get(o.id), dst = paintOf(id);
    for (const layer of ["supports", "seam"]) for (const [t, n] of src[layer]) dst[layer].set(t, JSON.parse(JSON.stringify(n)));
    dst.loaded = true;
  }
  project.objects.push(copy);
  const src = models.get(o.id);
  const mesh = new THREE.Mesh(hasParts(o) ? src.geometry.clone() : src.geometry, src.material.clone());
  mesh.userData.id = id;
  mesh.position.copy(src.position);
  mesh.quaternion.copy(src.quaternion);
  mesh.scale.copy(src.scale);
  models.set(id, mesh);
  modelGroup.add(mesh);
  return id;
}
$("dupBtn").addEventListener("click", async () => {
  const o = objById(selected);
  if (!o) return;
  await savePaintNow();             // the server copies the saved paint to the copy
  const id = makeCopy(o);
  placeNew([id]);
  select(id);
});
// How many more copies of a model fit on this plate (everything re-arranged)
function copiesThatFit(id) {
  const b = arrangeBounds(), f = footprint(models.get(id));
  const base = [...models.values()].map((m) => ({ m, f: footprint(m) }));
  let n = 0;
  while (n < 300 && shelfPack(sortBySize([...base, ...Array.from({ length: n + 1 }, () => ({ f }))]), b).length === 1) n++;
  return n;
}
$("copiesBtn").addEventListener("click", async () => {
  const o = objById(selected);
  if (!o) return;
  const fit = copiesThatFit(o.id);
  const ans = prompt(`How many more copies of “${o.name}”?\n${fit} more fit on this plate. More than that go on new plates.`, String(Math.max(1, fit)));
  const n = Math.min(300, Math.floor(Number(ans)));
  if (!ans || !(n > 0)) return;
  await savePaintNow();
  select(null);
  for (let i = 0; i < n; i++) makeCopy(o);
  arrange(true);
  resetView();
  if (n > fit) return;
  toast(`Added ${n} cop${n === 1 ? "y" : "ies"}`);
});

// ---- auto orient (OrcaSlicer's own orientation, run on the server)
$("autoOrientBtn").addEventListener("click", async () => {
  const id = selected, m = models.get(id);
  if (!m) return;
  const btn = $("autoOrientBtn");
  btn.disabled = true;
  btn.textContent = "Orienting…";
  try {
    const r = await api(`projects/${project.id}/orient/${id}`, { method: "POST" });
    if (!models.has(id)) return;
    m.updateMatrixWorld(true);
    const before = new THREE.Box3().setFromObject(m).getCenter(new THREE.Vector3());
    m.quaternion.fromArray(r.quaternion);
    dropToBed(m);
    const after = new THREE.Box3().setFromObject(m).getCenter(new THREE.Vector3());
    m.position.x += before.x - after.x;     // keep it where it was on the plate
    m.position.y += before.y - after.y;
    changed([id]);
    if (selected === id) fillPanel();
  } catch (e) { toast(e.message, true); }
  finally { btn.disabled = false; btn.textContent = "Auto orient"; }
});
$("delBtn").addEventListener("click", () => {
  const id = selected;
  if (!id) return;
  project.objects = project.objects.filter((o) => o.id !== id);
  const m = models.get(id);
  modelGroup.remove(m);
  models.delete(id);
  select(null);
  changed([]);
});

// ---- touch / mouse on the plate
const pointers = new Map();
let drag = null;
let tap = null;
const plane = new THREE.Plane(new THREE.Vector3(0, 0, 1), 0);

function hitModel(ev) {
  const r = renderer.domElement.getBoundingClientRect();
  const ndc = new THREE.Vector2(((ev.clientX - r.left) / r.width) * 2 - 1, -((ev.clientY - r.top) / r.height) * 2 + 1);
  raycaster.setFromCamera(ndc, camera);
  return raycaster.intersectObjects([...models.values()], false)[0] || null;
}
function planePoint(ev, z) {
  const r = renderer.domElement.getBoundingClientRect();
  const ndc = new THREE.Vector2(((ev.clientX - r.left) / r.width) * 2 - 1, -((ev.clientY - r.top) / r.height) * 2 + 1);
  raycaster.setFromCamera(ndc, camera);
  plane.constant = -z;
  return raycaster.ray.intersectPlane(plane, new THREE.Vector3());
}

// Capture phase on the parent runs before OrbitControls, so a finger on a model moves the model.
$("viewport").addEventListener("pointerdown", (ev) => {
  pointers.set(ev.pointerId, ev);
  if (view !== "plate") return;
  if (pointers.size > 1) {           // second finger: hand over to view controls
    if (drag) { drag = null; controls.enabled = true; }
    if (stroke) { stroke = null; controls.enabled = true; savePaintSoon(); }
    tap = null;
    return;
  }
  tap = { x: ev.clientX, y: ev.clientY, t: Date.now() };
  const hit = hitModel(ev);
  if (hit && layFlatArmed && hit.object.userData.id === selected) {
    layFlat(hit);
    tap = null;
    ev.stopPropagation();
    return;
  }
  if (hit && ev.button === 0 && mode === "paint" && selected) {
    const id = hit.object.userData.id;
    if (id !== selected) { select(id); tap = null; ev.stopPropagation(); return; }
    stroke = { id, x: ev.clientX, y: ev.clientY };
    controls.enabled = false;
    loadPaint(id).then(() => brushAt(hit.object, hit.point));
    tap = null;
    ev.stopPropagation();
    return;
  }
  if (hit && ev.button === 0) {
    const id = hit.object.userData.id;
    if (id !== selected) select(id);
    const p = planePoint(ev, hit.point.z);   // a finger on a model always moves it
    if (p) {
      drag = { id, z: hit.point.z, off: new THREE.Vector3().subVectors(hit.object.position, p), moved: false };
      controls.enabled = false;
    }
  }
}, { capture: true });

window.addEventListener("pointermove", (ev) => {
  if (pointers.has(ev.pointerId)) pointers.set(ev.pointerId, ev);
  if (stroke && view === "plate") {
    const mesh = models.get(stroke.id);
    const dist = Math.hypot(ev.clientX - stroke.x, ev.clientY - stroke.y);
    const steps = Math.max(1, Math.ceil(dist / 6));        // fill in between fast finger moves
    for (let i = 1; i <= steps; i++) {
      const x = stroke.x + (ev.clientX - stroke.x) * i / steps, y = stroke.y + (ev.clientY - stroke.y) * i / steps;
      const hit = hitModel({ clientX: x, clientY: y });
      if (hit && hit.object === mesh) brushAt(mesh, hit.point);
    }
    stroke.x = ev.clientX; stroke.y = ev.clientY;
    return;
  }
  if (!drag || view !== "plate") return;
  const p = planePoint(ev, drag.z);
  const m = models.get(drag.id);
  if (!p || !m) return;
  m.position.x = p.x + drag.off.x;
  m.position.y = p.y + drag.off.y;
  drag.moved = true;
  m.updateMatrixWorld(true);
  requestRender();
});

window.addEventListener("pointerup", endPointer);
window.addEventListener("pointercancel", endPointer);
function endPointer(ev) {
  pointers.delete(ev.pointerId);
  if (stroke) { stroke = null; controls.enabled = true; savePaintSoon(); supportsForPaint(); }
  if (drag) {
    const d = drag;
    drag = null;
    controls.enabled = true;
    if (d.moved) { changed([d.id]); if (d.id === selected) fillPanel(); }
  }
  if (tap && view === "plate" && ev.target === renderer.domElement) {
    const moved = Math.hypot(ev.clientX - tap.x, ev.clientY - tap.y);
    if (moved < 6 && Date.now() - tap.t < 400 && !hitModel(ev)) select(null);
  }
  tap = null;
}

function layFlat(hit) {
  const m = hit.object;
  const n = hit.face.normal.clone().transformDirection(m.matrixWorld).normalize();
  const q = new THREE.Quaternion().setFromUnitVectors(n, new THREE.Vector3(0, 0, -1));
  m.quaternion.premultiply(q);
  dropToBed(m);
  layFlatArmed = false;
  $("layFlatBtn").classList.remove("on");
  $("layFlatBtn").textContent = "Lay on face";
  changed([m.userData.id]);
  fillPanel();
  toast("Laid flat on that face");
}

// ---------------------------------------------------------------- painting supports and seams
// Paint is kept per model triangle in OrcaSlicer's own format, so the server can hand it to the
// slicer as is. A node is a state (0 nothing, 1 add, 2 block) or, for a triangle split into four
// smaller ones, an array [corner a, corner b, corner c, middle] - the same split OrcaSlicer's
// TriangleSelector makes. Codes are hex strings: "4" add, "8" block, "3" marks a split.
const PAINT_COLORS = { 1: new THREE.Color(0x3b8cff), 2: new THREE.Color(0xe5534b) };
const paintData = new Map();        // object id -> { supports: Map, seam: Map, dirty }
const paintUI = { layer: "supports", state: 1, size: +(localStorage.getItem("slicerStationBrush") || 4) };
let stroke = null;

function encodePaint(node) {
  const nib = [];
  (function ser(n) {
    if (typeof n === "number") { nib.push(n << 2); return; }
    nib.push(3);
    for (let k = 3; k >= 0; k--) ser(n[k]);
  })(node);
  return nib.reverse().map((v) => v.toString(16).toUpperCase()).join("");
}
function decodePaint(code) {
  const nib = [...code].reverse().map((ch) => parseInt(ch, 16));
  let i = 0;
  const read = () => {
    const v = nib[i++];
    if (v === undefined) return 0;
    if (v === 3) { const c3 = read(), c2 = read(), c1 = read(), c0 = read(); return [c0, c1, c2, c3]; }
    if ((v & 3) !== 0) return 0;                  // other kinds of split: not written by this app
    if ((v >> 2) === 3) { i++; return 0; }        // colour states: not used for supports/seams
    return v >> 2;
  };
  return read();
}

function triInfo(geom) {
  if (geom.userData.tri) return geom.userData.tri;
  const p = geom.attributes.position.array, n = p.length / 9;
  const c = new Float32Array(n * 3), r = new Float32Array(n), nm = new Float32Array(n * 3);
  for (let t = 0; t < n; t++) {
    const o = t * 9;
    const cx = (p[o] + p[o + 3] + p[o + 6]) / 3, cy = (p[o + 1] + p[o + 4] + p[o + 7]) / 3, cz = (p[o + 2] + p[o + 5] + p[o + 8]) / 3;
    c[t * 3] = cx; c[t * 3 + 1] = cy; c[t * 3 + 2] = cz;
    let m = 0;
    for (let k = 0; k < 9; k += 3) m = Math.max(m, (p[o + k] - cx) ** 2 + (p[o + k + 1] - cy) ** 2 + (p[o + k + 2] - cz) ** 2);
    r[t] = Math.sqrt(m);
    const ux = p[o + 3] - p[o], uy = p[o + 4] - p[o + 1], uz = p[o + 5] - p[o + 2];
    const vx = p[o + 6] - p[o], vy = p[o + 7] - p[o + 1], vz = p[o + 8] - p[o + 2];
    nm[t * 3] = uy * vz - uz * vy; nm[t * 3 + 1] = uz * vx - ux * vz; nm[t * 3 + 2] = ux * vy - uy * vx;
  }
  return (geom.userData.tri = { c, r, nm, n });
}

const mid = (a, b) => [(a[0] + b[0]) / 2, (a[1] + b[1]) / 2, (a[2] + b[2]) / 2];
function paintNode(node, a, b, c, P, r, state, minR) {
  if (node === state) return node;
  const cx = (a[0] + b[0] + c[0]) / 3, cy = (a[1] + b[1] + c[1]) / 3, cz = (a[2] + b[2] + c[2]) / 3;
  const br = Math.sqrt(Math.max((a[0] - cx) ** 2 + (a[1] - cy) ** 2 + (a[2] - cz) ** 2,
    (b[0] - cx) ** 2 + (b[1] - cy) ** 2 + (b[2] - cz) ** 2, (c[0] - cx) ** 2 + (c[1] - cy) ** 2 + (c[2] - cz) ** 2));
  const d = Math.sqrt((P[0] - cx) ** 2 + (P[1] - cy) ** 2 + (P[2] - cz) ** 2);
  if (d - br > r) return node;                    // brush misses it
  if (d + br <= r) return state;                  // brush covers it
  if (br < minR) return d <= r ? state : node;    // small enough: go by its centre
  const kids = typeof node === "number" ? [node, node, node, node] : node.slice();
  const ab = mid(a, b), bc = mid(b, c), ca = mid(c, a);
  kids[0] = paintNode(kids[0], a, ab, ca, P, r, state, minR);
  kids[1] = paintNode(kids[1], ab, b, bc, P, r, state, minR);
  kids[2] = paintNode(kids[2], bc, c, ca, P, r, state, minR);
  kids[3] = paintNode(kids[3], ab, bc, ca, P, r, state, minR);
  if (typeof kids[0] === "number" && kids.every((k) => k === kids[0])) return kids[0];
  return kids;
}

function paintOf(id) {
  let d = paintData.get(id);
  if (!d) { d = { supports: new Map(), seam: new Map(), loaded: false, dirty: false }; paintData.set(id, d); }
  return d;
}
async function loadPaint(id) {
  const d = paintOf(id), o = objById(id);
  if (d.loaded) return d;
  d.loaded = true;
  if (o && o.painted) {
    try {
      const data = await api(`projects/${project.id}/paint/${id}`);
      for (const layer of ["supports", "seam"])
        for (const [t, code] of Object.entries(data[layer] || {})) {
          const n = decodePaint(code);
          if (n) d[layer].set(+t, n);
        }
    } catch (e) { toast(e.message, true); }
  }
  return d;
}

function brushAt(mesh, worldPoint) {
  const d = paintOf(mesh.userData.id), layer = d[paintUI.layer];
  const P = mesh.worldToLocal(worldPoint.clone()).toArray();
  const s = (Math.abs(mesh.scale.x) + Math.abs(mesh.scale.y) + Math.abs(mesh.scale.z)) / 3 || 1;
  const r = paintUI.size / 2 / s;
  const minR = Math.max(0.3 / s, r / 5);
  const cam = mesh.worldToLocal(camera.position.clone());
  const T = triInfo(mesh.geometry), p = mesh.geometry.attributes.position.array;
  let changedAny = false;
  for (let t = 0; t < T.n; t++) {
    const cx = T.c[t * 3], cy = T.c[t * 3 + 1], cz = T.c[t * 3 + 2];
    const dist = Math.sqrt((P[0] - cx) ** 2 + (P[1] - cy) ** 2 + (P[2] - cz) ** 2);
    if (dist - T.r[t] > r) continue;
    // only the side facing you
    if ((cam.x - cx) * T.nm[t * 3] + (cam.y - cy) * T.nm[t * 3 + 1] + (cam.z - cz) * T.nm[t * 3 + 2] <= 0) continue;
    const o = t * 9;
    const old = layer.get(t) || 0;
    const nn = paintNode(old, [p[o], p[o + 1], p[o + 2]], [p[o + 3], p[o + 4], p[o + 5]], [p[o + 6], p[o + 7], p[o + 8]],
      P, r, paintUI.state, minR);
    if (nn !== old) {
      changedAny = true;
      if (nn === 0) layer.delete(t); else layer.set(t, nn);
    }
  }
  if (changedAny) { d.dirty = true; overlaySoon(mesh); }
}

let overlayQueued = new Set();
function overlaySoon(mesh) {
  if (!overlayQueued.size) requestAnimationFrame(() => { for (const m of overlayQueued) buildOverlay(m); overlayQueued = new Set(); requestRender(); });
  overlayQueued.add(mesh);
}
function buildOverlay(mesh) {
  const d = paintData.get(mesh.userData.id);
  let ov = mesh.userData.overlay;
  if (ov) { mesh.remove(ov); ov.geometry.dispose(); mesh.userData.overlay = null; }
  if (!d || mode !== "paint" || !selected) return;
  const layer = d[paintUI.layer];
  if (!layer.size) return;
  const p = mesh.geometry.attributes.position.array;
  const pos = [], col = [];
  const emit = (n, a, b, c) => {
    if (typeof n === "number") {
      if (!n) return;
      const k = PAINT_COLORS[n];
      pos.push(...a, ...b, ...c);
      for (let i = 0; i < 3; i++) col.push(k.r, k.g, k.b);
      return;
    }
    const ab = mid(a, b), bc = mid(b, c), ca = mid(c, a);
    emit(n[0], a, ab, ca); emit(n[1], ab, b, bc); emit(n[2], bc, c, ca); emit(n[3], ab, bc, ca);
  };
  for (const [t, n] of layer) {
    const o = t * 9;
    emit(n, [p[o], p[o + 1], p[o + 2]], [p[o + 3], p[o + 4], p[o + 5]], [p[o + 6], p[o + 7], p[o + 8]]);
  }
  if (!pos.length) return;
  const g = new THREE.BufferGeometry();
  g.setAttribute("position", new THREE.Float32BufferAttribute(pos, 3));
  g.setAttribute("color", new THREE.Float32BufferAttribute(col, 3));
  g.computeVertexNormals();
  ov = new THREE.Mesh(g, overlayMaterial);
  ov.raycast = () => {};                      // taps go to the model itself
  mesh.add(ov);
  mesh.userData.overlay = ov;
}
const overlayMaterial = new THREE.MeshLambertMaterial({ vertexColors: true, polygonOffset: true,
  polygonOffsetFactor: -2, polygonOffsetUnits: -4 });
function refreshOverlays() { for (const m of models.values()) buildOverlay(m); requestRender(); }

function paintCodes(id) {
  const d = paintData.get(id), out = {};
  for (const layer of ["supports", "seam"]) {
    const m = {};
    for (const [t, n] of d[layer]) m[t] = encodePaint(n);
    if (Object.keys(m).length) out[layer] = m;
  }
  return out;
}
async function savePaint(id) {
  const d = paintData.get(id), o = objById(id);
  if (!d || !d.dirty || !o || !project) return;
  d.dirty = false;
  const body = paintCodes(id);
  try {
    const r = await api(`projects/${project.id}/paint/${id}`, { method: "PUT", json: body });
    o.painted = r.painted;
    unslice(o.plate || 0);
    updateStatus();
  } catch (e) { d.dirty = true; toast(e.message, true); }
}
const savePaintSoon = debounce(() => { for (const id of paintData.keys()) savePaint(id); }, 800);
async function savePaintNow() { for (const id of [...paintData.keys()]) await savePaint(id); }

// Painting "add supports" while supports are off: switch to "Painted" so the blue areas get supports.
function supportsForPaint() {
  if (paintUI.layer !== "supports" || paintUI.state !== 1) return;
  const ov = project.settings.overrides || {};
  const on = ov.supports !== undefined && ov.supports !== null ? ov.supports : printerInfo?.process?.supports;
  if (on) return;
  project.settings.overrides = { ...ov, support_type: "tree(manual)" };
  setOverride("supports", true);
  toast("Supports set to “Painted”: only the blue areas get supports.", false, 4500);
}

function paintHint() {
  const sup = paintUI.layer === "supports";
  $("paintHint").textContent = sup
    ? "Blue: always put supports here. Red: never put supports here. With supports set to “Painted”, only blue areas get supports."
    : "Blue: put the seam (where each layer starts and ends) here. Red: keep the seam away.";
  $("paintHint").textContent += " Paint with one finger; turn the view with two.";
}
function renderPaintUI() {
  $("brushSize").value = paintUI.size;
  $("brushVal").textContent = `${paintUI.size} mm`;
  document.querySelectorAll("#paintLayerSeg button").forEach((b) => b.classList.toggle("on", b.dataset.v === paintUI.layer));
  document.querySelectorAll("#paintToolSeg button").forEach((b) => b.classList.toggle("on", +b.dataset.v === paintUI.state));
  paintHint();
}
async function enterPaint() {
  renderPaintUI();
  if (selected) await loadPaint(selected);
  for (const o of project.objects) if (o.painted) loadPaint(o.id).then(refreshOverlays);
  refreshOverlays();
}
function leavePaint() {
  stroke = null;
  savePaintSoon.flush();
  refreshOverlays();
}
$("paintLayerSeg").addEventListener("click", (e) => { const b = e.target.closest("button"); if (!b) return; paintUI.layer = b.dataset.v; renderPaintUI(); refreshOverlays(); });
$("paintToolSeg").addEventListener("click", (e) => { const b = e.target.closest("button"); if (!b) return; paintUI.state = +b.dataset.v; renderPaintUI(); });
$("brushSize").addEventListener("input", () => {
  paintUI.size = +$("brushSize").value;
  localStorage.setItem("slicerStationBrush", paintUI.size);
  renderPaintUI();
});
$("paintClear").addEventListener("click", () => {
  if (!selected) return;
  const d = paintOf(selected);
  if (!d[paintUI.layer].size) return;
  if (!confirm(`Clear all ${paintUI.layer === "supports" ? "support" : "seam"} paint on this model?`)) return;
  d[paintUI.layer].clear();
  d.dirty = true;
  savePaintSoon();
  refreshOverlays();
});

// ---------------------------------------------------------------- snapshots
let snapRenderer = null;
async function snapshot(size) {
  if (!models.size) return null;
  if (!snapRenderer) {
    snapRenderer = new THREE.WebGLRenderer({ antialias: true, preserveDrawingBuffer: true, alpha: false });
    snapRenderer.setClearColor(0x1a1d20);
  }
  snapRenderer.setPixelRatio(1);
  snapRenderer.setSize(size, size, false);
  const box = new THREE.Box3();
  for (const m of models.values()) { m.updateMatrixWorld(true); box.expandByObject(m); }
  const c = box.getCenter(new THREE.Vector3()), r = Math.max(box.getSize(new THREE.Vector3()).length() / 2, 5);
  const cam = new THREE.PerspectiveCamera(30, 1, 0.5, 5000);
  cam.up.set(0, 0, 1);
  const dir = new THREE.Vector3(0.55, -1, 0.85).normalize();
  cam.position.copy(c).addScaledVector(dir, r / Math.sin(THREE.MathUtils.degToRad(15)) * 1.05);
  cam.lookAt(c);
  const hidden = [bedGroup.visible, previewGroup.visible, modelGroup.visible];
  bedGroup.visible = false; previewGroup.visible = false; modelGroup.visible = true;
  const sel = selected;
  if (sel) { selected = null; paintModel(sel); }
  snapRenderer.render(scene, cam);
  if (sel) { selected = sel; paintModel(sel); }
  [bedGroup.visible, previewGroup.visible, modelGroup.visible] = hidden;
  return await new Promise((res) => snapRenderer.domElement.toBlob(res, "image/png"));
}
const blobToDataURL = (b) => new Promise((res) => { const r = new FileReader(); r.onload = () => res(r.result); r.readAsDataURL(b); });

// ---------------------------------------------------------------- settings
async function loadCatalog() {
  catalog = await api(`catalog?printer=${encodeURIComponent(project.settings.printer)}`);
  $("orcaVersion").textContent = `Profiles from OrcaSlicer ${catalog.version}.`;
}
async function resolvePrinter() {
  try {
    printerInfo = await api("resolve", { method: "POST", json: { ...project.settings, overrides: {} } });
  } catch (e) {
    printerInfo = null;
    toast(e.message, true, 6000);
  }
}
function updateSettingsLine() {
  const s = project.settings;
  const fil = (s.filaments || []).map((f) => shortName(f.name)).join(" + ");
  $("settingsLine").textContent = `${shortName(s.printer).replace(/ nozzle$/, "")} · ${shortName(s.process)} · ${fil}`;
}

function openSettings() {
  renderSettings();
  openSheet("settingsSheet");
}
$("settingsBtn").addEventListener("click", openSettings);
$("projectTitle").addEventListener("click", openSettings);

function renderSettings() {
  const s = project.settings;
  $("printerVal").textContent = s.printer;
  $("processVal").textContent = s.process;
  const list = $("slotList");
  list.innerHTML = "";
  (s.filaments || []).forEach((f, i) => {
    const row = document.createElement("div");
    row.className = "slot";
    row.innerHTML = `<span class="num">${i + 1}</span><input type="color" value="${esc(f.color || SLOT_COLORS[i])}" aria-label="Colour">
      <button class="pick-row"><span class="v">${esc(f.name)}</span><span class="chev">›</span></button>
      ${s.filaments.length > 1 ? `<button class="icon-btn" aria-label="Remove"><svg viewBox="0 0 24 24"><path d="M6 6l12 12M18 6L6 18"/></svg></button>` : ""}`;
    row.querySelector("input").addEventListener("input", (e) => { f.color = e.target.value.toUpperCase(); settingsChanged(false); });
    row.querySelector(".pick-row").addEventListener("click", () => pick("filament", f.name, (name) => { f.name = name; settingsChanged(true); renderSettings(); }));
    const rm = row.querySelector(".icon-btn");
    if (rm) rm.addEventListener("click", () => {
      s.filaments.splice(i, 1);
      const shift = (v) => ((v || 0) >= i && v > 0 ? ((v || 0) === i ? 0 : v - 1) : v || 0);
      for (const o of project.objects) { o.slot = shift(o.slot); if (o.parts) for (const p of o.parts) p.slot = shift(p.slot); }
      settingsChanged(true); renderSettings();
    });
    list.appendChild(row);
  });
  $("addSlotBtn").classList.toggle("hidden", (s.filaments || []).length >= 8);
  renderQuick();
}
$("addSlotBtn").addEventListener("click", () => {
  const s = project.settings;
  const last = s.filaments[s.filaments.length - 1];
  s.filaments.push({ name: last ? last.name : catalog.defaults.filament, color: SLOT_COLORS[s.filaments.length % SLOT_COLORS.length] });
  settingsChanged(true);
  renderSettings();
});
$("printerRow").addEventListener("click", () => pick("printer", project.settings.printer, async (name) => {
  const s = project.settings;
  s.printer = name;
  catalog = await api(`catalog?printer=${encodeURIComponent(name)}`);
  // Start from the printer's own default process and filament, like OrcaSlicer does.
  const procs = catalog.processes.map((p) => p.name);
  const d = catalog.printer_defaults || {};
  s.process = procs.includes(d.process) ? d.process : procs[0] || s.process;
  const fils = catalog.filaments.map((p) => p.name);
  const defFil = (d.filaments || []).find((n) => fils.includes(n)) || fils.find((n) => /PLA/.test(n)) || fils[0];
  for (const f of s.filaments) if (!fils.includes(f.name)) f.name = defFil || f.name;
  s.overrides = {};
  await settingsChanged(true);
  buildBed();
  resetView();
  renderSettings();
}));
$("processRow").addEventListener("click", () => pick("process", project.settings.process, (name) => {
  project.settings.process = name;
  project.settings.overrides = {};
  settingsChanged(true);
  renderSettings();
}));

async function settingsChanged(resolveAgain) {
  project.slice = null;
  project.slices = {};
  updateSettingsLine();
  for (const id of models.keys()) paintModel(id);
  if (selected) fillPanel();
  save();
  updateStatus();
  requestRender();
  if (resolveAgain) {
    await resolvePrinter();
    checkBounds();
    updateStatus();
    renderQuick();
  }
}

function renderQuick() {
  const base = printerInfo?.process || {};
  const ov = project.settings.overrides || (project.settings.overrides = {});
  const val = (k) => (ov[k] !== undefined && ov[k] !== null ? ov[k] : base[k]);
  const lh = +val("layer_height") || 0.2;
  $("lh").value = lh; $("lhVal").textContent = `${lh.toFixed(2)} mm`;
  const inf = +val("infill"); $("infill").value = inf; $("infillVal").textContent = `${inf}%`;
  const w = +val("walls"); $("walls").value = w; $("wallsVal").textContent = w;
  let sup = val("supports") ? (val("support_type") || "tree(auto)") : "off";
  if (sup.includes("(manual)")) sup = "tree(manual)";
  document.querySelectorAll("#supSeg button").forEach((b) => b.classList.toggle("on", b.dataset.v === sup));
  const brim = val("brim");
  document.querySelectorAll("#brimSeg button").forEach((b) => b.classList.toggle("on", b.dataset.v === brim));
}
function setOverride(k, v) {
  project.settings.overrides = project.settings.overrides || {};
  project.settings.overrides[k] = v;
  settingsChanged(false);
  renderQuick();
}
$("lh").addEventListener("input", () => { $("lhVal").textContent = `${(+$("lh").value).toFixed(2)} mm`; });
$("lh").addEventListener("change", () => setOverride("layer_height", +(+$("lh").value).toFixed(2)));
$("infill").addEventListener("input", () => { $("infillVal").textContent = `${$("infill").value}%`; });
$("infill").addEventListener("change", () => setOverride("infill", +$("infill").value));
$("walls").addEventListener("input", () => { $("wallsVal").textContent = $("walls").value; });
$("walls").addEventListener("change", () => setOverride("walls", +$("walls").value));
$("supSeg").addEventListener("click", (e) => {
  const b = e.target.closest("button"); if (!b) return;
  project.settings.overrides = project.settings.overrides || {};
  if (b.dataset.v === "off") setOverride("supports", false);
  else { project.settings.overrides.support_type = b.dataset.v; setOverride("supports", true); }
});
$("brimSeg").addEventListener("click", (e) => { const b = e.target.closest("button"); if (b) setOverride("brim", b.dataset.v); });
$("resetQuick").addEventListener("click", () => { project.settings.overrides = {}; settingsChanged(false); renderQuick(); });

// ---- picker
function pick(kind, current, done) {
  const items = kind === "printer" ? catalog.printers : kind === "process" ? catalog.processes : catalog.filaments;
  $("pickerTitle").textContent = kind === "printer" ? "Printer" : kind === "process" ? "Process" : "Filament";
  $("pickerSearch").value = "";
  const groupOf = (p) => p.user ? "My presets" : kind === "filament" && p.vendor === "OrcaFilamentLibrary"
    ? (p.family ? p.family.split("/")[0] : "Generic") : p.vendor;
  function render() {
    const q = $("pickerSearch").value.trim().toLowerCase().split(/\s+/).filter(Boolean);
    const list = $("pickerList");
    list.innerHTML = "";
    let shown = 0;
    let group = null;
    const sorted = kind === "printer"
      ? [...items].sort((a, b) => (b.user ? 1 : 0) - (a.user ? 1 : 0) || groupOf(a).localeCompare(groupOf(b)) || a.name.localeCompare(b.name, undefined, { numeric: true }))
      : items;
    const frag = document.createDocumentFragment();
    for (const p of sorted) {
      const hay = (p.name + " " + groupOf(p)).toLowerCase();
      if (q.length && !q.every((w) => hay.includes(w))) continue;
      if (kind === "printer" && !q.length && shown > 400) break;
      const g = groupOf(p);
      if (g !== group) {
        group = g;
        const h = document.createElement("div");
        h.className = "group";
        h.textContent = g;
        frag.appendChild(h);
      }
      const b = document.createElement("button");
      b.className = "item" + (p.name === current ? " sel" : "");
      b.textContent = p.name;
      b.onclick = () => { closeSheet("pickerSheet"); done(p.name); };
      frag.appendChild(b);
      shown++;
    }
    list.appendChild(frag);
    if (!shown) list.innerHTML = `<p class="muted">Nothing matches.</p>`;
    if (kind === "printer" && !q.length) {
      const hint = document.createElement("p");
      hint.className = "hint";
      hint.textContent = `${items.length} printers. Type to search, e.g. “Elegoo Carbon”.`;
      list.prepend(hint);
    }
    const sel = list.querySelector(".sel");
    if (sel) sel.scrollIntoView({ block: "center" });
  }
  $("pickerSearch").oninput = render;
  render();
  openSheet("pickerSheet");
}

// ---------------------------------------------------------------- slicing
async function slice() {
  if (!plateObjects().length) return toast("Add a model to this plate first.", true);
  if (checkBounds()) { updateStatus(); return toast("Move the red models onto the plate first.", true); }
  select(null);
  save.flush();
  await savePaintNow();
  await new Promise((r) => setTimeout(r, 50));
  let thumbnail = null;
  try { const b = await snapshot(144); if (b) thumbnail = await blobToDataURL(b); } catch (e) {}
  await waitForSave();
  $("sliceMsg").textContent = "Sending to the slicer…";
  $("sliceTime").textContent = "";
  openSheet("sliceOverlay");
  try {
    await api(`projects/${project.id}/slice`, { method: "POST", json: { thumbnail, plate: curPlate() } });
    await watchSlice(curPlate());
  } catch (e) {
    closeSheet("sliceOverlay");
    toast(e.message, true, 8000);
  }
}
async function waitForSave() {
  // Make sure the server has the latest positions before slicing.
  await api(`projects/${project.id}`, { method: "PUT", json: savePayload(project) });
  for (const o of project.objects) delete o.copy_of;
}
async function watchSlice(plate) {
  openSheet("sliceOverlay");
  const pid = project.id;
  for (;;) {
    const job = await api(`projects/${pid}/slice?plate=${plate}`);
    if (!project || project.id !== pid) return closeSheet("sliceOverlay");
    if (job.state === "done") {
      closeSheet("sliceOverlay");
      project.slices = project.slices || {};
      project.slices[plate] = { summary: job.summary, warnings: job.warnings || [], at: Date.now() };
      if (curPlate() !== plate) await switchPlate(plate);
      project.slice = project.slices[plate];
      updateStatus();
      saveThumb();
      location.hash = `#p/${pid}/preview`;
      if (view === "preview") loadPreview();
      return;
    }
    if (job.state === "error" || job.state === "none") {
      closeSheet("sliceOverlay");
      alert("Slicing didn't work:\n\n" + (job.message || "Unknown problem"));
      return;
    }
    $("sliceMsg").textContent = job.state === "waiting" ? "Waiting for the slicer…" : `${job.message || "Slicing"}…`;
    $("sliceTime").textContent = job.elapsed ? `${Math.round(job.elapsed)} s` : "";
    await new Promise((r) => setTimeout(r, 700));
  }
}
$("sliceBtn").addEventListener("click", slice);
$("sliceBtn2").addEventListener("click", () => { location.hash = `#p/${project.id}`; setTimeout(slice, 100); });

// ---------------------------------------------------------------- views
function setView(v) {
  view = v;
  $("tabPlate").classList.toggle("on", v === "plate");
  $("tabPreview").classList.toggle("on", v === "preview");
  $("plateUI").classList.toggle("hidden", v !== "plate");
  $("previewUI").classList.toggle("hidden", v !== "preview");
  modelGroup.visible = v === "plate";
  previewGroup.visible = v === "preview";
  if (v === "preview") { select(null); loadPreview(); }
  renderPlates();
  requestRender();
}
$("tabPlate").addEventListener("click", () => (location.hash = `#p/${project.id}`));
$("tabPreview").addEventListener("click", () => (location.hash = `#p/${project.id}/preview`));
$("backBtn").addEventListener("click", () => (location.hash = ""));

// ---------------------------------------------------------------- preview
async function loadPreview() {
  const has = !!project.slice;
  $("noSlice").classList.toggle("hidden", has);
  document.querySelector(".preview-panel").classList.toggle("hidden", !has);
  $("legend").classList.toggle("hidden", !has);
  if (!has) { previewGroup.clear(); preview = null; requestRender(); return; }
  if (preview && preview.pid === project.id && preview.plate === curPlate() && preview.at === project.slice.at) return;
  previewGroup.clear();
  showStats();
  try {
    const plate = curPlate();
    const buf = await (await api(`projects/${project.id}/preview?plate=${plate}`, { raw: true })).arrayBuffer();
    if (plate !== curPlate()) return;
    preview = parsePreview(buf);
    preview.pid = project.id;
    preview.plate = plate;
    preview.at = project.slice.at;
    buildPreview();
  } catch (e) {
    toast("Couldn't load the preview: " + e.message, true);
  }
}

function parsePreview(buf) {
  const dv = new DataView(buf);
  if (String.fromCharCode(...new Uint8Array(buf, 0, 4)) !== "SSPV") throw new Error("unknown preview format");
  const n = dv.getUint32(8, true), layers = dv.getUint32(12, true);
  let o = 16;
  const z = new Float32Array(buf.slice(o, o + layers * 4)); o += layers * 4;
  const start = new Uint32Array(buf.slice(o, o + (layers + 1) * 4)); o += (layers + 1) * 4;
  const pos = new Float32Array(buf.slice(o, o + n * 24)); o += n * 24;
  const feat = new Uint8Array(buf.slice(o, o + n)); o += n;
  const tool = new Uint8Array(buf.slice(o, o + n));
  return { n, layers, z, start, pos, feat, tool };
}

function buildPreview() {
  previewGroup.clear();
  const p = preview;
  const geom = new THREE.BufferGeometry();
  geom.setAttribute("position", new THREE.BufferAttribute(p.pos, 3));
  geom.setAttribute("color", new THREE.BufferAttribute(new Float32Array(p.n * 6), 3));
  p.geom = geom;
  p.below = new THREE.LineSegments(geom, new THREE.LineBasicMaterial({ vertexColors: true, color: 0x8a8a8a }));
  p.top = new THREE.LineSegments(geom, new THREE.LineBasicMaterial({ vertexColors: true }));
  p.below.frustumCulled = p.top.frustumCulled = false;
  previewGroup.add(p.below, p.top);
  colorPreview();
  const s = $("layerSlider");
  s.max = Math.max(1, p.layers);
  s.value = p.layers;
  showLayer(p.layers);
}

function colorPreview() {
  const p = preview;
  if (!p) return;
  const col = p.geom.getAttribute("color");
  const arr = col.array;
  const pal = (colorMode === "feature" ? FEATURE_COLORS : (project.settings.filaments || []).map((f, i) => f.color || SLOT_COLORS[i]))
    .map((h) => new THREE.Color(h));
  if (!pal.length) pal.push(new THREE.Color(SLOT_COLORS[0]));
  const used = new Set();
  for (let i = 0; i < p.n; i++) {
    const k = colorMode === "feature" ? p.feat[i] : p.tool[i];
    used.add(k);
    const c = pal[k % pal.length];
    const j = i * 6;
    arr[j] = arr[j + 3] = c.r;
    arr[j + 1] = arr[j + 4] = c.g;
    arr[j + 2] = arr[j + 5] = c.b;
  }
  col.needsUpdate = true;
  const lg = $("legend");
  lg.innerHTML = "";
  [...used].sort((a, b) => a - b).forEach((k) => {
    const d = document.createElement("div");
    const label = colorMode === "feature" ? FEATURES[k] : `${k + 1} · ${shortName((project.settings.filaments[k] || {}).name || "")}`;
    d.innerHTML = `<span class="dot" style="background:#${pal[k % pal.length].getHexString()}"></span>${esc(label)}`;
    lg.appendChild(d);
  });
  requestRender();
}
$("colorMode").addEventListener("click", (e) => {
  const b = e.target.closest("button"); if (!b) return;
  colorMode = b.dataset.cm;
  document.querySelectorAll("#colorMode button").forEach((x) => x.classList.toggle("on", x === b));
  colorPreview();
});

function showLayer(k) {
  const p = preview;
  if (!p || !p.layers) return;
  k = Math.max(1, Math.min(p.layers, k));
  $("layerSlider").value = k;
  const a = p.start[k - 1], b = p.start[k];
  p.below.geometry.setDrawRange(0, a * 2);
  // The top layer draws the same geometry over a narrower range, at full brightness.
  if (!p.topGeom) {
    p.topGeom = new THREE.BufferGeometry();
    p.topGeom.setAttribute("position", p.geom.getAttribute("position"));
    p.topGeom.setAttribute("color", p.geom.getAttribute("color"));
    p.top.geometry = p.topGeom;
  }
  p.topGeom.setDrawRange(a * 2, (b - a) * 2);
  $("layerLabel").textContent = `Layer ${k} of ${p.layers} · ${p.z[k - 1].toFixed(2)} mm`;
  requestRender();
}
$("layerSlider").addEventListener("input", (e) => showLayer(+e.target.value));
$("layerDown").addEventListener("click", () => showLayer(+$("layerSlider").value - 1));
$("layerUp").addEventListener("click", () => showLayer(+$("layerSlider").value + 1));

function showStats() {
  const s = project.slice.summary;
  const fil = (s.filaments || []).map((f) => {
    const i = (f.slot || 1) - 1;
    const meta = project.settings.filaments[i] || {};
    return `<span><span class="dot" style="background:${esc(meta.color || SLOT_COLORS[i])}"></span>${esc(shortName(meta.name || "Filament " + (i + 1)))}: ${f.grams} g</span>`;
  }).join("");
  $("stats").innerHTML = `
    <div class="stat"><div class="k">Print time</div><div class="v">${fmtTime(s.time)}</div></div>
    <div class="stat"><div class="k">Filament</div><div class="v">${s.grams} g</div></div>
    <div class="stat"><div class="k">Length</div><div class="v">${s.meters} m</div></div>
    ${(s.filaments || []).length > 1 ? `<div class="stat wide">${fil}${s.filament_changes ? `<span class="muted">${s.filament_changes} filament changes</span>` : ""}</div>` : ""}`;
  const w = project.slice.warnings || [];
  $("warnings").classList.toggle("hidden", !w.length);
  $("warnings").textContent = w.join(" · ");
}

async function gcodeBlob() {
  const res = await api(`projects/${project.id}/gcode?plate=${curPlate()}`, { raw: true });
  const cd = res.headers.get("Content-Disposition") || "";
  const name = (cd.match(/filename="([^"]+)"/) || [])[1] || "print.gcode";
  return { blob: await res.blob(), name };
}
$("downloadBtn").addEventListener("click", async () => {
  try {
    const { blob, name } = await gcodeBlob();
    const a = document.createElement("a");
    a.href = URL.createObjectURL(blob);
    a.download = name;
    document.body.appendChild(a);
    a.click();
    setTimeout(() => { URL.revokeObjectURL(a.href); a.remove(); }, 2000);
  } catch (e) { toast(e.message, true); }
});
$("savePrintsBtn").addEventListener("click", async () => {
  try { const r = await api(`projects/${project.id}/save-to-prints?plate=${curPlate()}`, { method: "POST" }); toast(`Saved to Prints as ${r.saved}`); }
  catch (e) { toast(e.message, true); }
});
if (navigator.canShare && window.isSecureContext) {
  $("shareBtn").classList.remove("hidden");
  $("shareBtn").addEventListener("click", async () => {
    try {
      const { blob, name } = await gcodeBlob();
      const file = new File([blob], name, { type: "text/plain" });
      if (!navigator.canShare({ files: [file] })) throw new Error("This device can't share files");
      await navigator.share({ files: [file], title: name });
    } catch (e) { if (e.name !== "AbortError") toast(e.message, true); }
  });
}

// ---------------------------------------------------------------- send to printer
let printerCfg = null, printerState = null, statusTimer = null, sendTimer = null;
const sendOpts = { level: "0", plate: "A" };
const trayChoice = {};   // filament index -> "canvas:tray"

function segPick(id, key) {
  $(id).querySelectorAll("button").forEach((b) => {
    b.classList.toggle("on", b.dataset.v === sendOpts[key]);
    b.onclick = () => { sendOpts[key] = b.dataset.v; localStorage.setItem("slicerStationSend", JSON.stringify(sendOpts)); segPick(id, key); };
  });
}
try { Object.assign(sendOpts, JSON.parse(localStorage.getItem("slicerStationSend") || "{}")); } catch (e) {}

$("sendBtn").addEventListener("click", () => {
  if (!project || !project.slice) return toast("Slice the plate first", true);
  if (!/centauri carbon 2/i.test(project.settings.printer || ""))
    return toast("Send to printer works with the Centauri Carbon 2. Pick it in Print settings and slice again.", true, 6000);
  openPrinterSheet(true);
});
$("homePrinter").addEventListener("click", () => openPrinterSheet(false));

async function openPrinterSheet(withSend) {
  $("sendTitle").textContent = withSend ? "Send to printer" : "Printer";
  $("sendOptions").classList.toggle("hidden", !withSend);
  $("prControls").classList.add("hidden");
  $("trayList").dataset.key = "";
  openSheet("sendSheet");
  segPick("levelSeg", "level");
  segPick("plateSeg", "plate");
  $("sendProgress").classList.add("hidden");
  setSendBusy(false);
  try { printerCfg = await api("printer"); } catch (e) { return toast(e.message, true); }
  $("prHost").value = printerCfg.host || "";
  $("prCode").value = "";
  $("prCode").placeholder = printerCfg.has_code ? "Saved (type to change)" : "Leave empty if none";
  showPrinterForm(!printerCfg.host);
  if (printerCfg.host) { refreshPrinter(); startCamera(); }
}
$("prEdit").addEventListener("click", () => showPrinterForm($("prForm").classList.contains("hidden")));
function showPrinterForm(show) {
  $("prForm").classList.toggle("hidden", !show);
  if (!printerCfg || !printerCfg.host) {
    $("prName").textContent = "No printer yet";
    $("prStatus").textContent = "Add its IP address below";
    $("prDot").className = "pdot";
  }
}
$("prSave").addEventListener("click", async () => {
  const body = { host: $("prHost").value.trim() };
  if ($("prCode").value.trim() || !printerCfg.has_code) body.access_code = $("prCode").value.trim();
  try {
    printerCfg = await api("printer", { method: "PUT", json: body });
    showPrinterForm(false);
    refreshPrinter();
    stopCamera(); startCamera();
  } catch (e) { toast(e.message, true); }
});

async function refreshPrinter() {
  clearTimeout(statusTimer);
  if ($("sendSheet").classList.contains("hidden")) return;
  $("prStatus").textContent = printerState ? $("prStatus").textContent : "Connecting…";
  let st;
  try { st = await api("printer/status"); } catch (e) { st = { error: e.message }; }
  if ($("sendSheet").classList.contains("hidden")) return;
  printerState = st;
  if (!st.sending) paintHomePrinter(st);
  const dot = $("prDot");
  if (st.error) {
    $("prControls").classList.add("hidden");
    $("prName").textContent = printerCfg.host;
    $("prStatus").textContent = st.error;
    dot.className = "pdot bad";
  } else {
    $("prName").textContent = st.name || "Printer";
    let text = st.text || "";
    if (st.busy && st.progress != null && st.state === 2) text += ` · ${st.progress}%`;
    if (st.busy && st.remaining) text += ` · ${fmtTime(st.remaining)} left`;
    $("prStatus").textContent = text;
    dot.className = "pdot " + (st.busy ? "busy" : "ok");
    if (!$("sendOptions").classList.contains("hidden")) fillTrays(st.trays || []);
    showControls(st);
  }
  statusTimer = setTimeout(refreshPrinter, 8000);
}

const PAUSED = [2502, 2505];
function showControls(st) {
  const printing = st.state === 2 && ![2077, 2503, 2504].includes(st.sub_state);
  $("prControls").classList.toggle("hidden", !printing);
  const paused = PAUSED.includes(st.sub_state);
  $("pauseBtn").textContent = paused ? "Resume" : "Pause";
  $("pauseBtn").dataset.action = paused ? "resume" : "pause";
}
async function printerControl(action) {
  $("pauseBtn").disabled = $("stopBtn").disabled = true;
  try {
    await api("printer/control", { method: "POST", json: { action } });
    toast({ pause: "Pausing…", resume: "Resuming…", stop: "Stopping the print…" }[action]);
  } catch (e) { toast(e.message, true, 6000); }
  $("pauseBtn").disabled = $("stopBtn").disabled = false;
  setTimeout(refreshPrinter, 1500);
}
$("pauseBtn").addEventListener("click", () => printerControl($("pauseBtn").dataset.action || "pause"));
$("stopBtn").addEventListener("click", () => {
  if (confirm("Stop this print? It can't be continued afterwards.")) printerControl("stop");
});

// camera: one shared stream from the server; it only runs while this sheet is open
let camOn = localStorage.getItem("slicerStationCam") !== "off";
let camRunning = false;
function startCamera() {
  if (!printerCfg || !printerCfg.host || !camOn) { stopCamera(); $("camShow").classList.toggle("hidden", !(printerCfg && printerCfg.host)); return; }
  $("camShow").classList.add("hidden");
  $("camBox").classList.remove("hidden");
  if (camRunning) return;
  camRunning = true;
  $("camMsg").textContent = "Starting the camera…";
  $("camMsg").classList.remove("hidden");
  const img = $("camImg");
  img.onload = () => $("camMsg").classList.add("hidden");
  img.onerror = async () => {
    if (!camRunning) return;
    camRunning = false;
    let msg = "The camera isn't available.";
    try { await api("printer/camera.jpg"); } catch (e) { msg = e.message; }
    $("camMsg").innerHTML = `${esc(msg)}<br><button class="link" id="camRetry">Try again</button>`;
    $("camMsg").classList.remove("hidden");
    $("camRetry").onclick = startCamera;
  };
  img.src = `${API}printer/camera?auth=${encodeURIComponent(auth)}&t=${Date.now()}`;
}
function stopCamera() {
  camRunning = false;
  $("camImg").onerror = null;
  $("camImg").removeAttribute("src");   // closes the stream
  $("camBox").classList.add("hidden");
}
$("camToggle").addEventListener("click", () => { camOn = false; localStorage.setItem("slicerStationCam", "off"); stopCamera(); $("camShow").classList.remove("hidden"); });
$("camShow").addEventListener("click", () => { camOn = true; localStorage.setItem("slicerStationCam", "on"); startCamera(); });
new MutationObserver(() => { if ($("sendSheet").classList.contains("hidden")) stopCamera(); })
  .observe($("sendSheet"), { attributes: true, attributeFilter: ["class"] });

async function homePrinterStatus() {
  try { printerCfg = await api("printer"); } catch (e) { return; }
  $("homePrinter").classList.toggle("hidden", !printerCfg.host);
  if (!printerCfg.host) return;
  $("hpStatus").textContent = "Checking…";
  let st;
  try { st = await api("printer/status"); } catch (e) { st = { error: e.message }; }
  paintHomePrinter(st);
}
function paintHomePrinter(st) {
  if (st.error) {
    $("hpName").textContent = "Printer";
    $("hpStatus").textContent = st.error;
    $("hpDot").className = "pdot bad";
    return;
  }
  $("hpName").textContent = st.name || "Printer";
  let text = st.text || "";
  if (st.state === 2 && st.progress != null) text += ` · ${st.progress}%`;
  if (st.state === 2 && st.remaining) text += ` · ${fmtTime(st.remaining)} left`;
  $("hpStatus").textContent = text;
  $("hpDot").className = "pdot " + (st.busy ? "busy" : "ok");
}

function fillTrays(trays) {
  const fils = project.settings.filaments || [];
  const used = new Set(((project.slice && project.slice.summary.filaments) || []).filter((f) => f.grams > 0).map((f) => f.slot - 1));
  const show = trays.length > 0;
  $("trayBox").classList.toggle("hidden", !show);
  if (!show) return;
  const list = $("trayList");
  if (list.dataset.key === JSON.stringify([trays, fils])) return;   // keep the user's picks while polling
  list.dataset.key = JSON.stringify([trays, fils]);
  list.innerHTML = "";
  fils.forEach((f, i) => {
    if (used.size && !used.has(i)) return;
    const row = document.createElement("div");
    row.className = "tray-row";
    const opts = trays.map((t) => {
      const v = `${t.canvas}:${t.tray}`;
      const label = `Slot ${t.tray + 1}${t.canvas ? ` (unit ${t.canvas + 1})` : ""} · ${[t.brand, t.type || t.name].filter(Boolean).join(" ") || "empty"}`;
      return `<option value="${v}">${esc(label)}</option>`;
    }).join("");
    row.innerHTML = `<span class="sw" style="background:${esc(f.color || "#888")}"></span><span class="lbl">Filament ${i + 1}</span><select>${opts}</select>`;
    const sel = row.querySelector("select");
    sel.dataset.t = i;
    const def = trays[Math.min(i, trays.length - 1)];
    sel.value = trayChoice[i] || `${def.canvas}:${def.tray}`;
    if (!sel.value) sel.value = `${def.canvas}:${def.tray}`;
    trayChoice[i] = sel.value;
    sel.onchange = () => { trayChoice[i] = sel.value; };
    list.appendChild(row);
  });
}

function setSendBusy(busy) {
  $("startPrintBtn").disabled = busy;
  $("uploadOnlyBtn").disabled = busy;
}
async function sendToPrinter(start) {
  if (!printerCfg || !printerCfg.host) { showPrinterForm(true); return toast("Add your printer's IP address first", true); }
  const hasTrays = printerState && !printerState.error && (printerState.trays || []).length;
  const slot_map = hasTrays ? [...$("trayList").querySelectorAll("select")].map((sel) => {
    const [canvas, tray] = sel.value.split(":").map(Number);
    return { t: Number(sel.dataset.t), canvas, tray };
  }) : [];
  setSendBusy(true);
  $("sendProgress").classList.remove("hidden");
  $("sendBar").style.width = "0%";
  $("sendMsg").textContent = "Connecting to the printer…";
  try {
    await api(`projects/${project.id}/print?plate=${curPlate()}`, { method: "POST", json: { start, level: sendOpts.level === "1", plate: sendOpts.plate, slot_map } });
  } catch (e) { setSendBusy(false); $("sendMsg").textContent = e.message; return; }
  watchSend(start);
}
async function watchSend(start) {
  clearTimeout(sendTimer);
  let job;
  try { job = await api(`projects/${project.id}/print`); } catch (e) { sendTimer = setTimeout(() => watchSend(start), 1500); return; }
  if (job.state === "sending") {
    const pct = Math.round((job.fraction || 0) * 100);
    $("sendBar").style.width = (job.stage === "upload" ? pct : job.stage === "start" ? 100 : 2) + "%";
    $("sendMsg").textContent = job.stage === "upload" ? `Uploading… ${pct}%` : job.stage === "start" ? "Starting the print…" : "Connecting to the printer…";
    sendTimer = setTimeout(() => watchSend(start), 700);
    return;
  }
  setSendBusy(false);
  if (job.state === "done") {
    $("sendBar").style.width = "100%";
    $("sendMsg").textContent = start ? `Printing ${job.file}` : `Uploaded ${job.file} to the printer`;
    toast(start ? "Print started" : "Uploaded to the printer");
    refreshPrinter();
  } else if (job.state === "error") {
    $("sendMsg").textContent = job.error;
    toast(job.error, true, 6000);
  }
}
$("startPrintBtn").addEventListener("click", () => sendToPrinter(true));
$("uploadOnlyBtn").addEventListener("click", () => sendToPrinter(false));

// ---------------------------------------------------------------- start
window.addEventListener("pagehide", saveNow);
document.addEventListener("visibilitychange", () => { if (document.hidden) saveNow(); });
route();
