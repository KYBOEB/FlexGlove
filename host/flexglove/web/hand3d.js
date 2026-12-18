/* FlexGlove — 3D-рука на главном экране (этап 4б, решения D-27, D-28).

   Модель: generic-hand из WebXR Input Profiles (MIT, web/vendor/models/generic-hand) — анатомическая рука
   со скелетом по стандарту WebXR (wrist, <палец>-metacarpal / -phalanx-proximal / -intermediate / -distal / -tip).
   Загрузчик GLTFLoader и OrbitControls — из three r170 (web/vendor/three/addons), без CDN. Если модель не загрузилась,
   рисуется запасная рука из примитивов (как в v0.5.0), если нет WebGL — 2D-силуэт (app.js).

   Кости в модели не вложены друг в друга (каждая задана относительно «Armature»), поэтому цепочку пальца строим сами:
   запоминаем позы костей в покое, считаем относительное положение соседних L_i = M_(i−1)⁻¹ · M_i и при сгибе
   собираем P_i = P_(i−1) · L_i · R_i, где R_i — поворот сустава i (handpose.js: сгиб 0..1 → углы с пределами).
   В системе сустава WebXR ось −Z идёт вдоль кости к кончику, +Y — от тыльной стороны, поэтому сгиб к ладони —
   поворот вокруг X на отрицательный угол.

   Системы координат:
   - оси руки (imu.py, D-24): X — к пальцам, Z — от тыльной стороны, Y = Z × X. Модель ставится так, чтобы её
     запястье совпало с этими осями (матрица B: x_руки = −z_зап, y_руки = −x_зап, z_руки = y_зап, масштаб м → см);
   - мир (ядро, D-28): Z — вверх, X — «вперёд» (курс, принятый при обнулении рысканья), Y — влево;
   - сцена three.js: Y — вверх, −Z — в экран, X — вправо. Мир → сцена: X_сц = −Y_мир, Y_сц = Z_мир, Z_сц = −X_мир.
   Камера стоит неподвижно в мире (верх экрана = верх комнаты) и смотрит на руку немного сверху-сбоку, как на свою:
   рука опущена → на экране пальцы вниз; ладонь вверх → ладонь вверх. Мышь вращает только вид (OrbitControls).

   Центр вращения — постоянная точка ладони между запястьем и основанием среднего пальца в позе покоя.
   Сфера кадрирования строится вокруг этой точки один раз при загрузке, независимо от сгиба пальцев.
   Самозатенение сохраняется; пола и контактной тени нет. Камера без инерции смотрит на pivot.

   Плавность: поза догоняет цель с k = 1 − exp(−dt/τ), τ = 50 мс (не зависит от частоты кадров). */
import * as THREE from "three";
import { GLTFLoader } from "three/addons/loaders/GLTFLoader.js";
import { OrbitControls } from "three/addons/controls/OrbitControls.js";
import { FINGERS, NEUTRAL_BEND, jointAngles, independentAngles } from "flexglove/handpose";

const TAU_S = 0.05;
const VERSION = new URL(import.meta.url).search;            // ?v=0.6.0 — та же версия для файлов модели
const MODEL_URL = (hand) => `/static/vendor/models/generic-hand/${hand}.glb${VERSION}`;
const CHAINS = {
  thumb: ["thumb-metacarpal", "thumb-phalanx-proximal", "thumb-phalanx-distal", "thumb-tip"],
  index: ["index-finger-metacarpal", "index-finger-phalanx-proximal", "index-finger-phalanx-intermediate", "index-finger-phalanx-distal", "index-finger-tip"],
  middle: ["middle-finger-metacarpal", "middle-finger-phalanx-proximal", "middle-finger-phalanx-intermediate", "middle-finger-phalanx-distal", "middle-finger-tip"],
  ring: ["ring-finger-metacarpal", "ring-finger-phalanx-proximal", "ring-finger-phalanx-intermediate", "ring-finger-phalanx-distal", "ring-finger-tip"],
  pinky: ["pinky-finger-metacarpal", "pinky-finger-phalanx-proximal", "pinky-finger-phalanx-intermediate", "pinky-finger-phalanx-distal", "pinky-finger-tip"],
};
const rad = THREE.MathUtils.degToRad;
const AX = new THREE.Vector3(1, 0, 0), AY = new THREE.Vector3(0, 1, 0);

