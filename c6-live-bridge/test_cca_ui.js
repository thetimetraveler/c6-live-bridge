#!/usr/bin/env node
import assert from 'node:assert/strict';
import fs from 'node:fs';
import vm from 'node:vm';
import path from 'node:path';
import {fileURLToPath} from 'node:url';

// The CCA panel is exercised without a browser, using the app's fake-DOM pattern.
class Element {
  constructor(tag = 'div') {
    this.tag = tag; this.children = []; this.listeners = {}; this._value = ''; this.textContent = '';
    this.hidden = false; this.disabled = false; this.className = ''; this.files = []; this.style = {};
  }
  get value() { return this._value; }
  set value(v) { this._value = String(v); }
  append(...nodes) { this.children.push(...nodes); if (this.tag === 'select' && !this._value) this._value = this.firstOption()?.value || ''; }
  replaceChildren(...nodes) { this.children = []; if (this.tag === 'select') this._value = ''; this.append(...nodes); }
  firstOption() { for (const child of this.children) { if (child.tag === 'option') return child; const nested = child.firstOption?.(); if (nested) return nested; } return null; }
  addEventListener(type, fn) { (this.listeners[type] ||= []).push(fn); }
  setAttribute(k, v) { (this.attrs ||= {})[k] = String(v); }
  getAttribute(k) { return this.attrs?.[k] ?? null; }
  dispatch(type) { for (const fn of this.listeners[type] || []) fn({target:this}); return this['on'+type]?.({target:this,preventDefault(){}}); }
  click() { return this.dispatch('click'); }
}
const elements = new Map();
const document = {
  getElementById(id) { if (!elements.has(id)) elements.set(id, new Element()); return elements.get(id); },
  createElement(tag) { return new Element(tag); },
};
const get = id => document.getElementById('cca-' + id);
const source = fs.readFileSync(path.join(path.dirname(fileURLToPath(import.meta.url)),'cca.js'),'utf8');
const html = fs.readFileSync(path.join(path.dirname(fileURLToPath(import.meta.url)),'index.html'),'utf8');
assert.match(html, /id="dev-cca"/); // CCA radio card on Devices
assert.match(html, /CCX listener firmware/);
assert.match(html, /CCA node firmware/);
assert.match(html, /Lutron end-device firmware over CCA/);
assert.match(html, /<script src="cca\.js"><\/script>/);
assert.ok(html.indexOf('src="cca-decoder.js"') < html.indexOf('src="cca.js"'),'decoder loads before CCA UI');
assert.match(fs.readFileSync(new URL('./Dockerfile',import.meta.url),'utf8'),/^COPY .*cca-decoder\.js/m);
assert.doesNotMatch(source, /EventSource/);
const fields = [
  {name:'device_id',label:'Device ID',type:'uint32',min:0,max:4294967295,required:true},
  {name:'level_pct',label:'Level',type:'integer',min:0,max:100,default:50,required:true},
  {name:'direction',label:'Direction',type:'enum',min:0,max:1,default:1,options:[{value:0,label:'Down'},{value:1,label:'Up'}]},
];
const cmds = [
  {name:'bridge_level',title:'Set level',group:'lighting',fields},
  {name:'unpair',title:'Unpair',group:'pairing',fields:[fields[0]]},
  {name:'raw',title:'Raw',group:'configuration',fields:[{name:'raw_payload',label:'Frame',type:'hex',min:1,max:53,required:true}]},
  {name:'ota_full_tx',title:'Full OTA',group:'ota',fields:[fields[0]]},
  {name:'ota_digest',title:'Digest',group:'ota',fields:[]},
  ...Array.from({length:29},(_,i)=>({name:'native_'+i,title:'Command '+i,group:i%2?'configuration':'lighting',fields:[]})),
];
const caps = {schema_version:1,commands:cmds,max_raw_bytes:53,max_body_bytes:112640,ota_digest:true,native_encoder:false};
const initialConfig = {expected_mac:'10:bd:a3:b1:5b:1c',targets:[{id:'office',name:'Office',device_id:0x1234,target_id:5,subnet:7}],presets:[]};
const status = {supported:true,status_age_s:1,status:{ready:true,configuration:'ready',i2c:{online:true,status_age_ms:1000},c6:{mac:'10:bd:a3:b1:5b:1c',boot_id:4,radio_present:true,native_encoder:false,rx_packets:8,tx_packets:3}},ota:{state:'idle',upload:null}};
const requests = [], confirmations = [];
let confirmResult = true, failCommand = false, failNode = false, nodeAfterPost = null, clipboard = '', download = null, nextRequest = 42;
const state = {caps, config:initialConfig, status, events:{schema_version:1,boot_id:55,cursor:0,events:[],stream:{state:'online'}}};
const context = {
  document, console, Date, Math, Number, String, Object, Array, Set, Map, JSON, Promise, Error,
  setInterval(){},
  navigator:{clipboard:{async writeText(v){clipboard=v;}}},
  Blob:class { constructor(parts, opts){this.parts=parts;this.type=opts.type;} },
  URL:{createObjectURL(blob){download=blob;return 'blob:test';},revokeObjectURL(){}},
  async confirmSheet(title, body, ok) { confirmations.push({title,body,ok}); return confirmResult; },
  async req(route, opts) {
    requests.push({route,opts});
    if (route === 'cca/capabilities') return state.caps;
    if (route === 'cca/config' && !opts) return state.config;
    if (route === 'cca/config' && opts?.method === 'PUT') { state.config = JSON.parse(opts.body); return state.config; }
    if (route === 'cca/status') return state.status;
    if (route.startsWith('cca/events?')) return state.events;
    if (route === 'cca/command') { if (failCommand) throw Error('connection lost'); return {accepted:true,request_id:nextRequest++}; }
    if (route === 'cca/node-update') { if (nodeAfterPost) state.status = nodeAfterPost; if (failNode) throw Error('connection lost'); return {accepted:true}; }
    if (route === 'cca/state') return {accepted:true,revision:8};
    if (route.startsWith('cca/ota/file?')) return {state:'ready',upload:{size:3,sha256:'abcd'},expected:3,staged:0};
    if (route === 'cca/ota/action') return {state:'staging',upload:{size:3,sha256:'abcd'},expected:3,staged:0};
    throw Error('unexpected route '+route);
  },
};
vm.createContext(context);
vm.runInContext(fs.readFileSync(new URL('./cca-decoder.js',import.meta.url),'utf8'),context);
vm.runInContext(source,context);
const ui = context.CCAUI, t = ui._test;
const plain = v => JSON.parse(JSON.stringify(v));
const count = route => requests.filter(r => r.route === route).length;
const tick = () => new Promise(resolve => setTimeout(resolve,0));
const walk = n => [n,...n.children.flatMap(walk)];
const text = n => walk(n).map(x => x.textContent).join(' ');

assert.equal(t.parseInteger('0xDEADBEEF'), 0xdeadbeef);
assert.equal(t.parseInteger('00042'), 42);
for (const invalid of ['-1','0x','1foo','1.2','0x123z','4294967296','']) assert.throws(()=>t.parseInteger(invalid));
assert.equal(t.asHex(4660),'0x1234');
assert.equal(t.parseField({name:'raw_payload',label:'Frame',type:'hex',min:1,max:3},'aa bb'),'AABB');
assert.throws(()=>t.parseField({name:'raw_payload',label:'Frame',type:'hex',min:1,max:3},'ABC'));

