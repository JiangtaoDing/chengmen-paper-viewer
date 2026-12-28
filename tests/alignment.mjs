import assert from 'node:assert/strict';
import { readFileSync } from 'node:fs';
import vm from 'node:vm';

const source = name => readFileSync(new URL('../chengmen/ui/' + name + '.js', import.meta.url), 'utf8');
const pdf = source('pdf-navigation');
const editor = source('editor');
const jobs = [];
const scrolls = [];
const messages = [];
const loads = [];
const noop = () => {};
const ctx = vm.createContext({
  currentMeta: { mtime: 10 }, currentZh: { pdf_mtime: 10 }, diffPdfState: null,
  enSentRectsByPage: { 1: [
    { itemId: 'upper', rect: [.1,.1,.45,.12] },
    { itemId: 'lower', rect: [.1,.117,.45,.137] },
  ] },
  regionsByPage: { 1: [{ id: 'left', rect: [.1,.1,.48,.2] }] },
  currentPage: 2, regionsById: {}, renderPdfOverlays: noop,
  showToast: text => messages.push(text), selectedZhId: null, zhVisible: true,
  itemById: { upper: {}, lower: {} }, zhFilterInput: {value:''}, zhFilterMode: 'all',
  highlightZhCards: noop, updateZhSentenceClasses: noop, suppressAutoFollowBriefly: noop,
  requestAnimationFrame: fn => jobs.push(fn), CSS: {escape: id => id},
  zhList: {querySelector: card => ({querySelector: sentence => card + sentence})},
  scrollChildIntoContainer: (_, target) => scrolls.push(target),
  texInFlight: false, texDirty: false, currentTex: {available:true, tex_rel:'a.tex'},
  fileSwitchEpoch: 0, currentTexPath: 'a.tex', currentFile: 'a.pdf', IS_MCP_APP: false,
  updateTexStatusHeader: noop, console,
  fetch: () => new Promise(resolve => loads.push(data => resolve({ok:true,json:async () => data}))),
});
vm.runInContext(pdf.slice(0, pdf.indexOf('    function indexMetaLinks')) +
  pdf.slice(pdf.indexOf('    function jumpToPdfRects')) +
  editor.slice(editor.indexOf('    let texLoadSequence'), editor.indexOf('    function preserveScrollNeeded')), ctx);

for (let i=0; i<2; ++i) {
  assert.equal(ctx.hitTestSentence(1,.3,.121).itemId, 'lower');
  assert.equal(ctx.hitTestSentence(1,.3,.119).itemId, 'lower');
  assert.equal(ctx.hitTestSentence(1,.3,.116).itemId, 'upper');
  ctx.enSentRectsByPage[1].reverse();
}
assert.equal(ctx.hitTestRegion(1,.5,.15), null);
assert.equal(ctx.hitTestRegion(1,.3,.15).id, 'left');
ctx.currentMeta.mtime++;
assert.equal(ctx.hitTestSentence(1,.3,.121), null);
ctx.currentMeta.mtime--;
ctx.jumpToPdfItem('unmatched', 1);
assert.equal(ctx.currentPage, 2);
assert.equal(messages.length, 1);
ctx.jumpToZhItem('upper', false, 0);
ctx.jumpToZhItem('lower', false, 3);
jobs.forEach(fn => fn());
assert.deepEqual(scrolls, ['.zh-card[data-id="lower"].zh-sent[data-sidx="3"]']);

const old = ctx.loadTex(false, false, 'b.tex');
const latest = ctx.loadTex(false, false, 'c.tex');
ctx.texDirty = true;
loads[0]({available:true, tex_path:'b.tex'});
await old;
assert.equal(ctx.texInFlight, true);
loads[1]({available:true, tex_path:'c.tex'});
await latest;
assert.equal(ctx.texInFlight, false);
assert.equal(ctx.currentTexPath, 'a.tex');
assert.equal(ctx.currentTex.tex_rel, 'a.tex');
assert.equal(ctx.texDirty, true);
assert.equal(messages.length, 2);