// мир (Z вверх, X вперёд, Y влево) → сцена three.js (Y вверх, −Z в экран)
const Q_WORLD_TO_SCENE = new THREE.Quaternion().setFromRotationMatrix(
  new THREE.Matrix4().set(0, -1, 0, 0, 0, 0, 1, 0, -1, 0, 0, 0, 0, 0, 0, 1));
// поза без данных IMU: пальцы вверх, тыльной стороной к зрителю (поворот вокруг Y мира на −90°)
const Q_DEFAULT_WORLD = [Math.SQRT1_2, 0, -Math.SQRT1_2, 0];
// камера «Вида по умолчанию»: правее на VIEW_AZIMUTH и сверху на VIEW_ELEVATION — в стартовой позе демо
// (пальцы вверх, тыльной стороной к зрителю) видны все 5 пальцев и их сгиб к ладони.
const VIEW_AZIMUTH = 25, VIEW_ELEVATION = 18;            // градусы
const FRAME_FILL = 0.78;       // доля высоты видимой части, которую занимает сфера кисти (сама кисть ≈ 0,6–0,7)
const FRAME_FILL_W = 0.9;      // и не больше этой доли ширины
const FOV = 30;
const KEY_DIR = new THREE.Vector3(-35, 40, 28).normalize();   // основной свет: слева-сверху-спереди

function disposeTree(root, keepMaterial = null) {
  const resources = new Set();
  root.traverse(o => {
    if (o.geometry) resources.add(o.geometry);
    if (o.skeleton) resources.add(o.skeleton);
    for (const mat of [o.material].flat().filter(Boolean)) {
      if (mat === keepMaterial) continue;
      for (const value of Object.values(mat)) if (value?.isTexture) resources.add(value);
      resources.add(mat);
    }
  });
  resources.forEach(r => r.dispose());
}

// Только эталон и его собственное соответствие каналов. IMU и текущие настройки не участвуют.
export function templatePose(template) {
  const channels = template.context.channels;
  if (template.context.pose_version === "joints-v1") {
    const joints = {};
    channels.forEach((c, i) => { if (c.joint && c.finger) (joints[c.finger] ||= {})[c.joint] = template.reference[i]; });
    return {hand: template.context.hand, q: null, joints, sensed: new Set(channels.map(c => c.finger))};
  }
  return { hand: template.context.hand, q: null,
    sensed: new Set(channels.map(c => c.finger)),
    bends: Object.fromEntries(channels.map((c, i) => [c.finger, template.reference[i]])) };
}