await ui.show();
assert.equal(requests.filter(r => r.opts?.method && r.opts.method !== 'GET').length,0,'opening reads cache only');
assert.equal(walk(get('command-select')).filter(n=>n.tag==='option').length,34,'all metadata commands are exposed');
assert.equal(get('status-pill').textContent,'Ready');
assert.match(get('node-note').textContent,/one-time USB bootstrap/,'old firmware remains usable and shows the bootstrap requirement');
assert.match(text(get('status-facts')),/Matches expected MAC/);
t.setStatus({...status,status_age_s:30}); assert.equal(get('status-pill').textContent,'Unavailable or stale');
t.setStatus({...status,status:{...status.status,latest_operation:{cmd:'ota_full_tx',request_id:19,stage:'running',current:3,total:8,reason:'none'}}});
assert.match(text(get('status-facts')),/ota_full_tx · running · request 19/); t.setStatus(status);
get('target-select').value = 'office'; get('target-select').dispatch('change');
assert.deepEqual(plain(t.commandFromForm()),{cmd:'bridge_level',device_id:4660,level_pct:50,direction:1});
assert.match(get('command-preview').textContent,/"device_id": 4660/);
const fieldInputs = walk(get('command-fields')).filter(n=>n.tag==='input' || n.tag==='select');
fieldInputs[0].value='0xabcdef'; fieldInputs[0].dispatch('input');
fieldInputs[1].value='101'; fieldInputs[1].dispatch('input');
assert.equal(get('command-send').disabled,true);
fieldInputs[1].value='20'; fieldInputs[1].dispatch('input');
assert.deepEqual(plain(t.commandFromForm()),{cmd:'bridge_level',device_id:0xabcdef,level_pct:20,direction:1});
assert.equal(get('command-send').disabled,false);
get('save-preset').click();
assert.match(get('config-note').textContent,/Save settings/);
await get('config-save').click();
const saved = requests.findLast(r=>r.route==='cca/config' && r.opts?.method==='PUT');
assert.equal(JSON.parse(saved.opts.body).presets[0].command.device_id,0xabcdef);
assert.equal(JSON.parse(saved.opts.body).targets[0].subnet,7);

// Routine commands send once; event stages must match both request and node boot.
let before = confirmations.length;
t.eventView({boot_id:55,cursor:1,events:[{id:1,kind:'cca.command',node_boot_id:4,request_id:42,stage:'sequence_finished'}],stream:{state:'online'}});
await t.sendCommand({cmd:'bridge_level',device_id:4660,level_pct:20});
assert.equal(confirmations.length,before);
assert.equal(count('cca/command'),1);
assert.match(get('command-note').textContent,/Gateway accepted/,'old same-ID events do not complete a new request');
t.eventView({boot_id:55,cursor:2,events:[{id:2,kind:'cca.command',node_boot_id:5,request_id:42,stage:'sequence_finished'}],stream:{state:'online'}});
assert.match(get('command-note').textContent,/Gateway accepted/,'other boot must not complete this request');
t.eventView({boot_id:55,cursor:3,events:[{id:3,kind:'cca.command',node_boot_id:4,request_id:42,stage:'running'}],stream:{state:'online'}});
assert.match(get('command-note').textContent,/Running locally/);
t.eventView({boot_id:55,cursor:4,events:[{id:4,kind:'cca.command',node_boot_id:4,request_id:42,stage:'sequence_finished'}],stream:{state:'online'}});
assert.match(get('command-note').textContent,/Local sequence finished/);
assert.match(get('command-note').textContent,/does not confirm Lutron/);
t.eventView({boot_id:55,cursor:5,events:[{id:5,kind:'cca.command',node_boot_id:4,request_id:42,stage:'running'}],stream:{state:'online'}});
assert.match(get('command-note').textContent,/Local sequence finished/,'late cached stages must not undo a terminal result');
confirmResult=false; before=count('cca/command');
await t.sendCommand({cmd:'unpair',device_id:4660});
await t.sendCommand({cmd:'ota_full_tx',device_id:4660});
assert.equal(count('cca/command'),before); assert.equal(confirmations.length,2);
confirmResult=true; failCommand=true;
await t.sendCommand({cmd:'bridge_level',device_id:4660,level_pct:20});
assert.equal(count('cca/command'),before+1); assert.match(get('command-note').textContent,/will not be resent automatically/);
failCommand=false;

// A restarted stream clears its independent history and labels loss and unknown outcome.
await t.sendCommand({cmd:'bridge_level',device_id:4660,level_pct:20});
t.eventView({boot_id:56,cursor:601,lost:9,events:Array.from({length:600},(_,i)=>({id:i+1,kind:'cca.rx',raw_hex:i===599?'<img onerror=bad>':'ff'})),stream:{state:'online',missed:3}});
assert.equal(t.state().rows.length,500); assert.equal(t.state().cursor,601);
assert.match(get('events-note').textContent,/9 events missing/); assert.match(get('events-note').textContent,/3 stream events missed/);
assert.match(get('command-note').textContent,/unknown/);
assert.match(text(get('events')),/<img onerror=bad>/,'untrusted raw content remains plain text');
t.eventView({boot_id:56,after:601,cursor:601,lost:0,events:[],stream:{state:'online',missed:3}});
assert.match(get('events-note').textContent,/9 events missing/,'browser gaps remain visible on later polls');
get('events-download').click();
assert.equal(JSON.parse(download.parts[0]).events.length,500);
t.eventView({boot_id:56,after:0,cursor:2,lost:0,events:[{id:2,kind:'cca.tx',crc_valid:null}],stream:{state:'online'}});
assert.equal(t.state().cursor,2); assert.equal(t.state().rows.length,1,'same-boot cursor rewind resets the browser baseline');
assert.doesNotMatch(text(get('events')),/CRC invalid/,'unknown CRC is not a failure');
{ const viewed = get('events').children[0]; viewed.open = true; viewed.dispatch('toggle');
  t.eventView({boot_id:56,cursor:3,events:[{id:3,kind:'cca.rx',raw_hex:'aa'}],stream:{state:'online'}});
  const [fresh, kept] = get('events').children;
  assert.equal(kept.open, true, 'a newly arrived packet must not collapse the packet being viewed');
  assert.ok(!fresh.open, 'new packets arrive collapsed');
  kept.open = false; kept.dispatch('toggle');
  t.eventView({boot_id:56,cursor:4,events:[{id:4,kind:'cca.rx',raw_hex:'bb'}],stream:{state:'online'}});
  assert.ok(get('events').children.every(d => !d.open), 'a collapsed packet stays collapsed');
  t.eventView({boot_id:57,cursor:1,events:[{id:2,kind:'cca.tx'}],stream:{state:'online'}});
  assert.ok(!get('events').children[0].open, 'a new boot forgets expanded rows'); }