// A stale thread must stop sending background traffic, with a read-only recovery probe.
const runtime = source('runtime');
const elements = { sessionNotice: {hidden:true}, sessionRetry: {} };
const calls = [];
let connected = false;
const host = {
  async callTool(name) {
    calls.push(name);
    if (!connected) throw new Error('MCP error -32000: thread not found: mock');
    return {};
  }
};
const panel = vm.createContext({
  MCP_BRIDGE: host, document:{getElementById: id => elements[id]},
  currentPdfPath:'paper.pdf', currentPage:2, currentFile:'paper.pdf',
  loadMeta:noop, loadZh:noop, ensureMcpPageLoaded:noop, showToast:noop,
});
vm.runInContext(runtime.slice(runtime.indexOf('    let sessionLost'),runtime.indexOf('    function safeStorageGet')), panel);
await assert.rejects(host.callTool('app_get_meta'), {name:'AbortError'});
assert.equal(elements.sessionNotice.hidden,false);
await assert.rejects(host.callTool('app_get_zh'), {name:'AbortError'});
assert.deepEqual(calls,['app_get_meta']);
connected = true;
await elements.sessionRetry.onclick();
assert.equal(elements.sessionNotice.hidden,true);
await host.callTool('app_get_meta');
assert.deepEqual(calls,['app_get_meta','app_get_state','app_get_meta']);

// Retry a failed text layer without re-fetching a successfully rendered SVG.
const viewport = source('viewport');
let attempts = 0;
const pages = vm.createContext({
  fileSwitchEpoch:1, IS_MCP_APP:true, diffPdfState:null, currentPdfPath:'paper.pdf',
  console:{error:noop}, mcpLoadedTextPages:new Map(), populateSinglePageTextLayer:noop,
  MCP_BRIDGE:{ async callTool(name) {
    assert.equal(name,'app_get_text_layer');
    if (!attempts++) throw new Error('temporary read failure');
    return {runs:[]};
  }}
});
vm.runInContext(viewport.slice(viewport.indexOf('    async function loadMcpPageAssets'),viewport.indexOf('    function ensureMcpPageLoaded')),pages);
const rendered = {dataset:{mcpLoaded:'1'}};
await pages.loadMcpPageAssets(rendered,0,{file:'paper.pdf'},1);
await pages.loadMcpPageAssets(rendered,0,{file:'paper.pdf'},1);
assert.equal(attempts,2);
assert.equal(rendered.dataset.tlLoaded,'1');

// Delayed or content-only replies must never pair a new manuscript with the old translation.
const startup = source('interactions');
const requests = [];
const boot = vm.createContext({
  startupFallbackTimer:null, receivedInitialToolResult:false, currentMeta:null,
  showEmptyGuide:noop, applyOpenPaperPayload:noop,
  MCP_BRIDGE:{ async callTool(name,args) {
    if (name==='app_get_state') return {last_pdf:'/old/main.pdf',last_zh:'/old/custom.json'};
    requests.push(args);
    return {has_paper:true};
  }}
});
vm.runInContext(startup.slice(startup.indexOf('        const runStartupStateFallback'),startup.indexOf('        applyCapabilityVisibility();',startup.indexOf('        const runStartupStateFallback'))) +
  'this.recover=runStartupStateFallback;',boot);
await boot.recover({paper_dir:'/new',file:'main.pdf'});
await boot.recover({pdf_path:'/new/paper.pdf'});
await boot.recover(null);
assert.equal(requests[0].pdf_path,undefined);
assert.equal(requests[0].zh_path,undefined);
assert.equal(requests[1].zh_path,undefined);
assert.equal(requests[2].zh_path,'/old/custom.json');

// Font controls affect the translation only. A later unrelated save from
// another tab must not overwrite the newly chosen size.
const nodes = {};
const saves = [];
const props = {};
const settings = vm.createContext({
  document:{ getElementById:id=>nodes[id]??={setAttribute:noop,style:{setProperty:(k,v)=>props[k]=v},
    scrollTop:0,getBoundingClientRect:()=>({top:0,bottom:600})} },
  IS_MCP_APP:true, MCP_BRIDGE:{callTool:async (name,args)=>saves.push(args.ui_state)},
  setTimeout:fn=>fn(),clearTimeout:noop,saveStateTimer:null,
  safeStorageGet:()=>null,safeStorageSet:noop,zhVisible:true,rightPaneMode:'zh',
  texWrap:true,texSyntaxOn:true,texTreeVisible:false,texEngine:'auto',splitDir:'row',
  zhFilterMode:'all',autoFollow:true,showPdfLockMarks:false,zoomMode:'fit',zoomScale:1,
});
vm.runInContext(runtime.slice(runtime.indexOf('    function scheduleSaveUiState'),runtime.indexOf('    function hydrateUiState')) +
  runtime.slice(runtime.indexOf('    const zhList ='),runtime.indexOf('    const zhCountPill')),settings);
nodes.zhFontUp.onclick();
assert.equal(props['--zh-body-size'],'14px');
assert.equal(saves.at(-1).zhFontSize,14);
settings.scheduleSaveUiState();
assert.ok(!('zhFontSize' in saves.at(-1)));
nodes.zhFontReset.onclick();
assert.equal(props['--zh-body-size'],'13.5px');