class Hand3D {
  constructor(container, { animate = true } = {}) {
    this.container = container;
    this.disposed = false;
    this.renderer = new THREE.WebGLRenderer({ antialias: true, alpha: true });   // бросит исключение без WebGL
    this.renderer.setPixelRatio(Math.min(window.devicePixelRatio || 1, 2));
    this.renderer.shadowMap.enabled = true;
    this.renderer.shadowMap.type = THREE.PCFSoftShadowMap;
    this.renderer.outputColorSpace = THREE.SRGBColorSpace;
    this.renderer.toneMapping = THREE.ACESFilmicToneMapping;
    this.renderer.toneMappingExposure = 1.15;          // белый матовый, как на референсе
    container.appendChild(this.renderer.domElement);

    this.scene = new THREE.Scene();
    this.camera = new THREE.PerspectiveCamera(FOV, 1, 1, 600);
    this.controls = new OrbitControls(this.camera, this.renderer.domElement);
    this.controls.enablePan = false;
    this.controls.enableDamping = false;
    this.controls.autoRotate = false;
    this.radius = 10;                          // радиус сферы кисти, см (уточняется по модели)
    this.insets = { top: 0, bottom: 0 };
    this._viewDir(VIEW_AZIMUTH, VIEW_ELEVATION);

    // рассеянный свет слабее, основной (сверху-слева, сбоку) сильнее — у белой руки тени между пальцами и у суставов
    this.scene.add(new THREE.HemisphereLight(0xffffff, 0xaeb3bc, 0.7));
    const key = (this.key = new THREE.DirectionalLight(0xffffff, 3.0));
    key.castShadow = true;                     // только самозатенение руки: пола, который ловит тень, нет
    key.shadow.mapSize.set(2048, 2048);
    key.shadow.radius = 4;
    key.shadow.bias = -0.0005;
    key.shadow.normalBias = 0.03;
    this.scene.add(key, key.target);
    const fill = new THREE.DirectionalLight(0xffffff, 0.45);
    fill.position.set(26, 6, 24);
    this.scene.add(fill);
    const rim = new THREE.DirectionalLight(0xffffff, 0.4);
    rim.position.set(0, 10, -40);
    this.scene.add(rim);
    this._fitLight();

    this.material = new THREE.MeshStandardMaterial({ color: 0xf4f4f2, roughness: 0.86, metalness: 0.0 });

    this.pivot = new THREE.Group();            // оси pivot = оси руки; центр — середина кисти
    this.scene.add(this.pivot);
    this.handGroup = new THREE.Group();        // запястье в начале координат этой группы; центр сферы — в pivot
    this.pivot.add(this.handGroup);

    this.qTarget = new THREE.Quaternion();
    this.qCurrent = new THREE.Quaternion();
    this.bendTarget = Object.fromEntries(FINGERS.map((f) => [f, NEUTRAL_BEND]));
    this.bendCurrent = { ...this.bendTarget };
    this.angleTarget = null;
    this.angleCurrent = Object.fromEntries(FINGERS.map(f => [f, jointAngles(f, NEUTRAL_BEND)]));
    this.sensed = new Set(FINGERS);
    this.hand = null;
    this.model = null;                         // {root, bones, chains, ghost uniforms} или запасная рука
    this._loading = null;
    this._setWorldQuat(Q_DEFAULT_WORLD);
    this.qCurrent.copy(this.qTarget);
    this.setHand("right");

    this._resize();
    this._ro = new ResizeObserver(() => this._resize());
    this._ro.observe(container);
    this._last = performance.now();
    this._loop = this._loop.bind(this);
    if (animate) this._raf = requestAnimationFrame(this._loop);
  }

  // ---------------- модель ----------------
  setHand(hand) {
    hand = hand === "left" ? "left" : "right";
    if (hand === this.hand) return;
    this.hand = hand;
    const token = (this._loading = {});
    this.ready = new Promise(resolve => {
    new GLTFLoader().load(MODEL_URL(hand), (gltf) => {
      if (this.disposed || this._loading !== token) { disposeTree(gltf.scene); resolve(); return; }
      try { this._useModel(this._prepareGltf(gltf)); }
      catch (e) { disposeTree(gltf.scene, this.material); console.warn("Модель руки не подошла, рисую запасную:", e); this._useModel(this._buildPrimitive()); }
      resolve();
    }, undefined, (err) => {
      if (this.disposed || this._loading !== token) { resolve(); return; }
      console.warn("Модель руки не загрузилась, рисую запасную:", err);
      this._useModel(this._buildPrimitive());
      resolve();
    });
    });
  }

  _useModel(model) {
    if (this.model) {
      this.handGroup.remove(this.model.root);
      disposeTree(this.model.root, this.material);
      this.model.ghost?.dispose();
    }
    this.model = model;
    this.handGroup.add(model.root);
    // Центр сферы совпадает с фиксированной точкой ладони; камера — под её размер
    const sphere = model.sphere;
    this.handGroup.position.copy(sphere.center).negate();
    this.radius = sphere.radius;
    this._applyGhost();
    this._fit();
    this._fitLight();
  }