// Incoming packet names come from the RF decoder, not the outbound command placeholder.
const sensor = {id:3,kind:'cca.rx',cmd:'unknown',request_id:0,crc_valid:true,raw_hex:'8800deadbeef210e0400022600deadbeef004707ff020000'};
const packetConfig = t.config();
const packetTarget = get('target-select').value;
t.setConfig({...packetConfig,targets:[{id:'sensor',name:'Test sensor',device_id:'0xDEADBEEF'}]});
t.eventView({boot_id:56,after:2,cursor:3,events:[sensor],stream:{state:'online'}});
const received = get('events').children[0];
assert.equal(received.children[0].tag,'summary');
assert.equal(received.children[0].textContent,'Test sensor (DEADBEEF): vacant (periodic status) · 1 from the device, no processor repeat heard');
assert.match(text(received),/SENSOR_EXTENDED/);
assert.doesNotMatch(received.children[0].textContent,/unknown|request 0/);
assert.match(text(received),/"event_flags"/);
assert.match(text(received),/"21": "02"/,'unmapped byte 21 remains visible');
assert.match(text(received),/"raw_hex"/,'original event remains visible');
assert.match(t.packetView(sensor).description,/^Occupancy sensor: vacant \(status report\)$/);
assert.match(t.packetView(sensor).note,/Verified; this state is applied/);
assert.match(t.packetView({...sensor,raw_hex:sensor.raw_hex.replace('022600','020603')}).description,/occupied \(state change\)/);
assert.match(t.packetView({...sensor,crc_valid:false}).note,/Not applied/);
// An unknown state byte is not decoded as occupancy.
assert.match(t.packetView({...sensor,raw_hex:sensor.raw_hex.replace('022600','022601')}).note,/meanings are not established/);
assert.equal(t.packetView({...sensor,truncated:true}).type,undefined);
assert.equal(t.packetView({...sensor,raw_hex:'8800deadbeef'}).serial,undefined);
assert.equal(t.packetView({...sensor,raw_hex:'ff'}).category,'unknown');
assert.equal(t.packetView({...sensor,raw_hex:'not hex'}).type,undefined);
assert.equal(t.packetView({...sensor,kind:'cca.command'}),null);
const tx = t.packetView({kind:'cca.tx',raw_hex:Buffer.from([0x81,0,0x12,0x34,0x56,0x78,0x21,0x0e,0,1,2,3,4,1,0x40,2,0x80,0,0,0,0,0]).toString('hex')});
assert.equal(tx.type,'SET_LEVEL');
assert.doesNotMatch(tx.description,/Incomplete/,'TX telemetry contains pre-CRC payloads');
assert.equal(tx.fields.level.value,'50%');
assert.equal(tx.fields.source_id.raw,'12 34 56 78');
assert.equal(tx.fields.source_id.value,null,'routing source has no claimed endian interpretation');
assert.equal(tx.serial,undefined,'routing source is not a device serial');
assert.match(tx.crc,/Not included/);
assert.equal(t.packetView({...sensor,raw_hex:'072831000d',crc_valid:true}).check,'ACK check valid');
assert.match(t.packetView({...sensor,raw_hex:'072831000d617c614c3924fa',crc_valid:false}).check,/prefix check valid; trailing bytes unclassified/);
assert.match(t.packetView({...sensor,crc_valid:false}).description,/Unverified frame/);
assert.equal(t.packetView({...sensor,raw_hex:'8800deadbeef210c0400022600deadbeef004707ff020000'}).type,'BUTTON_SENSOR_FORMAT_0C');
assert.equal(t.packetView({...sensor,raw_hex:'88001234d578210b030004011234d5780000000000001aa7'}).fields.lux_reading,undefined);
assert.equal(t.packetView({...sensor,raw_hex:'8100a1000000210e00deadbeeffe0600123400000000f3c0'}).fields.level,undefined);
const ack = {...sensor,id:4,raw_hex:'072831000d'};
t.eventView({boot_id:56,after:3,cursor:4,events:[ack],stream:{state:'online'}});
assert.match(get('events').children[0].children[0].textContent,/^Acknowledgement type 07, value 31 \(not decoded\)$/);
assert.match(text(get('events').children[0]),/ACK check valid/);
assert.doesNotMatch(get('events').children[0].children[0].textContent,/CRC valid/);
get('events-filter').value='sensor_extended'; get('events-filter').dispatch('input');
assert.equal(get('events').children.length,1,'decoded packet names are searchable');
assert.match(text(get('events')),/3735928559/);
get('events-filter').value='test sensor'; get('events-filter').dispatch('input');
assert.match(text(get('events')),/Test sensor \(DEADBEEF\): vacant/,'hexadecimal target IDs resolve names and names are searchable');
get('events-filter').value=''; get('events-filter').dispatch('input');
assert.deepEqual(plain(t.state().rows.find(e=>e.id===3)),sensor,'decoding leaves stored and downloaded events unchanged');
t.setConfig(packetConfig);
get('target-select').value=packetTarget; get('target-select').dispatch('change');

// Poll answers use a nearby received poll, with no sender or runtime link implied.
const poll81 = '8101a1123400210a00ffffffffff09060000cccccccc59e8';
const poll82 = '8201a1123400210a00ffffffffff09060000ccccccccdc6b';
const receivedPoll = (id=1, overrides={}) => ({id,kind:'cca.rx',node_boot_id:4,at_ms:1000,crc_valid:true,raw_hex:poll81,...overrides});
const reply = (id=2, overrides={}) => ({id,kind:'cca.rx',node_boot_id:4,at_ms:1050,crc_valid:false,raw_hex:'17023d8498',...overrides});
let pollBoot = 100;
function viewPoll(events, extra={}) {
  t.eventView({boot_id:pollBoot++,cursor:events.at(-1)?.id || 0,events,stream:{state:'online'},...extra});
  return text(get('events'));
}
for (const raw_hex of [poll81,poll82]) {
  const view = viewPoll([receivedPoll(1,{raw_hex}),reply()]);
  assert.match(view,/Poll answer level=24% entry=5/,'a verified relay is decoded');
  assert.match(view,/not a runtime link or device identity/);
}
assert.match(viewPoll([receivedPoll(1,{kind:'cca.tx',crc_valid:null,raw_hex:poll81.slice(0,44)}),reply()]),/Poll answer level=24% entry=5/,'successful TX poll is a source');
let pollView = viewPoll([receivedPoll(),reply(),reply(3,{at_ms:1100,raw_hex:'16040a48a0'}),
  reply(4,{at_ms:1200,raw_hex:'1526fefe4a'})]);
assert.match(pollView,/level=4% entry=10/); assert.match(pollView,/level=100% entry=6/);
get('events-filter').value='entry=10'; get('events-filter').dispatch('input');
assert.equal(get('events').children.length,1,'poll answers are searchable');
get('events-filter').value=''; get('events-filter').dispatch('input');
assert.equal(t.state().rows[1].raw_hex,'17023d8498','raw events remain unchanged');
for (const [name, events, extra] of [
  ['no poll',[reply()],{}], ['unverified poll',[receivedPoll(1,{crc_valid:false}),reply()],{}],
  ['TX with CRC bytes',[receivedPoll(1,{kind:'cca.tx'}),reply()],{}], ['other boot',[receivedPoll(),reply(2,{node_boot_id:5})],{}],
  ['missing boot',[receivedPoll(),reply(2,{node_boot_id:undefined})],{}], ['missing time',[receivedPoll(),reply(2,{at_ms:undefined})],{}],
  ['older timestamp',[receivedPoll(),reply(2,{at_ms:999})],{}], ['stale poll',[receivedPoll(),reply(2,{at_ms:1300})],{}],
  ['invalid check',[receivedPoll(),reply(2,{raw_hex:'17023d8499'})],{}], ['truncated reply',[receivedPoll(),reply(2,{truncated:true})],{}],
  ['non-broadcast',[receivedPoll(1,{raw_hex:poll81.replace('ffffffffff','ff00ffffff')}),reply()],{}],
  ['intervening frame',[receivedPoll(),{...sensor,id:2,node_boot_id:4,at_ms:1020},reply(3)],{}],
  ['unknown long low type',[receivedPoll(),reply(2,{raw_hex:'300102030405'}),reply(3)],{}], ['missing event',[receivedPoll(),reply(3)],{}],
  ['gap event',[receivedPoll(),{id:2,kind:'cca.stream_gap'},reply(3)],{}],
]) assert.doesNotMatch(viewPoll(events,extra),/Poll answer level=/,name);
for (const offset of [2,5,8,18,19,20,21]) {
  const b=Buffer.from(poll81,'hex'); b[offset]^=1;
  assert.doesNotMatch(viewPoll([receivedPoll(1,{raw_hex:b.toString('hex')}),reply()]),/Poll answer level=/,'canonical poll byte '+offset);
}
pollView = viewPoll([receivedPoll(),reply(3),receivedPoll(4,{at_ms:1100,raw_hex:poll82}),reply(5,{at_ms:1150})]);
assert.equal((pollView.match(/Poll answer level=/g) || []).length,1,'a new poll after a located gap can be decoded');
pollView = viewPoll([receivedPoll(),reply(2,{raw_hex:'17023d8498aabb'}),reply(3)]);
assert.match(pollView,/ACK prefix check valid; trailing bytes unclassified/);
assert.doesNotMatch(pollView,/Poll answer level=/,'long frames cannot be poll replies and clear the poll');
assert.match(viewPoll([receivedPoll(),reply()],{lost:1}),/Poll answer level=/,'a new poll establishes context after unlocated loss');
viewPoll([receivedPoll()]);
t.eventView({boot_id:pollBoot-1,after:1,cursor:2,events:[reply()],stream:{state:'online'}});
assert.match(text(get('events')),/Poll answer level=24% entry=5/,'correlation survives a clean fetch boundary');
viewPoll([receivedPoll()]);
t.eventView({boot_id:pollBoot-1,after:1,cursor:4,lost:1,events:[reply(),{id:4,kind:'cca.command'}],stream:{state:'online'}});
assert.match(text(get('events')),/Poll answer level=24% entry=5/,'a later page gap does not erase a contiguous reply');
viewPoll([receivedPoll()]);
t.eventView({boot_id:pollBoot-1,after:1,cursor:2,lost:1,events:[reply()],stream:{state:'online'}});
assert.doesNotMatch(text(get('events')),/Poll answer level=/,'unlocated loss clears the previous poll');
viewPoll([receivedPoll()]);
t.eventView({boot_id:pollBoot-1,after:1,cursor:2,lost:1,events:[],stream:{state:'online',missed:1}});
t.eventView({boot_id:pollBoot-1,after:2,cursor:3,events:[reply(3)],stream:{state:'online',missed:1}});
assert.doesNotMatch(text(get('events')),/Poll answer level=/,'cursor advance without events ends the correlation');

