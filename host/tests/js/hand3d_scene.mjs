// Реальные glTF, матрицы three.js и функции Hand3D, без WebGL и браузера.
import vm from 'node:vm';
import fs from 'node:fs/promises';
import path from 'node:path';
import {fileURLToPath} from 'node:url';
import assert from 'node:assert/strict';
const web=path.resolve(path.dirname(fileURLToPath(import.meta.url)), '../../flexglove/web');
const context=vm.createContext({console,performance,URL,TextDecoder,TextEncoder,ArrayBuffer,Uint8Array,
  setTimeout,clearTimeout,window:{dispatchEvent(){}},Event:class {}});
const cache=new Map();
async function mod(filename) {
 filename=path.normalize(filename);
 if(cache.has(filename)) return cache.get(filename);
 let source=await fs.readFile(filename,'utf8');
 if(filename.endsWith('hand3d.js')) source+='\nexport {Hand3D};';
 const m=new vm.SourceTextModule(source,{context,identifier:filename,
  initializeImportMeta(meta){meta.url=new URL('file:///'+filename.replaceAll('\\','/')).href;}});
 cache.set(filename,m);
 await m.link((specifier,parent)=>mod(specifier==='three'?path.join(web,'vendor/three/three.module.min.js'):
  specifier==='flexglove/handpose'?path.join(web,'handpose.js'):
  specifier.startsWith('three/')?path.join(web,'vendor',specifier):path.resolve(path.dirname(parent.identifier),specifier)));
 return m;
}
const entry=await mod(path.join(web,'hand3d.js')); await entry.evaluate();
const {Hand3D}=entry.namespace;
const {independentAngles}=cache.get(path.join(web,'handpose.js')).namespace;
const T=cache.get(path.join(web,'vendor/three/three.module.min.js')).namespace;
const {GLTFLoader}=cache.get(path.join(web,'vendor/three/addons/loaders/GLTFLoader.js')).namespace;
let count=0;
for(const hand of ['right','left']) for(const kind of ['gltf','primitive']) {
 const h=Object.create(Hand3D.prototype);
 Object.assign(h,{hand,scene:new T.Scene(),pivot:new T.Group(),handGroup:new T.Group(),
  material:new T.MeshStandardMaterial(),sensed:new Set(['thumb','index','middle','ring','pinky']),
  _fit(){},_fitLight(){}});
 h.scene.add(h.pivot); h.pivot.add(h.handGroup);
 // Переключение модели при уже повёрнутой кисти и прежнем смещении handGroup.
 h.pivot.quaternion.setFromEuler(new T.Euler(.4,-1.2,.7)); h.handGroup.position.set(-3,2,1);
 let model;
 if(kind==='gltf') {
  const bytes=await fs.readFile(path.join(web,`vendor/models/generic-hand/${hand}.glb`));
  const gltf=await new GLTFLoader().parseAsync(bytes.buffer.slice(bytes.byteOffset,bytes.byteOffset+bytes.byteLength),'');
  model=h._prepareGltf(gltf);
 } else model=h._buildPrimitive();
 h._useModel(model);
 const fixed=h.handGroup.position.clone();
 // Изоляция всех девяти возможных назначений на обеих руках и обеих моделях.
 // glTF хранит кости соседями: восстанавливаем локальное преобразование через inverse(parent)*child.
 const localJoints=f=> {
  h.scene.updateMatrixWorld(true);
  if(kind==='primitive') return model.fingers[f].joints.map(j=>j.matrix.clone());
  const b=model.chains[f].bones, offset=f==='thumb'?0:1;
  return [0,1,2].map(j=> {
   const i=j+offset;
   return i ? b[i-1].matrix.clone().invert().multiply(b[i].matrix) : b[i].matrix.clone();
  });
 };
 const worldTip=f=>kind==='gltf'?model.chains[f].bones.at(-1).getWorldPosition(new T.Vector3()):
   model.fingers[f].meshes.at(-1).getWorldPosition(new T.Vector3());
 const err=(a,b)=>Math.max(...a.elements.map((x,i)=>Math.abs(x-b.elements[i])));
 for(const f of ['thumb','index','middle']) for(const joint of [1,2,3]) {
  const base={1:.2,2:.3,3:.4};
  for(const other of ['thumb','index','middle']) h._poseFinger(other,0,independentAngles(other,base));
  const before=localJoints(f), other=f==='index'?'middle':'index', otherBefore=localJoints(other);
  const tipBefore=worldTip(f), palmBefore=h.handGroup.position.clone();
  h._poseFinger(f,0,independentAngles(f,{...base,[joint]:.8}));
  const after=localJoints(f);
  for(let i=0;i<3;i++) {
   if(i===joint-1) assert.ok(err(before[i],after[i])>.05,`${hand}/${kind}/${f}/${joint}: сустав не изменился`);
   else assert.ok(err(before[i],after[i])<1e-10,`${hand}/${kind}/${f}/${joint}: изменился соседний сустав ${i+1}, ошибка ${err(before[i],after[i])}`);
  }
  localJoints(other).forEach((m,i)=>assert.ok(err(m,otherBefore[i])<1e-10));
  assert.ok(worldTip(f).distanceTo(tipBefore)>.01,`${hand}/${kind}/${f}/${joint}: потомок не переместился`);
  assert.ok(h.handGroup.position.equals(palmBefore));
 }
 for(const bend of [0,.5,1]) for(const axis of ['x','y','z']) for(const angle of [0,.7,1.7,-2.5]) {
  h.pivot.quaternion.setFromAxisAngle(new T.Vector3(axis==='x'?1:0,axis==='y'?1:0,axis==='z'?1:0),angle);
  for(const finger of h.sensed) h._poseFinger(finger,bend);
  h.scene.updateMatrixWorld(true);
  const anchor=kind==='gltf'?model.mesh.skeleton.bones.find(b=>b.name==='wrist').getWorldPosition(new T.Vector3())
   .lerp(model.chains.middle.bones[1].getWorldPosition(new T.Vector3()),.5):h.handGroup.localToWorld(model.anchor.clone());
  assert.ok(anchor.length()<1e-6,`${hand}/${kind}/${bend}/${axis}: ${anchor.toArray()}`);
  assert.ok(h.handGroup.position.equals(fixed));
  if(kind==='gltf') assert.ok(model.mesh.castShadow && model.mesh.receiveShadow);
  if(kind==='gltf') model.mesh.skeleton.update();
  model.root.traverse(o=>{
   if(!o.isMesh) return;
   const v=new T.Vector3();
   for(let i=0;i<o.geometry.attributes.position.count;i++) {
    o.getVertexPosition(i,v).applyMatrix4(o.matrixWorld);
    assert.ok(v.length() <= h.radius + 1e-5, `${hand}/${kind}: вершина вне сферы ${v.length()} > ${h.radius}`);
   }
  });
  count++;
 }
 // Эталон отличается от текущей позы; порядок каналов также отличается от FINGERS.
 const template={context:{hand,channels:[{finger:'ring'},{finger:'thumb'}]},reference:[.73,.28]};
 h.qTarget=new T.Quaternion(); h.qCurrent=new T.Quaternion();
 h.bendTarget={}; h.bendCurrent={}; h.resetView=()=>{};
 h.setHand=value=>assert.equal(value,hand);
 h.ready=Promise.resolve();
 const rendered=[];
 h.renderer={render(){rendered.push({...h.bendCurrent});},domElement:{toDataURL:()=> 'data:image/png;base64,model'}};
 const image=await h.snapshot(template);
 assert.equal(image,'data:image/png;base64,model');
 assert.equal(h.bendCurrent.ring,.73); assert.equal(h.bendCurrent.thumb,.28);
 for(const f of ['index','middle','pinky']) assert.equal(h.bendCurrent[f],.12);
 assert.deepEqual([...h.sensed],['ring','thumb']);
 assert.equal(rendered.length,1);
 assert.ok(h.qCurrent.equals(h.qTarget));
 if(kind==='gltf') {
  assert.equal(model.boneGhost.value[model.boneIndex['index-finger-phalanx-proximal']],1);
  assert.equal(model.boneGhost.value[model.boneIndex['ring-finger-phalanx-proximal']],0);
 }
 assert.equal(h.scene.children.filter(o=>o.isMesh).length,0);
 // Сохранённый суставный эталон берётся из контекста, а не из live-позы или legacy-кривой.
 const saved={context:{pose_version:'joints-v1',hand,channels:[{finger:'index',joint:2},{finger:'thumb',joint:1}]},reference:[.7,.4]};
 await h.snapshot(saved);
 assert.equal(h.angleCurrent.index.proximal,0); assert.equal(h.angleCurrent.index.intermediate,70);
 assert.equal(h.angleCurrent.index.distal,0); assert.equal(h.angleCurrent.thumb.metacarpalAcross,14);
 assert.equal(h.angleCurrent.thumb.metacarpalOppose,0); assert.equal(h.angleCurrent.thumb.proximal,0);
 assert.equal(h.angleCurrent.thumb.distal,0);
}
// Направление главного вида сохраняется; расстояние и проекция принадлежат маленькому окну.
const preview=Object.create(Hand3D.prototype);
Object.assign(preview,{camera:new T.PerspectiveCamera(30,320/240,1,600), radius:10,
 container:{clientWidth:320,clientHeight:240},insets:{top:0,bottom:0}});
preview.controls={target:new T.Vector3(),enabled:true,update(){preview.camera.lookAt(this.target);}};
const source={camera:new T.PerspectiveCamera(),controls:{target:new T.Vector3(2,-1,4)}};
source.camera.position.set(20,30,40);
const original=source.camera.position.clone();
for(const width of [320,180,640]) {
 preview.container.clientWidth=width;
 preview.camera.aspect=width/240;
 preview.syncView(source);
 preview.camera.updateMatrixWorld(true);  // В браузере матрицы обновляет renderer.render().
 assert.ok(preview.camera.position.clone().normalize().distanceTo(original.clone().sub(source.controls.target).normalize())<1e-10);
 assert.ok(Math.abs(preview.camera.position.length()-preview.fitDistance())<1e-10);
 const center=preview.controls.target.clone().project(preview.camera);
 assert.ok(Math.hypot(center.x,center.y)<1e-10);
 assert.ok(source.camera.position.equals(original));
 assert.equal(preview.controls.enabled,false);
}
console.log(JSON.stringify({count}));