  // сфера по рамке объекта в осях руки (для запасной руки из примитивов)
  _sphereOf(obj, anchor) {
    obj.updateMatrixWorld(true);
    const box = new THREE.Box3().setFromObject(obj);
    const radius = Math.max(...[box.min.x, box.max.x].flatMap((x) =>
      [box.min.y, box.max.y].flatMap((y) => [box.min.z, box.max.z].map((z) =>
        new THREE.Vector3(x, y, z).distanceTo(anchor)))));
    return new THREE.Sphere(anchor.clone(), radius);
  }

  _prepareGltf(gltf) {
    const scene = gltf.scene;
    scene.updateMatrixWorld(true);
    let mesh = null;
    scene.traverse((o) => { if (o.isSkinnedMesh) mesh = o; });
    if (!mesh) throw new Error("в модели нет SkinnedMesh");
    const byName = {};
    for (const b of mesh.skeleton.bones) byName[b.name] = b;
    const wrist = byName.wrist;
    if (!wrist) throw new Error("в модели нет кости wrist");

    // модель → оси руки: запястье в начало координат, x_руки = −z_зап, y_руки = −x_зап, z_руки = y_зап; м → см
    const B = new THREE.Matrix4().set(0, 0, -1, 0, -1, 0, 0, 0, 0, 1, 0, 0, 0, 0, 0, 1);
    const toHand = new THREE.Matrix4().makeScale(100, 100, 100).multiply(B).multiply(wrist.matrixWorld.clone().invert());
    // Снимаем мировые матрицы до reparent: после root.add(scene) getWorldPosition
    // уже применяет toHand. Повторное применение дало бы двойное преобразование.
    const meshToHand = toHand.clone().multiply(mesh.matrixWorld);
    const center = new THREE.Vector3().setFromMatrixPosition(wrist.matrixWorld)
      .lerp(new THREE.Vector3().setFromMatrixPosition(byName["middle-finger-phalanx-proximal"].matrixWorld), 0.5)
      .applyMatrix4(toHand);
    const root = new THREE.Group();
    root.matrixAutoUpdate = false;
    root.matrix.copy(toHand);
    root.add(scene);

    // цепочки пальцев: позы костей в покое (относительно их общего родителя) и относительные переходы
    const chains = {};
    for (const [finger, names] of Object.entries(CHAINS)) {
      const bones = names.map((n) => byName[n]);
      if (bones.some((b) => !b)) throw new Error(`нет костей пальца ${finger}`);
      for (const b of bones) b.updateMatrix();
      const rest = bones.map((b) => b.matrix.clone());
      const rel = rest.map((m, i) => (i === 0 ? m.clone() : rest[i - 1].clone().invert().multiply(m)));
      chains[finger] = { bones, rel };
    }

    // материал: белый матовый; пальцы без сенсора — светлее и полупрозрачные (вес кости → «призрачность»)
    const boneGhost = { value: new Float32Array(64) };
    const boneIndex = Object.fromEntries(mesh.skeleton.bones.map((b, i) => [b.name, i]));
    const mat = this.material.clone();
    mat.onBeforeCompile = (shader) => {
      shader.uniforms.boneGhost = boneGhost;
      shader.vertexShader = shader.vertexShader
        .replace("#include <common>", "#include <common>\nuniform float boneGhost[64];\nvarying float vGhost;")
        .replace("#include <skinning_vertex>", `#include <skinning_vertex>
          vGhost = skinWeight.x * boneGhost[int(skinIndex.x)] + skinWeight.y * boneGhost[int(skinIndex.y)]
                 + skinWeight.z * boneGhost[int(skinIndex.z)] + skinWeight.w * boneGhost[int(skinIndex.w)];`);
      shader.fragmentShader = shader.fragmentShader
        .replace("#include <common>", "#include <common>\nvarying float vGhost;")
        .replace("#include <color_fragment>", `#include <color_fragment>
          diffuseColor.rgb = mix(diffuseColor.rgb, vec3(0.86, 0.90, 0.97), vGhost * 0.7);
          diffuseColor.a *= 1.0 - 0.35 * vGhost;`);
    };
    mat.side = THREE.DoubleSide;              // срез у запястья: изнутри видна поверхность, а не «дыра»
    for (const original of [mesh.material].flat()) original.dispose();
    mesh.material = mat;
    mesh.castShadow = true;
    mesh.receiveShadow = true;
    mesh.frustumCulled = false;               // кости двигаются — исходная рамка модели не годится

    // Сфера в осях руки: центр — фиксированная точка ладони, радиус — до дальней вершины
    // (пальцы в модели прямые — это самая «длинная» поза, при сгибе кисть только помещается в сферу лучше)
    const pos = mesh.geometry.attributes.position, v = new THREE.Vector3();
    const M = meshToHand;
    const pts = [];
    for (let i = 0; i < pos.count; i++) pts.push(v.fromBufferAttribute(pos, i).applyMatrix4(M).clone());
    let r2 = 0;
    for (const p of pts) r2 = Math.max(r2, p.distanceToSquared(center));
    const sphere = new THREE.Sphere(center, Math.sqrt(r2));
    return { root, chains, mesh, boneGhost, boneIndex, sphere, kind: "gltf" };
  }