// One row per event: copies fold together, a damaged copy joins the row before it, an acknowledgement joins its command.
{ const rx = (id, at_ms, raw_hex, extra={}) => ({id,kind:'cca.rx',node_boot_id:9,at_ms,crc_valid:true,rssi:-50,raw_hex,app_received_at_ms:1796000000000+at_ms,...extra});
  const occupied = seq => `8a${seq}deadbeef210e0400020603deadbeef004700ff000000`, level = seq => `81${seq}a1123400210e00deadbeeffe4002aa00007800000000`;
  const zoneLevel = '8101a1123400210e00000040ffef400200000000000000' + '0000';
  context.haData = {leap:{areas:{'2710':{name:'Office',path:'Office'}},keypads:{},zones:{'16639':{name:'Office shade',area:'2710',type:'Shade'}}}};
  t.eventView({boot_id:300,cursor:12,stream:{state:'online'},events:[
    rx(1,1000,occupied('00'),{rssi:-61}), rx(2,1010,occupied('01'),{rssi:-47}), rx(3,1075,occupied('06'),{rssi:-60}),
    rx(4,1085,occupied('07'),{rssi:-47}), rx(5,1150,occupied('0c').replace('deadbeef004700','deadbeef004701'),{crc_valid:false,rssi:-70}),
    rx(6,9000,level('01')), rx(7,9075,level('07')), rx(8,9100,'060dafef9c',{crc_valid:false,rssi:-68}), rx(9,9150,level('0d')),
    rx(10,9530,'0630afd29c',{crc_valid:false,rssi:-68}), rx(11,20000,zoneLevel), rx(12,30000,'060dafef9c',{crc_valid:false})]});
  const lines = get('events').children.map(d => d.children[0].textContent).reverse();
  assert.equal(lines.length,4,'twelve frames are four events');
  const clock = new Date(1796000001000).toLocaleTimeString();
  assert.equal(lines[0],clock + ' · Device DEADBEEF: occupied (state change) · 2 from the device, 2 repeated by the processor · 1 damaged · -70 to -47 dBm');
  assert.match(lines[1],/ · Processor → Device DEADBEEF: go to 66\.7% over 30 s · 3 copies · Acknowledged by the device at link 37: now at 69% · -68 to -50 dBm$/);
  assert.equal((lines[1].match(/Acknowledged/g) || []).length,1,"a device's second acknowledgement is not listed twice");
  assert.match(lines[2],/ · Processor → Office shade · Office \(zone 16639\): go to 0% · -50 dBm$/);
  assert.match(lines[3],/ · Acknowledgement type 06, value AF \(not decoded\) · -50 dBm$/,'a late acknowledgement is not read against an old command');
  const burst = get('events').children.at(-1);
  assert.equal(JSON.parse(burst.children.at(-1).textContent).length,5,'every frame of the event stays in its detail');
  get('events-filter').value='shade'; get('events-filter').dispatch('input');
  assert.equal(get('events').children.length,1,'names in the line are searchable');
  get('events-filter').value=''; get('events-filter').dispatch('input');
  // Two sensors reporting at once interleave; each stays one row, and a spread-out copy still joins its event.
  const vacant = (serial, seq) => `88${seq}${serial}210e0400020600${serial}004701ff000000`;
  t.eventView({boot_id:302,cursor:7,stream:{state:'online'},events:[rx(1,1000,vacant('deadbeef','00')), rx(2,1010,vacant('deadbeef','01')),
    rx(3,1500,vacant('0a0b0c0d','00')), rx(4,3400,vacant('deadbeef','00')), rx(5,3500,vacant('0a0b0c0d','01')),
    rx(6,8000,vacant('deadbeef','00')), rx(7,15000,vacant('deadbeef','00'))]});
  const mixed = get('events').children.map(d => d.children[0].textContent).reverse();
  assert.equal(mixed.length,3);
  assert.match(mixed[0],/Device DEADBEEF: vacant \(state change\) · 3 from the device, 1 repeated by the processor/);
  assert.match(mixed[1],/Device 0A0B0C0D: vacant \(state change\) · 1 from the device, 1 repeated by the processor/);
  assert.match(mixed[2],/Device DEADBEEF: vacant \(state change\) · 1 from the device, no processor repeat heard/,'a copy long after the event is a new row');
  // A damaged copy goes to the device its serial names, not to whichever row came last; a truncated frame counts as damaged.
  t.eventView({boot_id:304,cursor:4,stream:{state:'online'},events:[rx(1,1000,vacant('deadbeef','00')), rx(2,1500,vacant('0a0b0c0d','00')),
    rx(3,1600,vacant('deadbeef','00').replace('0600','0700'),{crc_valid:false}), rx(4,1700,'88',{truncated:true,crc_valid:false})]});
  const owned = get('events').children.map(d => d.children[0].textContent).reverse();
  assert.equal(owned.length,2);
  assert.match(owned[0],/Device DEADBEEF: vacant .* · 1 damaged/); assert.match(owned[1],/Device 0A0B0C0D: vacant .* · 1 damaged/);
  // An acknowledgement still reaches its command when a sensor frame arrives between them.
  t.eventView({boot_id:303,cursor:3,stream:{state:'online'},events:[rx(1,9000,level('01')), rx(2,9050,vacant('0a0b0c0d','00')), rx(3,9100,'060dafef9c',{crc_valid:false})]});
  assert.match(text(get('events')),/go to 66\.7% over 30 s · Acknowledged by the device at link 37: now at 69%/);
  // A missing event between a command and an acknowledgement ends the pairing.
  t.eventView({boot_id:301,cursor:3,stream:{state:'online'},events:[rx(1,9000,level('01')), rx(3,9100,'060dafef9c',{crc_valid:false})]});
  assert.doesNotMatch(text(get('events')),/Acknowledged by/);
  context.haData = null; }

// Presence uses the state endpoint and a copyable HA MQTT automation; no RF encoding claim.
get('presence-serial').value='0x1234'; get('presence-serial').dispatch('input');
get('presence-state').value='occupied'; await get('presence-send').click();
const presence = requests.findLast(r=>r.route==='cca/state');
assert.deepEqual(JSON.parse(presence.opts.body),{serial:4660,state:'occupied'});
await get('presence-copy').click(); assert.match(clipboard,/ccx_bridge\/cca\/presence\/set/); assert.match(clipboard,/"serial":4660/);
assert.match(get('presence-note').textContent,/copied/i);

// Upload and staging are separate actions; reload reads snapshots without starting RF.
get('ota-file').files=[{name:'fixture.ldf',size:131}]; get('ota-format').value='ldf';
await get('ota-upload').click();
assert.equal(requests.findLast(r=>r.route.startsWith('cca/ota/file?')).route,'cca/ota/file?format=ldf');
assert.equal(count('cca/ota/action'),0,'upload must not stage or send');
await get('ota-stage').click(); assert.deepEqual(JSON.parse(requests.findLast(r=>r.route==='cca/ota/action').opts.body),{action:'stage'});
get('ota-device').value='0x1234'; get('ota-subnet').value='0x77';
confirmResult=false; before=count('cca/ota/action'); await get('ota-start').click(); assert.equal(count('cca/ota/action'),before);
confirmResult=true; await get('ota-start').click(); assert.deepEqual(JSON.parse(requests.findLast(r=>r.route==='cca/ota/action').opts.body),{action:'start',device_id:4660,subnet:119});
await get('ota-stop').click(); assert.deepEqual(JSON.parse(requests.findLast(r=>r.route==='cca/ota/action').opts.body),{action:'stop_staging'});
await ui.show(); assert.equal(count('cca/ota/action'),before+2,'tab reload must not replay an action');

