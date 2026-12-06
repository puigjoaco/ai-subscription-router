'use strict';
// Cards on a shared line keep each limit row (Weekly · Fable, 5-hour…) on the same row: reserveLimitRows (app.js) gives a
// card without one an invisible copy of a neighbour's in its place, in the order the cards show them. Each pass replaces
// the copies, and boards.js re-fits a widget whenever its content changes, so its content observer must ignore changes
// made only of copies (contentChanged) or the fits would never settle.
const assert=require('node:assert/strict'),fs=require('node:fs'),vm=require('node:vm');
const source=fs.readFileSync('dashboard/static/app.js','utf8'),boards=fs.readFileSync('dashboard/static/boards.js','utf8');
const start=source.indexOf("// Each limit row's name"),end=source.indexOf('const cardWidth=');
assert.ok(start>0 && end>start,'limitKeys and reserveLimitRows sit just before reserveCardRows');
const filter=boards.match(/^const contentChanged=.*$/m);
assert.ok(filter,'boards.js filters its content observer through contentChanged');
assert.match(boards,/new MutationObserver\(records=>\{if\(contentChanged\(records\)\)observeContent\(\);\}\)/,'the content observer uses the filter');

// A minimal element tree: enough for the selectors and node moves reserveLimitRows uses. Every insertion or removal is
// logged as the childList record a MutationObserver would get.
let records=[];
const added=n=>records.push({type:'childList',addedNodes:[n],removedNodes:[]}),removed=n=>records.push({type:'childList',addedNodes:[],removedNodes:[n]});
function el(cls,{text='',attrs={}}={}){
  const e={classes:new Set(cls.split(' ').filter(Boolean)),children:[],parent:null,text,attrs:{...attrs},dataset:{},inert:false,
    classList:{add:c=>e.classes.add(c),contains:c=>e.classes.has(c)},
    get className(){return [...e.classes].join(' ');},set className(v){e.classes=new Set(v.split(' ').filter(Boolean));},
    get textContent(){return e.text;},
    get firstElementChild(){return e.children[0] || null;},
    get nextElementSibling(){const s=e.parent?.children;return s ? s[s.indexOf(e)+1] || null : null;},
    remove(){if(!e.parent)return;e.parent.children.splice(e.parent.children.indexOf(e),1);e.parent=null;removed(e);},
    append(...kids){for(const k of kids){k.parent=e;e.children.push(k);}},
    prepend(k){k.remove();k.parent=e;e.children.unshift(k);added(k);},
    after(k){k.remove();const p=e.parent;k.parent=p;p.children.splice(p.children.indexOf(e)+1,0,k);added(k);},
    setAttribute(n,v){e.attrs[n]=v;},removeAttribute(n){delete e.attrs[n];},
    cloneNode(){const c=el(e.className,{text:e.text,attrs:e.attrs});Object.assign(c.dataset,e.dataset);for(const k of e.children)c.append(k.cloneNode());return c;},
    all(){return e.children.flatMap(k=>[k,...k.all()]);},
    querySelectorAll(s){return e.all().filter(k=>match(k,s));},
    querySelector(s){return e.querySelectorAll(s)[0] || null;}};
  return e;
}
function match(e,s){
  if(s.includes(','))return s.split(',').some(one=>match(e,one));
  const has=c=>e.classes.has(c);
  if(s==='.limit-row:not(.reserved)')return has('limit-row') && !has('reserved');
  if(s==='.limit-row.reserved')return has('limit-row') && has('reserved');
  if(s==='.limit-rows.reserved')return has('limit-rows') && has('reserved');
  if(s==='.secondary-quota>span')return has('label') && e.parent?.classes.has('secondary-quota');
  if(s==='[id]')return 'id' in e.attrs;
  assert.ok(/^\.[\w-]+$/.test(s),`unsupported selector ${s}`);
  return has(s.slice(1));
}
const document={createElement:()=>el('')};
const c=vm.createContext({document});
vm.runInContext(source.slice(start,end)+filter[0].replace(/^const /,'var '),c);

function row(label,{lastKnown=false}={}){
  const r=el('limit-row',{attrs:{title:'Resets soon'}}),q=el('secondary-quota'),t=el('limit-track');
  q.append(el('label',{text:label+(lastKnown?' · last known':'')}),el('figure',{text:'50% remaining',attrs:{id:'x'}}));r.append(q,t);return r;
}
function card(labels,{list=true}={}){
  const card=el('account-card'),side=el('account-side');card.append(el('account-hero'),side);
  if(list){const rows=el('limit-rows');rows.append(...labels.map(l=>typeof l==='string'?row(l):row(l.label,l)));side.append(rows);}
  side.append(el('account-bottom'));return card;
}
const shown=card=>card.querySelectorAll('.limit-row').map(r=>(r.classList.contains('reserved')?'(R) ':'')+r.querySelector('.secondary-quota>span').textContent);
// A second pass over the same cards shows the same rows, keeps the real ones, and changes only copies: boards.js's content
// observer sees no change to fit again for.
function again(line){
  const before=line.map(shown),real=line.map(card=>card.querySelectorAll('.limit-row:not(.reserved)'));
  records=[];c.reserveLimitRows(line);
  assert.ok(!c.contentChanged(records),'a repeat pass changes only copies');
  line.forEach((card,i)=>{
    assert.deepEqual(shown(card),before[i],'a repeat pass shows the same rows');
    assert.deepEqual(card.querySelectorAll('.limit-row:not(.reserved)'),real[i],'a repeat pass keeps the real rows');
  });
}