  _applyGhost() {
    const m = this.model;
    if (!m) return;
    if (m.kind === "gltf") {
      m.boneGhost.value.fill(0);
      let any = false;
      for (const f of FINGERS) {
        if (this.sensed.has(f)) continue;
        any = true;
        // пястная кость — часть ладони, «призрачными» делаем только фаланги
        for (const b of m.chains[f].bones.slice(1)) m.boneGhost.value[m.boneIndex[b.name]] = 1;
      }
      m.mesh.material.transparent = any;
      m.mesh.material.needsUpdate = true;
    } else {
      for (const f of FINGERS) for (const s of m.fingers[f].meshes) s.material = this.sensed.has(f) ? m.material : m.ghost;
    }
  }

  // поза пальца: сгиб 0..1 → углы суставов (handpose.js) → кости
  _poseFinger(finger, bend, angles = null) {
    const m = this.model;
    if (!m) return;
    const a = angles || jointAngles(finger, bend);
    if (m.kind !== "gltf") return m.pose(finger, a);
    const { bones, rel } = m.chains[finger];
    const turns = finger === "thumb"
      ? [new THREE.Quaternion().setFromAxisAngle(AX, -rad(a.metacarpalAcross)).multiply(
          new THREE.Quaternion().setFromAxisAngle(AY, rad(a.metacarpalOppose))),
         new THREE.Quaternion().setFromAxisAngle(AX, -rad(a.proximal)),
         new THREE.Quaternion().setFromAxisAngle(AX, -rad(a.distal)), null]
      : [null, new THREE.Quaternion().setFromAxisAngle(AX, -rad(a.proximal)),
         new THREE.Quaternion().setFromAxisAngle(AX, -rad(a.intermediate)),
         new THREE.Quaternion().setFromAxisAngle(AX, -rad(a.distal)), null];
    const P = new THREE.Matrix4(), R = new THREE.Matrix4();
    for (let i = 0; i < bones.length; i++) {
      if (i === 0) P.copy(rel[0]); else P.multiply(rel[i]);
      if (turns[i]) P.multiply(R.makeRotationFromQuaternion(turns[i]));
      P.decompose(bones[i].position, bones[i].quaternion, bones[i].scale);
      // В суставном профиле сохраняем точное произведение локальных матриц.
      // Повторная сборка из TRS вносила зависимость соседнего сустава от масштаба glTF.
      bones[i].matrixAutoUpdate = !angles;
      if (angles) bones[i].matrix.copy(P);
    }
  }