// Required values without a meaningful default must be entered explicitly.
t.setCapabilities({commands:[{name:'requires_input',group:'controls',fields:[
  {name:'device_id',label:'Device ID',type:'integer',min:1,max:99,required:true,default:null},
  {name:'choice',label:'Choice',type:'integer',min:0,max:1,required:true,default:null,options:[{value:0,label:'No'},{value:1,label:'Yes'}]},
]}]});
assert.equal(get('command-send').disabled,true);
const requiredInputs=walk(get('command-fields')).filter(n=>n.tag==='input'||n.tag==='select');
assert.equal(requiredInputs[0].value,''); assert.equal(requiredInputs[1].value,'');
requiredInputs[0].value='7'; requiredInputs[0].dispatch('input'); assert.equal(get('command-send').disabled,true);
requiredInputs[1].value='0'; requiredInputs[1].dispatch('change');
assert.deepEqual(plain(t.commandFromForm()),{cmd:'requires_input',device_id:7,choice:0});

// New controls come only from firmware metadata; target defaults apply to subnet and group.
const shadeAddress = [
  {name:'subnet',label:'Subnet',type:'integer',min:0,max:65535,required:true},
  {name:'target_id',label:'Shade group',type:'integer',min:0,max:0xffffffff,required:true},
];
const motor = {name:'device_id',label:'Motor serial',type:'integer',min:1,max:0xffffffff,required:true};
const shadeCaps = {commands:[
  {name:'shade_level',group:'shade',fields:[...shadeAddress,{name:'level_pct',type:'integer',min:0,max:100,required:true},
    {name:'fade_qs',type:'integer',min:0,max:255},{name:'raw_repeat',type:'integer',min:1,max:255,default:6}]},
  {name:'feedback_map',group:'shade',fields:[motor,...shadeAddress,{name:'link_index',type:'integer',min:0,max:99,required:true},
    {name:'component',type:'integer',min:3,max:3,default:3}]},
  {name:'feedback_remove',group:'shade',fields:[motor,...shadeAddress]},
  {name:'feedback_list',group:'shade',fields:[]},
]};
t.setCapabilities(shadeCaps);
get('command-select').value='shade_level'; get('command-select').dispatch('change');
let inputs=walk(get('command-fields')).filter(n=>n.tag==='input'||n.tag==='select');
assert.equal(inputs[0].value,'7'); assert.equal(inputs[1].value,'5');
inputs[2].value='73'; inputs[2].dispatch('input');
assert.deepEqual(plain(t.commandFromForm()),{cmd:'shade_level',subnet:7,target_id:5,level_pct:73,raw_repeat:6});
get('command-select').value='feedback_map'; get('command-select').dispatch('change');
inputs=walk(get('command-fields')).filter(n=>n.tag==='input'||n.tag==='select');
assert.equal(inputs[0].value,'4660'); assert.equal(inputs[1].value,'7'); assert.equal(inputs[2].value,'5');
inputs[3].value='0'; inputs[3].dispatch('input');
assert.deepEqual(plain(t.commandFromForm()),{cmd:'feedback_map',device_id:4660,subnet:7,target_id:5,link_index:0,component:3});
inputs[3].value='100'; inputs[3].dispatch('input'); assert.equal(get('command-send').disabled,true);
get('command-select').value='feedback_remove'; get('command-select').dispatch('change');
assert.deepEqual(plain(t.commandFromForm()),{cmd:'feedback_remove',device_id:4660,subnet:7,target_id:5});
get('command-select').value='feedback_list'; get('command-select').dispatch('change');
assert.deepEqual(plain(t.commandFromForm()),{cmd:'feedback_list'});

// Motor results are visible without marking the overall feedback operation complete.
state.events={schema_version:1,boot_id:90,cursor:0,events:[],stream:{state:'online'}};
t.eventView(state.events);
await t.sendCommand({cmd:'shade_level',subnet:7,target_id:5,level_pct:73}); await tick();
const requestId=t.state().activeReceipt.id;
t.eventView({boot_id:90,cursor:1,events:[{id:1,kind:'cca.command',node_boot_id:4,request_id:requestId,stage:'sequence_finished'}],stream:{state:'online'}});
assert.match(get('command-note').textContent,/Local sequence finished/);
assert.match(get('command-note').textContent,/Overall feedback: final result not yet reported/);
t.eventView({boot_id:90,cursor:2,events:[{id:2,kind:'cca.feedback',node_boot_id:4,request_id:requestId,serial:4660,link_index:0,
  stage:'feedback_sent',reason:'none',ack_byte:0,quantized_target:0,attempt:1}],stream:{state:'online'}});
assert.match(get('command-note').textContent,/Latest motor 4660: Feedback sent locally/);
assert.match(get('command-note').textContent,/Overall feedback: final result not yet reported/);
assert.match(text(get('events')),/link 0 · ACK byte 0 · quantized target 0 · attempt 1/);
t.eventView({boot_id:90,cursor:3,events:[{id:3,kind:'cca.feedback',node_boot_id:5,request_id:requestId,serial:0,stage:'feedback_sent',current:1,total:1}],stream:{state:'online'}});
assert.match(get('command-note').textContent,/Overall feedback: final result not yet reported/,'a different node boot cannot finalize feedback');
t.eventView({boot_id:90,cursor:4,events:[{id:4,kind:'cca.feedback',node_boot_id:4,request_id:requestId,serial:0,stage:'feedback_sent',current:1,total:1}],stream:{state:'online'}});
assert.match(get('command-note').textContent,/Overall feedback: Feedback sent locally · 1 \/ 1/);
assert.match(get('command-note').textContent,/does not confirm RA3 state or measured shade position/);
t.eventView({boot_id:90,cursor:5,events:[{id:5,kind:'cca.feedback_mapping',node_boot_id:4,request_id:requestId+1,
  serial:4660,target_id:5,subnet:7,link_index:0,component:3,current:1,total:1}],stream:{state:'online'}});
assert.match(text(get('events')),/serial 4660 · group 5 · subnet 7 · link 0 · component 3 · 1 \/ 1/);

state.events={schema_version:1,boot_id:90,cursor:5,events:[],stream:{state:'online'}};
await t.sendCommand({cmd:'shade_level',subnet:7,target_id:5,level_pct:30}); await tick();
const nextId=t.state().activeReceipt.id;
t.eventView({boot_id:90,cursor:7,events:[{id:6,kind:'cca.command',node_boot_id:4,request_id:nextId,stage:'sequence_finished'},
  {id:7,kind:'cca.feedback',node_boot_id:4,request_id:nextId,serial:0,stage:'waiting'}],stream:{state:'online'}});
t.eventView({boot_id:91,cursor:0,events:[],stream:{state:'online'}});
assert.match(get('command-note').textContent,/Local sequence finished/);
assert.match(get('command-note').textContent,/Feedback outcome unknown/,'stream restart leaves unfinished feedback unresolved');
for (const [stage,label] of [['partial','Feedback partially sent'],['ack_timeout','Shade ACK timed out'],
  ['superseded','Feedback superseded'],['not_applicable','Feedback not applicable']]) {
  assert.match(t.receiptText({cmd:'shade_level',stage:'sequence_finished',feedback:{stage,serial:0,current:1,total:2}}),new RegExp(label));
}
state.events={schema_version:1,boot_id:91,cursor:0,events:[],stream:{state:'online'}};
await t.sendCommand({cmd:'raw',raw_payload:'aa',raw_repeat:6}); await tick();
const rawId=t.state().activeReceipt.id;
t.eventView({boot_id:91,cursor:1,events:[{id:1,kind:'cca.feedback',node_boot_id:4,request_id:rawId,serial:4660,stage:'ack_received'}],stream:{state:'online'}});
assert.match(get('command-note').textContent,/Latest motor 4660: Shade ACK observed/);
t.eventView({boot_id:92,cursor:0,events:[],stream:{state:'online'}});
assert.match(get('command-note').textContent,/Feedback outcome unknown/,'raw-command feedback is also invalidated on restart');

// Node self-update uses its own signed image path and the existing cached status.
const image = (size, header=0xe9) => ({name:'cca-node.bin',size,slice(){return {async arrayBuffer(){return new Uint8Array([header]).buffer;}}}});
const idleNode = {supported:true,online:true,busy:false,phase:'idle',error:'',offset:0,total:0,mac:'10:bd:a3:b1:5b:1c',
  boot_id:4,slot:0,confirmed:true,pending_verify:false,local_ready:false,running_elf_sha256:'a'.repeat(64),candidate_elf_sha256:'',version:null,retry_allowed:true};
