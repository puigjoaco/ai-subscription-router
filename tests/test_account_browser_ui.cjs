'use strict';
const assert=require('node:assert/strict'), fs=require('node:fs'), vm=require('node:vm');
const {webcrypto,createHash}=require('node:crypto');
const source=fs.readFileSync(require('node:path').join(__dirname,'../dashboard/static/app.js'),'utf8');
const timers=[], opens=[], locations=[];
let popup;
const context=vm.createContext({Map,Set,Uint8Array,TextEncoder,crypto:webcrypto,btoa,
  document:{getElementById(){},addEventListener(){}},
  window:{location:{origin:'http://127.0.0.1:8320'},open(...args){opens.push(args);return popup;}},
  setTimeout(fn,ms){timers.push({fn,ms});}});
vm.runInContext(source.slice(0,source.indexOf('function reasoningCell')),context);
function event(dataset={},extra={}) {
  const link={href:'https://example.org/authorize?redirect_uri=http%3A%2F%2Flocalhost%3A9000%2Fcallback#provider-fragment',
    dataset,getAttribute:()=>null};
  return {target:{closest:()=>link},button:0,prevented:false,preventDefault(){this.prevented=true;},...extra};
}
function fresh(){locations.length=0;timers.length=0;popup={closed:false,opener:{},location:{replace:url=>locations.push(url)}};}
function decode(){const url=new URL(locations[0]);assert.equal(url.origin,context.window.location.origin);return JSON.parse(Buffer.from(url.hash.split('=')[1],'base64url').toString());}
(async()=>{
  fresh();let e=event({routerProvider:'claude',routerAccount:'identity@example.org'});
  const waiting=context.openAccountPage(e);assert.equal(e.prevented,true);await waiting;
  assert.deepEqual(opens[0],['about:blank','_blank']);assert.equal(popup.opener,null);
  let marker=decode();
  assert.equal(marker.profile,createHash('sha256').update(JSON.stringify(['claude','identity@example.org'])).digest('hex'));
  assert.equal(marker.url,e.target.closest().href);assert.ok(!locations[0].includes('identity'));
  assert.equal(timers[0].ms,2000);timers[0].fn();assert.equal(locations[1],marker.url);
  fresh();e=event({routerProvider:'claude',routerAccount:'other'});await context.openAccountPage(e);
  assert.notEqual(decode().profile,marker.profile);
  fresh();e=event({routerNew:'true'});await context.openAccountPage(e);assert.equal(decode().profile,'new');
  popup.closed=true;timers[0].fn();assert.equal(locations.length,1);
  for(const extra of [{button:1},{ctrlKey:true},{shiftKey:true},{metaKey:true},{altKey:true},{defaultPrevented:true},
      {target:{closest:()=>null}}, {target:{closest:()=>({getAttribute:()=> 'true'})}}]) {
    fresh();e=event({routerNew:'true'},extra);await context.openAccountPage(e);assert.equal(e.prevented,false);assert.equal(locations.length,0);
  }
  fresh();popup=null;e=event({routerNew:'true'});await context.openAccountPage(e);assert.equal(e.prevented,false);
  fresh();context.crypto={};e=event({routerProvider:'codex',routerAccount:'a'});await context.openAccountPage(e);
  assert.equal(locations[0],e.target.closest().href);
  assert.match(context.accountBrowserAttrs('claude',{key:'stable',id:'runtime'}),/data-router-account="stable"/);
  assert.equal(context.accountBrowserAttrs('claude',{}),'data-router-new="true"');
  console.log('Account browser UI: opaque stable account markers, clean new-account markers, unmodified provider URLs, cold fallback, popup blocking, and native modified/disabled links passed');
})().catch(error=>{console.error(error);process.exitCode=1;});