  // ---------------- запасная рука из примитивов (v0.5.0) ----------------
  _buildPrimitive() {
    const material = this.material;
    const ghost = new THREE.MeshStandardMaterial({ color: 0xdfe5ef, roughness: 0.86, transparent: true, opacity: 0.45 });
    const root = new THREE.Group();
    const mesh = (geo) => { const m = new THREE.Mesh(geo, material); m.castShadow = m.receiveShadow = true; return m; };
    const s = new THREE.Shape();
    const wW = 3.3, wK = 4.0, L = 9.0, r = 2.2;
    s.moveTo(0, -wW + r); s.quadraticCurveTo(0, -wW, r, -wW); s.lineTo(L - r, -wK); s.quadraticCurveTo(L, -wK, L, -wK + r);
    s.lineTo(L, wK - r); s.quadraticCurveTo(L, wK, L - r, wK); s.lineTo(r, wW); s.quadraticCurveTo(0, wW, 0, wW - r); s.lineTo(0, -wW + r);
    const palm = new THREE.ExtrudeGeometry(s, { depth: 1.0, bevelEnabled: true, bevelThickness: 1.0, bevelSize: 0.9, bevelSegments: 8, curveSegments: 16 });
    palm.translate(0, 0, -0.5);
    root.add(mesh(palm));
    const segment = (parent, len, rad_) => {
      const geo = new THREE.CapsuleGeometry(rad_, Math.max(0.01, len - rad_ * 0.9), 6, 16);
      geo.rotateZ(-Math.PI / 2);
      const m = mesh(geo); m.position.x = len / 2; m.scale.z = 0.86; parent.add(m);
      const next = new THREE.Group(); next.position.x = len; parent.add(next);
      return { m, next };
    };
    const SPEC = {
      index: { base: [8.9, 2.9], len: [4.0, 2.4, 1.9], r: 1.04, splay: 4 },
      middle: { base: [9.2, 0.95], len: [4.4, 2.8, 2.0], r: 1.08, splay: 0 },
      ring: { base: [8.9, -0.98], len: [4.1, 2.6, 1.9], r: 1.02, splay: -3 },
      pinky: { base: [8.2, -2.85], len: [3.2, 2.1, 1.7], r: 0.90, splay: -8 },
    };
    const fingers = {};
    for (const [name, sp] of Object.entries(SPEC)) {
      const base = new THREE.Group(); base.position.set(sp.base[0], sp.base[1], 0.15); base.rotation.z = rad(sp.splay); root.add(base);
      const j0 = new THREE.Group(); base.add(j0);
      const a = segment(j0, sp.len[0], sp.r), b = segment(a.next, sp.len[1], sp.r * 0.9), c = segment(b.next, sp.len[2], sp.r * 0.82);
      fingers[name] = { joints: [j0, a.next, b.next], meshes: [a.m, b.m, c.m] };
    }
    const troot = new THREE.Group(); troot.position.set(2.4, 2.9, -0.5); troot.rotation.set(0, rad(22), rad(34), "ZYX"); root.add(troot);
    const cmc = new THREE.Group(); troot.add(cmc);
    const t0 = segment(cmc, 3.4, 1.18), t1 = segment(t0.next, 2.8, 1.06), t2 = segment(t1.next, 2.3, 0.94);
    fingers.thumb = { joints: [cmc, t0.next, t1.next], meshes: [t0.m, t1.m, t2.m] };
    if (this.hand === "left") root.scale.y = -1;
    const pose = (finger, a) => {
      const j = fingers[finger].joints;
      if (finger === "thumb") {
        j[0].rotation.set(0, rad(a.metacarpalOppose), rad(-a.metacarpalAcross));
        j[1].rotation.y = rad(a.proximal); j[2].rotation.y = rad(a.distal);
      } else {
        j[0].rotation.y = rad(a.proximal); j[1].rotation.y = rad(a.intermediate); j[2].rotation.y = rad(a.distal);
      }
    };
    const anchor = new THREE.Vector3(L / 2, 0, 0);
    const sphere = this._sphereOf(root, anchor);
    return { root, fingers, material, ghost, pose, anchor, sphere, kind: "primitive" };
  }

  // ---------------- данные ----------------
  _setWorldQuat(q) {
    const w = new THREE.Quaternion(q[1], q[2], q[3], q[0]).normalize();
    this.qTarget.copy(Q_WORLD_TO_SCENE).multiply(w);
  }