const nodeStatus = (update, extra={}) => ({...status,status:{...status.status,capabilities:{node_update:true},node_update:{...idleNode,...update}},
  node_upload:{in_flight:false,awaiting_status:false},...extra});
await t.pickNodeFile(image(8192)); assert.equal(get('node-upload').disabled,true,'older firmware never enables node upload');
const radioDown = nodeStatus({}); radioDown.status.c6 = {...radioDown.status.c6,radio_present:false};
t.setStatus(radioDown); assert.equal(t.nodeReady(),true,'radio readiness is independent of updater access');
for (const file of [image(8191),image(8193),image(1048577),image(8192,0)]) {
  await t.pickNodeFile(file); assert.equal(get('node-upload').disabled,true);
}
await t.pickNodeFile(image(8192)); assert.equal(get('node-upload').disabled,false);
t.setStatus(nodeStatus({mac:'aa:bb:cc:dd:ee:ff'})); assert.equal(get('node-upload').disabled,true);
t.setStatus(nodeStatus({}, {status_age_s:16})); assert.equal(get('node-upload').disabled,true);
// The node firmware card's pill states, and the radio card's one-reason empty state.
t.setStatus(nodeStatus({})); assert.equal(get('node-pill').textContent,'Online'); assert.match(get('node-pill').className,/good/);
t.setStatus(nodeStatus({busy:true})); assert.equal(get('node-pill').textContent,'Updating'); assert.equal(get('node-upload').disabled,true,'no upload while the node is updating');
t.setStatus(nodeStatus({online:false})); assert.equal(get('node-pill').textContent,'Offline'); assert.match(get('node-note').textContent,/USB recovery/);
t.setStatus(nodeStatus({supported:false})); assert.equal(get('node-pill').textContent,'Unavailable'); assert.equal(get('node-upload').disabled,true);
t.setStatus(nodeStatus({phase:'failed',error:'signature'})); assert.match(get('node-note').textContent,/Update failed: signature.*will not resend/);
t.setStatus(nodeStatus({})); assert.equal(get('vitals').children.length,4,'a ready radio shows four vitals');
assert.match(text(get('vitals')),/Status.*Online.*board identity matches.*Firmware.*Radio.*Present.*Packets received/s,'status, then firmware, then radio');
t.setStatus({supported:false}); assert.equal(get('vitals').children.length,0);
assert.match(text(get('status-facts')),/not available on this gateway/,'an unsupported gateway gets one reason, not a grid of dashes');
assert.doesNotMatch(text(get('status-facts')),/—/);
t.setStatus({error:'connection refused'}); assert.match(text(get('status-facts')),/could not read it: connection refused/);
t.setStatus(nodeStatus({}));
nodeAfterPost = nodeStatus({busy:true,retry_allowed:false,phase:'receiving',offset:4096,total:8192});
let nodePosts=count('cca/node-update'), commandPosts=count('cca/command'), otaPosts=count('cca/ota/action');
await t.uploadNode(); assert.equal(count('cca/node-update'),nodePosts+1);
assert.equal(requests.findLast(r=>r.route==='cca/node-update').opts.headers['Content-Type'],'application/octet-stream');
assert.match(get('node-progress').textContent,/4096 of 8192 bytes/);
assert.match(get('node-note').textContent,/CCA controls pause.*CCX and the event feed continue/);
for (const id of ['command-send','advanced-send','presence-send','ota-upload','ota-stage','ota-resume','ota-stop','ota-clear','ota-start'])
  assert.equal(get(id).disabled,true,id+' must be disabled during node update');
await t.uploadNode(); await t.sendCommand({cmd:'bridge_level',device_id:1,level_pct:20}); await t.otaAction('stage');
assert.equal(count('cca/node-update'),nodePosts+1); assert.equal(count('cca/command'),commandPosts); assert.equal(count('cca/ota/action'),otaPosts);
await ui.show(); assert.equal(count('cca/node-update'),nodePosts+1,'refresh does not replay an upload');
const confirmedNode = nodeStatus({phase:'confirmed',boot_id:5,slot:1,confirmed:true,local_ready:true,running_elf_sha256:'b'.repeat(64),candidate_elf_sha256:'b'.repeat(64)});
state.status = confirmedNode; await ui.show(); assert.match(get('node-note').textContent,/full running ELF hash matches/);
for (const change of [{mac:'aa:bb:cc:dd:ee:ff'},{online:false},{busy:null},{pending_verify:true},
  {local_ready:false},{error:'candidate_rolled_back'},{boot_id:0},{slot:null},{candidate_elf_sha256:'c'.repeat(64)}]) {
  state.status = nodeStatus({...confirmedNode.status.node_update,...change});
  await ui.show(); assert.doesNotMatch(get('node-note').textContent,/hash matches/,'only the expected confirmed node can complete an update');
}
state.status = {...confirmedNode,status_age_s:16}; await ui.show(); assert.doesNotMatch(get('node-note').textContent,/hash matches/,'stale confirmation is not current evidence');
// The node MAC is the operator's expected_mac, not a compiled-in board: any board the operator names may be updated.
{
  const other = '10:bd:a3:cd:09:54', keep = {...initialConfig};
  const swapped = (update, peerMac=other) => { const r = nodeStatus(update); r.status = {...r.status, c6:{...r.status.c6,mac:peerMac}}; return r; };
  t.setConfig({...keep,expected_mac:other}); t.setStatus(swapped({mac:other}));
  assert.equal(t.nodeReady(),true,'expected_mac, peer and update status agreeing on another board offers the update');
  assert.equal(get('node-upload').disabled,false);
  state.status = swapped({phase:'confirmed',mac:other,boot_id:5,slot:1,confirmed:true,local_ready:true,running_elf_sha256:'b'.repeat(64),candidate_elf_sha256:'b'.repeat(64)});
  await ui.show(); assert.match(get('node-note').textContent,/full running ELF hash matches/,'that board can complete an update');
  t.setStatus(swapped({mac:other},'10:bd:a3:b1:5b:1c')); assert.equal(t.nodeReady(),false,'a peer MAC different from expected_mac is not offered');
  t.setConfig({...keep,expected_mac:''}); t.setStatus(swapped({mac:other}));
  assert.equal(t.nodeReady(),false,'with expected_mac empty the update is not offered'); assert.equal(get('node-upload').disabled,true);
  state.status = swapped({phase:'confirmed',mac:other,boot_id:5,slot:1,confirmed:true,local_ready:true,running_elf_sha256:'b'.repeat(64),candidate_elf_sha256:'b'.repeat(64)});
  await ui.show(); assert.doesNotMatch(get('node-note').textContent,/hash matches/,'with expected_mac empty nothing completes');
  t.setConfig(keep);
}

state.status = nodeStatus({}); await ui.show(); failNode = true;
nodeAfterPost = nodeStatus({busy:true,retry_allowed:false,phase:'receiving',offset:0,total:8192}, {node_upload:{in_flight:false,awaiting_status:true}});
await t.uploadNode(); assert.equal(count('cca/node-update'),nodePosts+2);
assert.equal(get('node-upload').disabled,true); assert.match(get('node-note').textContent,/awaiting fresh status/);
failNode = false; nodeAfterPost = null;
state.status = nodeStatus({phase:'uncertain',error:'activation_unknown',retry_allowed:false});
await ui.show(); assert.match(get('node-note').textContent,/uncertain.*will not resend/);
await ui.show(); await t.uploadNode(); assert.equal(count('cca/node-update'),nodePosts+2,'lost response is reconciled without another POST');
state.status = nodeStatus({phase:'interrupted',error:'node_transfer_incomplete',retry_allowed:true});
await ui.show(); assert.match(get('node-note').textContent,/interrupted.*node_transfer_incomplete.*will not resend/);
assert.equal(get('node-upload').disabled,false,'gateway may permit an explicit manual retry after reconciliation');
assert.equal(count('cca/node-update'),nodePosts+2,'interrupted status never automatically retries');

