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