  /** q — ориентация руки в мире [w, x, y, z] (ядро: orientation.q_world) или null — исходная поза «пальцы вверх»;
      bends — {палец: 0..1}; sensed — множество пальцев с сенсором; hand — "right" | "left". */
  setTarget({ q, bends, joints, sensed, hand, immediate = false, preserveRest = false }) {
    this.immediate = immediate;
    if (hand) this.setHand(hand);
    this._setWorldQuat(q || Q_DEFAULT_WORLD);
    if (sensed) {
      const changed = sensed.size !== this.sensed.size || [...sensed].some((f) => !this.sensed.has(f));
      this.sensed = new Set(sensed);
      if (changed) this._applyGhost();
    }
    for (const f of FINGERS) this.bendTarget[f] = this.sensed.has(f) ? Math.min(1, Math.max(0, bends?.[f] ?? 0)) : NEUTRAL_BEND;
    this.angleTarget = joints ? Object.fromEntries(FINGERS.map(f => [f, independentAngles(f, joints[f], preserveRest)])) : null;
  }

  /** «Вид по умолчанию»: камера сверху-сбоку на расстоянии кадрирования (вращение мышью сбрасывается). */
  resetView() {
    this._viewDir(VIEW_AZIMUTH, VIEW_ELEVATION);
    this._fit();
  }

  /** Отступы сверху и снизу (px), которые закрыты подписями и полосой демо: рука центрируется в остальной части. */
  setInsets({ top = 0, bottom = 0 } = {}) {
    if (top === this.insets.top && bottom === this.insets.bottom) return;
    this.insets = { top, bottom };
    this._resize();
  }

  _viewDir(azimuthDeg, elevationDeg) {
    const az = rad(azimuthDeg), el = rad(elevationDeg);
    this.controls.target.set(0, 0, 0);
    this.camera.position.set(Math.sin(az) * Math.cos(el), Math.sin(el), Math.cos(az) * Math.cos(el));
  }

  /** Расстояние камеры, при котором сфера кисти занимает FRAME_FILL высоты видимой части (и влезает по ширине). */
  fitDistance() {
    const w = this.container.clientWidth || 1, h = this.container.clientHeight || 1;
    const hs = Math.max(80, h - this.insets.top - this.insets.bottom);
    const tanV = Math.tan(rad(FOV / 2)), tanH = tanV * (w / h);
    // экран по высоте при расстоянии d вмещает 2·d·tgV; видимой части нужна доля FRAME_FILL·hs/h
    return Math.max(this.radius / (FRAME_FILL * (hs / h) * tanV), this.radius / (FRAME_FILL_W * tanH));
  }

  // направление взгляда сохраняется (повёрнутый мышью вид не сбрасывается), меняется только расстояние
  _fit() {
    const d = this.fitDistance();
    const dir = this.camera.position.clone().sub(this.controls.target);
    if (dir.lengthSq() < 1e-9) dir.set(0, 0, 1);
    this.camera.position.copy(this.controls.target).addScaledVector(dir.normalize(), d);
    this.controls.minDistance = d * 0.55;
    this.controls.maxDistance = d * 2.5;
    this.camera.near = Math.max(0.5, d - this.radius * 3);
    this.camera.far = d + this.radius * 6;
    this.camera.updateProjectionMatrix();
    this.controls.update();
  }

  /** Живой предпросмотр: направление общего вида, собственное кадрирование вокруг ладони. */
  syncView(source) {
    this.controls.enabled = false;
    this.controls.target.set(0, 0, 0);
    this.camera.up.copy(source.camera.up);
    this.camera.position.copy(source.camera.position).sub(source.controls.target);
    this._fit();
  }

  // теневая камера основного света — вплотную вокруг сферы кисти (чётче самозатенение, без обрезанных краёв)
  _fitLight() {
    const r = this.radius + 1.5, k = this.key;
    k.position.copy(KEY_DIR).multiplyScalar(r * 4);
    k.target.position.set(0, 0, 0);
    Object.assign(k.shadow.camera, { left: -r, right: r, top: r, bottom: -r, near: r, far: r * 7 });
    k.shadow.camera.updateProjectionMatrix();
  }