// Optional firmware-produced fixture exercises every real descriptor during integration.
if (process.env.CCA_CAPABILITIES_FIXTURE) {
  const actual = JSON.parse(fs.readFileSync(process.env.CCA_CAPABILITIES_FIXTURE,'utf8'));
  assert.ok(actual.commands.length>=34);
  t.setCapabilities(actual);
  assert.equal(walk(get('command-select')).filter(n=>n.tag==='option').length,actual.commands.length);
  for (const command of actual.commands) {
    get('command-select').value=command.name; get('command-select').dispatch('change');
    const controls=walk(get('command-fields')).filter(n=>n.tag==='input'||n.tag==='select');
    assert.equal(controls.length,command.fields.length,command.name+' renders every advertised field');
    command.fields.forEach((field,i)=>{
      controls[i].value=field.type==='hex' ? 'AABBCCDD' : field.options?.length ? String(field.options[0].value) : String(Math.max(field.min||0,field.required?1:0));
      controls[i].dispatch('input');
    });
    const value=plain(t.commandFromForm()); assert.equal(value.cmd,command.name);
    assert.deepEqual(Object.keys(value).sort(),['cmd',...command.fields.map(f=>f.name)].sort());
  }
}
await tick();

// Targets drawn as Picos: layout from the Lutron device whose serial is the target's device ID, else asked for.
{
  t.setCapabilities(caps);
  assert.equal(t.layoutOf({model:'PJ2-3BRL-GWH-L01'}),'pj2-3brl');
  assert.equal(t.layoutOf({model:'PJ2-4B-XXX-L31',type:'Pico4Button'}),'pj2-4b');
  assert.equal(t.layoutOf({type:'Pico2ButtonRaiseLower'}),'pj2-2brl');
  assert.equal(t.layoutOf({type:'Pico4ButtonScene'}),'pj2-4b');
  assert.equal(t.layoutOf({model:'HRST-HN4B-XX',type:'SunnataHybridKeypad'}),null,'a keypad is not a Pico');
  context.haData = {leap:{areas:{'330':{name:'Master Bedroom',path:'Master Bedroom'}},keypads:{
    '12742':{name:'Bedside',device:'Position 2',area:'330',model:'PJ2-4B-XXX-L31',type:'Pico4Button',serial:82324321},
    '3933':{name:'Bedside',device:'Position 1',area:'330',model:'PJ2-2B-XXX-L01',type:'Pico2Button',serial:139175899},
    '1208':{name:'stairs top',model:'HRST-HN4B-XX',type:'SunnataHybridKeypad',serial:103906374}}}};
  t.setConfig({expected_mac:'',targets:[{id:'bedside',name:'Bedside',device_id:82324321},{id:'mystery',name:'Mystery',device_id:5},{id:'stairs',name:'Stairs',device_id:103906374}],
    presets:[{id:'dim',name:'Dim',command:{cmd:'bridge_level',device_id:4660,level_pct:20}},{id:'off',name:'All off',command:{cmd:'bridge_level',device_id:4660,level_pct:0}}]});
  const cards = () => get('targets').children, keys = card => walk(card).filter(n => /\bpk\b/.test(n.className));
  const find = (root, pred) => walk(root).find(pred);
  assert.deepEqual(keys(cards()[0]).map(k => k.picoKey),['1','2','3','4'],'a PJ2-4B is drawn with four buttons');
  assert.match(text(cards()[0]),/Pico 4-button from Lutron: Bedside Position 2 · Master Bedroom · PJ2-4B-XXX-L31/);
  assert.equal(keys(cards()[1]).length,0); assert.match(text(cards()[1]),/No Lutron Pico or shade matches these IDs\. Choose what this target is/,'an unknown device asks for its layout');
  assert.match(text(cards()[2]),/is not a Pico/);
  assert.match(text(get('presets')),/Set level/,'presets show the command title from the catalogue');
  assert.match(text(get('presets')),/Level 20%/);

  // Select a button: its programming panel opens; assign a preset.
  keys(cards()[0])[1].click();
  let pick = find(cards()[0], n => n.id === 'cca-button-preset');
  assert.ok(pick,'selecting a button shows its programming'); assert.match(text(cards()[0]),/Button 2 on Bedside/);
  assert.match(text(cards()[0]),/Choose a preset for this button/);
  pick.value = 'dim'; pick.dispatch('change');
  assert.deepEqual(plain(t.config().targets[0].buttons),{'2':'dim'});
  assert.match(keys(cards()[0])[1].className,/\bset\b/); assert.match(keys(cards()[0])[1].className,/\bon\b/);
  assert.match(text(cards()[0]),/Set level.*Level 20%/s,'the panel shows what the preset sends');
  assert.match(text(get('presets').children[0]),/Programmed on Bedside · Button 2/);
  assert.match(text(get('presets').children[1]),/Not on any Pico button/);
  assert.equal(t.state().configDirty,true);

  const sent = count('cca/command');
  await find(cards()[0], n => n.tag === 'button' && n.textContent === 'Send now').click(); await tick();
  assert.equal(count('cca/command'),sent+1); assert.deepEqual(JSON.parse(requests.findLast(r => r.route === 'cca/command').opts.body),{cmd:'bridge_level',device_id:4660,level_pct:20});
  assert.match(get('button-note').textContent,/request \d+/,'the receipt is shown under the button');

  // Choose a layout for the unknown device.
  const layoutSelect = find(cards()[1], n => n.tag === 'select' && walk(n).some(o => o.value === 'pj2-3brl'));
  layoutSelect.value = 'pj2-3brl'; layoutSelect.dispatch('change');
  assert.deepEqual(keys(cards()[1]).map(k => k.picoKey),['on','raise','fav','lower','off']);
  assert.match(text(cards()[1]),/Shown as Pico 3-button with raise\/lower \(chosen here\)/);
  keys(cards()[1])[4].click(); pick = find(cards()[1], n => n.id === 'cca-button-preset'); pick.value = 'off'; pick.dispatch('change');
  assert.equal(find(cards()[0], n => n.id === 'cca-button-preset'),undefined,'one button panel is open at a time');

  let payload = t.configPayload();
  assert.deepEqual(plain(payload.targets[0]),{id:'bedside',name:'Bedside',device_id:82324321,buttons:{'2':'dim'}},'a detected layout is not stored');
  assert.deepEqual(plain(payload.targets[1]),{id:'mystery',name:'Mystery',device_id:5,layout:'pj2-3brl',buttons:{off:'off'}});

  // Renaming a preset ID keeps its buttons; removing a preset clears them.
  const idInput = walk(get('presets').children[0]).filter(n => n.tag === 'input')[1];
  idInput.value = 'dim2'; idInput.dispatch('input');
  assert.equal(t.config().targets[0].buttons['2'],'dim2');
  find(get('presets').children[0], n => n.textContent === 'Remove preset').click();
  assert.deepEqual(plain(t.config().targets[0].buttons),{}); assert.match(get('config-note').textContent,/cleared from 1 Pico button/);
  assert.equal(t.configPayload().targets[0].buttons,undefined);

  // A chosen layout drops buttons it does not have.
  t.config().targets[0].layout = 'pj2-2b'; t.config().targets[0].buttons = {'2':'off',on:'off'};
  assert.deepEqual(plain(t.configPayload().targets[0].buttons),{on:'off'});
  delete t.config().targets[0].layout; t.config().targets[0].buttons = {};

  // Add a Pico straight from Lutron: only Picos not already added are offered.
  t.selectButton(null);
  const offered = walk(get('add-pico')).filter(n => n.tag === 'option' && n.value).map(n => n.value);
  assert.deepEqual(offered,['139175899'],'added Picos and keypads are not offered');
  get('add-pico').value = '139175899'; get('add-pico').dispatch('change');
  const added = t.config().targets.at(-1);
  assert.deepEqual(plain(added),{id:'bedside-position-1',name:'Bedside Position 1',device_id:'139175899'});
  assert.deepEqual(keys(cards()[3]).map(k => k.picoKey),['on','off']); assert.ok(find(cards()[3], n => n.id === 'cca-button-preset'),'the new Pico opens on its first button');

  // Lutron data arriving later redraws the targets once; unchanged data does not.
  context.haData = null; ui.lutronChanged(); assert.match(text(cards()[0]),/Lutron data is not available/);
  const before = cards()[0]; ui.lutronChanged(); assert.equal(cards()[0],before);
  context.haData = {leap:{keypads:{a:{name:'Bedside',model:'PJ2-4B-XXX-L31',serial:82324321}}}}; ui.lutronChanged();
  assert.deepEqual(keys(cards()[0]).map(k => k.picoKey),['1','2','3','4']);
}