// The live case: two cards with only Weekly · Fable beside one with a 5-hour row below it (the Claude card's order).
const out=card(['Weekly · Fable']),pace=card([{label:'Weekly · Fable',lastKnown:true}]),fresh=card(['Weekly · Fable','5-hour limit']);
c.reserveLimitRows([out,pace,fresh]);
assert.deepEqual(shown(out),['Weekly · Fable','(R) 5-hour limit']);
assert.deepEqual(shown(pace),['Weekly · Fable · last known','(R) 5-hour limit'],'"last known" names the same limit');
assert.deepEqual(shown(fresh),['Weekly · Fable','5-hour limit'],'a card with every row is unchanged');
const copy=out.querySelector('.limit-row.reserved');
assert.equal(copy.attrs['aria-hidden'],'true');assert.equal(copy.inert,true);
assert.ok(!('title' in copy.attrs),'the copy has no hover text');
assert.ok(!copy.querySelectorAll('[id]').length,'the copy carries no ids');
assert.ok(!fresh.querySelector('.limit-row').classList.contains('reserved'),'the source row stays real');
again([out,pace,fresh]);

// Order follows the cards: a limit only one card shows lands straight after the row it follows there, the same on every card.
const a=card(['5-hour limit','Weekly · Fable']),b=card(['5-hour limit','Weekly · Opus']);
c.reserveLimitRows([a,b]);
assert.deepEqual(shown(a),['5-hour limit','(R) Weekly · Opus','Weekly · Fable']);
assert.deepEqual(shown(b),['5-hour limit','Weekly · Opus','(R) Weekly · Fable']);
again([a,b]);
const d=card(['Weekly · Fable']),e=card(['5-hour limit','Weekly · Fable','Weekly · Opus']);
c.reserveLimitRows([d,e]);
assert.deepEqual(shown(d),['(R) 5-hour limit','Weekly · Fable','(R) Weekly · Opus']);
again([d,e]);

// Two windows of the same name in one card are two rows: the neighbour keeps a copy of the second.
const twice=card(['Usage window','Usage window']),once=card(['Usage window']);
c.reserveLimitRows([twice,once]);
assert.deepEqual(shown(once),['Usage window','(R) Usage window']);
assert.deepEqual(shown(twice),['Usage window','Usage window']);
again([twice,once]);

// A card without a limit list (a Codex card with one window) gets a reserved one at the top of its side column.
const codex=card([],{list:false}),claude=card(['5-hour limit']);
c.reserveLimitRows([codex,claude]);
const list=codex.querySelector('.account-side').children[0];
assert.equal(list.className,'limit-rows reserved');
assert.deepEqual(shown(codex),['(R) 5-hour limit']);
again([codex,claude]);

// A neighbour losing its row takes the copies away, and the reserved list with them.
const claudeRows=claude.querySelector('.limit-rows');claudeRows.children.splice(0);
c.reserveLimitRows([codex,claude]);
assert.deepEqual(shown(codex),[]);
assert.equal(codex.querySelector('.limit-rows.reserved'),null);

// Nothing to line up: no rows anywhere.
const bare=card([]),bare2=card([]);c.reserveLimitRows([bare,bare2]);
assert.deepEqual([shown(bare),shown(bare2)],[[],[]]);
// The content observer's filter: changes made only of copies (rows, or a reserved list) are not content; anything else is.
const rowCopy=el('limit-row reserved'),listCopy=el('limit-rows reserved'),realRow=el('limit-row'),text={nodeType:3};
const rec=(add,del=[])=>({type:'childList',addedNodes:add,removedNodes:del});
assert.equal(c.contentChanged([rec([rowCopy]),rec([],[rowCopy]),rec([listCopy],[listCopy])]),false,'copies alone are not content');
assert.equal(c.contentChanged([rec([rowCopy]),rec([realRow])]),true,'a real row among copies is content');
assert.equal(c.contentChanged([rec([rowCopy],[realRow])]),true,'a mixed record is content');
assert.equal(c.contentChanged([rec([text])]),true,'a text node is content');
assert.equal(c.contentChanged([{type:'characterData',addedNodes:[],removedNodes:[]}]),true,'changed text is content');
assert.equal(c.contentChanged([rec([el('account-card')])]),true,'a re-rendered card is content');
console.log('Card row alignment: limit rows line up across cards on a shared line, and copies alone never re-fit a widget.');