  _resize() {
    const w = this.container.clientWidth || 1, h = this.container.clientHeight || 1;
    this._viewportWidth = w; this._viewportHeight = h;
    this.renderer.setSize(w, h, false);
    this.camera.aspect = w / h;
    // центр кадра — середина видимой части: окно проекции сдвигается на половину разницы отступов
    const dy = (this.insets.bottom - this.insets.top) / 2;
    this.camera.setViewOffset(w, h, 0, dy, w, h);
    this._fit();
  }

  _loop(now) {
    if (this.disposed) return;
    this._raf = requestAnimationFrame(this._loop);
    const dt = Math.min(0.1, Math.max(0, (now - this._last) / 1000));
    this._last = now;
    if (document.hidden) return;
    const k = this.immediate ? 1 : 1 - Math.exp(-dt / TAU_S);
    this.qCurrent.slerp(this.qTarget, k);
    this.pivot.quaternion.copy(this.qCurrent);
    for (const f of FINGERS) {
      this.bendCurrent[f] += (this.bendTarget[f] - this.bendCurrent[f]) * k;
      const target = this.angleTarget?.[f] || jointAngles(f, this.bendCurrent[f]);
      for (const key of Object.keys(target)) this.angleCurrent[f][key] += (target[key] - this.angleCurrent[f][key]) * k;
      this._poseFinger(f, this.bendCurrent[f], this.angleTarget ? this.angleCurrent[f] : null);
    }
    if (this.mirror && this.mirror.hand === this.hand) {
      this.qCurrent.copy(this.mirror.qCurrent);
      this.pivot.quaternion.copy(this.qCurrent);
      for (const f of FINGERS) {
        this.angleCurrent[f] = {...this.mirror.angleCurrent[f]};
        this._poseFinger(f, this.bendCurrent[f] = this.mirror.bendCurrent[f], this.mirror.angleTarget ? this.angleCurrent[f] : null);
      }
      this.syncView(this.mirror);
    }
    this.controls.update();
    if (this.container.offsetParent) {
      // ResizeObserver может прийти после первого кадра показанной вкладки.
      // Камера и буфер должны соответствовать текущему размеру уже в этом кадре.
      if (this._viewportWidth !== this.container.clientWidth || this._viewportHeight !== this.container.clientHeight) this._resize();
      this.renderer.render(this.scene, this.camera);
    }
  }

  /** Без интерполяции: снимок должен совпадать с медианой сохранённого эталона. */
  async snapshot(template) {
    this.angleCurrent ||= {};
    this.setTarget(templatePose(template));
    await this.ready;
    if (this.disposed) return null;
    this.qCurrent.copy(this.qTarget);
    this.pivot.quaternion.copy(this.qCurrent);
    for (const f of FINGERS) {
      const angles = this.angleTarget?.[f];
      this.angleCurrent[f] = {...(angles || jointAngles(f, this.bendTarget[f]))};
      this._poseFinger(f, this.bendCurrent[f] = this.bendTarget[f], angles);
    }
    this.resetView();
    this.renderer.render(this.scene, this.camera);
    return this.renderer.domElement.toDataURL("image/png");
  }

  dispose() {
    if (this.disposed) return;
    this.disposed = true;
    cancelAnimationFrame(this._raf);
    this._ro.disconnect();
    this.controls.dispose();
    disposeTree(this.scene, this.material);
    this.model?.ghost?.dispose();
    this.material.dispose();
    this.key.shadow.dispose();
    this.renderer.dispose();
    this.renderer.forceContextLoss();
    this.renderer.domElement.remove();
  }
}

function webglAvailable() {
  try {
    const c = document.createElement("canvas");
    const gl = window.WebGLRenderingContext && (c.getContext("webgl2") || c.getContext("webgl"));
    gl?.getExtension("WEBGL_lose_context")?.loseContext();
    return !!gl;
  } catch (e) {
    return false;
  }
}

window.FlexHand3D = {
  create(container, options) {
    if (!webglAvailable()) return null;
    try { return new Hand3D(container, options); } catch (e) { console.warn("3D-рука недоступна:", e); return null; }
  },
  templatePose,
};
window.dispatchEvent(new Event("hand3d-ready"));