// Shades and dimmers: a target ID that is a Lutron shade zone is drawn as a shade with a level control.
{
  const shadeCaps = {schema_version:1,commands:[...caps.commands,
    {name:'shade_level',title:'Shade level',group:'shade',fields:[{name:'subnet',type:'integer',min:0,max:65535,required:true},{name:'target_id',type:'integer',min:0,max:0xffffffff,required:true},
      {name:'level_pct',type:'integer',min:0,max:100,required:true},{name:'fade_qs',type:'integer',min:0,max:255}]},
    {name:'feedback_list',title:'List feedback mappings',group:'shade',fields:[]}]};
  t.setCapabilities(shadeCaps);
  context.haData = {leap:{areas:{'2710':{name:'Office',path:'Office'}},keypads:{},zones:{'16639':{name:'Office',area:'2710',type:'Shade'},'2731':{name:'office',area:'2710',type:'Dimmed'}}}};
  t.setConfig({expected_mac:'',presets:[],targets:[{id:'office-shade',name:'Office shade',target_id:16639,subnet:44530},{id:'lamp',name:'Lamp',device_id:9,layout:'dimmer'},{id:'side',name:'Side shade',target_id:16639}]});
  const cards = () => get('targets').children, find = (root, pred) => walk(root).find(pred);
  assert.equal(t.resolveLayout(t.config().targets[0]).layout,'shade');
  assert.match(text(cards()[0]),/Shade from Lutron: Office · Lutron zone 16639/);
  assert.ok(find(cards()[0], n => n.className === 'shade-fabric'),'a shade is drawn as a window with fabric');
  assert.ok(find(cards()[1], n => n.className === 'bulb-glow'),'a dimmer is drawn as a bulb');
  assert.match(text(cards()[0]),/Not listed yet/);
  assert.deepEqual(plain(t.levelCommand(t.config().targets[0],'shade_level',40).command),{cmd:'shade_level',subnet:44530,target_id:16639,level_pct:40});
  assert.match(t.levelCommand(t.config().targets[2],'shade_level',40).error,/Set this target's subnet first/);
  assert.deepEqual(plain(t.levelCommand(t.config().targets[1],'bridge_level',40).command),{cmd:'bridge_level',device_id:9,level_pct:40},'a dimmer uses the catalogue fields with the target\'s addresses');
  assert.match(t.levelCommand(t.config().targets[1],'no_such_cmd',40).error,/does not offer no_such_cmd/);

  // The slider previews; Send level sends once with the target's addresses.
  const slider = find(cards()[0], n => n.type === 'range'), fabric = find(cards()[0], n => n.className === 'shade-fabric');
  slider.value = '25'; slider.dispatch('input');
  assert.equal(fabric.style.height,'75%'); assert.match(text(cards()[0]),/25% open/);
  const before = count('cca/command');
  await find(cards()[0], n => n.textContent === 'Send level').click(); await tick();
  assert.equal(count('cca/command'),before+1);
  assert.deepEqual(JSON.parse(requests.findLast(r => r.route === 'cca/command').opts.body),{cmd:'shade_level',subnet:44530,target_id:16639,level_pct:25});
  await find(cards()[0], n => n.textContent === 'Close').click(); await tick();
  assert.equal(JSON.parse(requests.findLast(r => r.route === 'cca/command').opts.body).level_pct,0);
  find(cards()[2], n => n.textContent === 'Send level').click();
  assert.match(find(cards()[2], n => n.id === 'cca-device-note-side').textContent,/subnet/,'a shade without a subnet explains instead of sending');

  // Mappings listed by the CCA node appear on the shade and for the Local tab (latest listing only).
  await find(cards()[0], n => n.textContent === 'List mappings').click(); await tick();
  assert.deepEqual(JSON.parse(requests.findLast(r => r.route === 'cca/command').opts.body),{cmd:'feedback_list'});
  let changed = 0; ui.local.onChange(() => changed++);
  const map = (id, req, serial, link) => ({id, kind:'cca.feedback_mapping', request_id:req, serial, target_id:16639, subnet:44530, link_index:link, component:3});
  const c = t.state().cursor;
  t.eventView({boot_id:56,cursor:c+3,events:[map(c+1,40,999,1),map(c+2,41,72740540,32),map(c+3,41,141956735,10)],stream:{state:'online'}});
  assert.equal(changed,1);
  const listed = ui.local.mappings();
  assert.equal(listed.listed,true); assert.deepEqual(plain(listed.mappings.map(m => m.serial)),[72740540,141956735],'only the latest listing counts');
  assert.match(text(cards()[0]),/Motor 72740540 · link 32 · component 3/); assert.match(text(cards()[0]),/Motor 141956735/);
  assert.match(text(cards()[2]),/Motor 72740540/,'without a subnet every mapping for the group shows');
  assert.equal(ui.local.canList(),true);
  // A chosen kind is saved; a Pico's buttons do not survive becoming a shade.
  t.config().targets[1].buttons = {on:'x'};
  assert.deepEqual(plain(t.configPayload().targets[1]),{id:'lamp',name:'Lamp',device_id:9,layout:'dimmer'});
  context.haData = null;
}
// Occupancy sensors card: status.occupancy arrives with cca/status and is drawn as text, in the order given.
{
  assert.match(html, /<section[^>]*id="cca-occupancy-card"[^>]*>[\s\S]*id="cca-occupancy-list"[\s\S]*?<\/section>/,'occupancy list lives inside the occupancy card');
  const savedStatus = state.status, list = () => get('occupancy-list'), rows = () => list().children;
  const showOccupancy = async occupancy => { state.status = {...status, occupancy}; await ui.show(); };
  const empty = /No sensor heard yet\. A sensor appears after its next report\./;
  for (const missing of [undefined, null, 'x', {serial:1}, 7]) {
    await showOccupancy(missing);
    assert.equal(rows().length,1,'a missing or non-array occupancy list is the empty state'); assert.match(rows()[0].textContent,empty);
  }
  state.status = {supported:true}; await ui.show(); assert.match(text(list()),empty,'a status without occupancy is the empty state');
  await showOccupancy([]); assert.equal(rows().length,1); assert.equal(rows()[0].className,'hint'); assert.match(text(list()),empty);
  const t0 = 1794944770.3;
  await showOccupancy([{serial:169552957,name:'Loft sensor',occupied:true,report:'change',rssi:-60,changed_at:t0,seen_at:t0},
    {serial:3735928559,name:'Hall sensor',occupied:false,report:'status',rssi:null,changed_at:t0}]);
  assert.equal(rows().length,2); assert.ok(rows().every(r => r.className === 'row'));
  const [loft, hall] = rows().map(r => r.children.map(c => c.textContent));
  assert.match(loft[0],/^Loft sensor · serial 169552957 · -60 dBm$/,'name, decimal serial and integer signal'); assert.match(loft[1],/^Occupied since /);
  assert.match(hall[0],/^Hall sensor · serial 3735928559$/,'a null signal omits dBm'); assert.doesNotMatch(hall[0],/dBm/); assert.match(hall[1],/^Vacant since /);
  assert.equal(rows()[0].children[1].tag,'strong');
  await showOccupancy([{serial:1,name:'Quiet',occupied:false,rssi:-60.5}]);
  assert.equal(rows()[0].children[0].textContent,'Quiet · serial 1','a non-integer signal is omitted');
  assert.equal(rows()[0].children[1].textContent,'Vacant','no change time shows no since');
  await showOccupancy([{serial:2,name:'<img src=x onerror=1>',occupied:true,rssi:-70,changed_at:t0}]);
  assert.match(rows()[0].children[0].textContent,/^<img src=x onerror=1> · serial 2 · -70 dBm$/,'HTML in a name stays text');
  assert.equal(walk(list()).filter(n => n.tag === 'img').length,0,'no element is created from a name'); assert.equal(rows()[0].children.length,2);
  await showOccupancy(undefined); assert.match(text(list()),empty,'sensors clear when the status no longer lists any');
  state.status = savedStatus; await ui.show();
}
console.log('CCA dashboard metadata, commands, events, settings, presence and OTA tests passed');
