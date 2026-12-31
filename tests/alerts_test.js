const assert=require('assert'),A=require('../alerts.js');
const ALL=['offline','frozen','error','video','clock','backlog'];
const ok={status:'ok',video:{enabled:true,lost_in_a_row:0}};
const see=(b,h,t)=>A.observe(b,'e/c1','Cam 1',A.fromHealth(h),ALL,t);
// healthy: nothing
let b=A.load(null);see(b,ok,1);assert.equal(b.items.length,0);
// one slow moment is ignored, two in a row ring once, recovery ends it
see(b,{status:'stale'},2);assert.equal(A.ringing(b).length,0);
see(b,ok,3);see(b,{status:'stale'},4);assert.equal(b.items.length,0);
see(b,{status:'stale'},5);see(b,{status:'stale'},6);
assert.equal(b.items.length,1);assert.equal(b.items[0].title,'Picture frozen');assert.equal(A.ringing(b).length,1);
see(b,ok,7);assert.equal(A.ringing(b).length,0);assert.equal(A.unread(b).length,1);assert.equal(b.items[0].end,7);
// a frozen clip rings at once; silence keeps it unread; reading clears the badge; survives a reload
b=A.load(null);see(b,{status:'ok',video:{enabled:true,lost_in_a_row:1,last_error:'the picture was frozen'}},10);
assert.equal(A.ringing(b)[0].title,'Video frozen');A.silence(b);assert.equal(A.ringing(b).length,0);assert.equal(A.unread(b).length,1);
b=A.load(A.dump(b));assert.equal(A.ringing(b).length,0);A.markRead(b);assert.equal(A.unread(b).length,0);
// warnings are listed but make no sound
b=A.load(null);see(b,{status:'ok',pending_uploads:20},1);assert.equal(A.unread(b).length,1);assert.equal(A.ringing(b).length,0);
// the Pi's list: old history arrives read, a current problem rings, repeats add nothing, then it ends
const T=1.8e12,s=T/1000,old={id:'1-frozen',kind:'frozen',title:'x',text:'x',start:s-90,end:s-60},cur={id:'2-video',kind:'video',title:'Video frozen',text:'y',start:s-5,end:null};
b=A.load(null);A.merge(b,'e/c1','Cam 1',[cur,old],T);A.merge(b,'e/c1','Cam 1',[cur,old],T);
assert.equal(b.items.length,2);assert.equal(A.unread(b).length,1);
// a frozen video is listed at once but rings only when it has lasted a minute, also after a reload
assert.equal(A.ringing(b,T).length,0);assert.equal(A.ringing(b,T+54e3).length,0);assert.equal(A.ringing(b,T+55e3).length,1);
assert.equal(A.ringing(A.load(A.dump(b)),T+55e3).length,1);
// a phone whose clock is an hour slow still rings after a minute; a disconnected camera does not wait
{const p=A.load(null),slow=T-3600e3;A.merge(p,'e/c1','Cam 1',[cur],slow);assert.equal(A.ringing(p,slow+59e3).length,0);assert.equal(A.ringing(p,slow+60e3).length,1);
 A.merge(p,'e/c2','Cam 2',[{...cur,id:'9-offline',kind:'offline'}],slow);assert.equal(A.ringing(p,slow).length,1);}
A.merge(b,'e/c1','Cam 1',[{...cur,end:s},old],T);assert.equal(A.active(b).length,0);
// something that began and ended while the app was closed shows as unread
A.merge(b,'e/c1','Cam 1',[{...cur,id:'3-video',end:s},cur],T);assert.equal(A.unread(b).length,2);
// the Pi's list replaces what the app noticed itself, but not a lost connection
b=A.load(null);see(b,{status:'ok',fault:{reason:'stale'}},T);
A.observe(b,'e/c1','Cam 1',[{kind:'noconn',level:'problem',title:'n',text:'n',sure:true}],['noconn'],T);
A.merge(b,'e/c1','Cam 1',[],T);assert.deepEqual(A.active(b).map(a=>a.kind),['noconn']);
// damaged storage and size limit
assert.equal(A.load('{oops').items.length,0);
b=A.load(null);for(let i=0;i<300;i++){see(b,{status:'ok',fault:{reason:'stale'}},T+2*i);see(b,ok,T+2*i+1);}assert.equal(b.items.length,200);
console.log('alerts ok');
