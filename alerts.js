/* The alert list behind the bell. Pure logic, no page access, so tests/alerts_test.js can run it in Node. */
(function(root){
  var MAX=200, KEEP=30*86400e3;
  var WAIT=60e3;      // a frozen video sounds the alarm only after this long, as most are saved on a retry
  var KIND={offline:'offline',skipped_no_frame:'offline',error:'error'};      // any other fault is a frozen picture
  var TITLE={offline:'Camera disconnected',frozen:'Picture frozen',error:'Pictures cannot be saved'};
  var TEXT={offline:'The camera is not connected to the Raspberry Pi.',frozen:'The camera is not sending new pictures.',
            error:'A picture could not be processed or written to the SD card.'};

  function load(raw){
    try{
      var b=JSON.parse(raw);
      if(b&&Array.isArray(b.items)&&b.seeded)return {items:b.items,seeded:b.seeded,wait:{}};
    }catch(e){}
    return {items:[],seeded:{},wait:{}};
  }
  function dump(b){return JSON.stringify({items:b.items,seeded:b.seeded});}
  function tidy(b,now){
    b.items=b.items.filter(function(a){return !a.end||now-a.end<KEEP;}).sort(function(x,y){return y.start-x.start;}).slice(0,MAX);
  }

  /* Problems visible in a camera's /health reply; used while the Pi keeps no alert list of its own. */
  function fromHealth(h){
    var out=[],k=h.fault?(KIND[h.fault.reason]||'frozen'):h.status==='offline'?'offline':h.status==='stale'?'frozen':null;
    if(k)out.push({kind:k,title:TITLE[k],text:TEXT[k],level:'problem',sure:!!h.fault});
    var v=h.video;
    if(v&&v.enabled&&v.lost_in_a_row>0){
      out.push({kind:'video',level:'problem',sure:true,title:/frozen/.test(v.last_error||'')?'Video frozen':'Video not recorded',
                text:'The last video was not saved'+(v.last_error?': '+v.last_error:'')+'.'});
    }
    if(h.ntp_synced===false)out.push({kind:'clock',level:'warning',title:'Pi clock not synchronised',text:'Picture times may be wrong. Check the internet connection.'});
    if(h.pending_uploads>=12)out.push({kind:'backlog',level:'warning',sure:true,title:'Uploads are behind',text:'Pictures are safe on the Pi but are not reaching Google Drive.'});
    return out;
  }

  /* What this app sees for itself. A problem must be seen twice running unless it is `sure`. */
  function observe(b,src,where,found,kinds,now){
    kinds.forEach(function(kind){
      var c=found.find(function(f){return f.kind===kind;}),w=src+'|'+kind;
      var open=b.items.find(function(a){return a.src===src&&a.kind===kind&&a.local&&!a.end;});
      if(!c){delete b.wait[w];if(open)open.end=now;return;}
      if(open){open.title=c.title;open.text=c.text;return;}
      b.wait[w]=(b.wait[w]||0)+1;
      if(!c.sure&&b.wait[w]<2)return;
      delete b.wait[w];
      b.items.push({key:w+'|'+now,src:src,where:where,kind:kind,level:c.level,title:c.title,text:c.text,start:now,end:null,read:false,local:true});
    });
    tidy(b,now);
  }

  /* The list the Pi keeps: includes what happened while this app was closed. */
  function merge(b,src,where,list,now){
    var first=!b.seeded[src],have={};
    list.forEach(function(s){
      var key=src+'|pi|'+s.id,a=b.items.find(function(x){return x.key===key;});
      have[key]=1;
      if(!a){
        if(s.end&&now-s.end*1000>=KEEP)return;
        a={key:key,src:src,where:where,kind:s.kind,level:s.level||'problem',start:s.start*1000,seen:now,read:first&&!!s.end};
        b.items.push(a);
      }
      a.title=s.title;a.text=s.text;a.end=s.end?s.end*1000:null;
    });
    b.items.forEach(function(a){
      if(a.src===src&&!a.end&&a.kind!=='noconn'&&!have[a.key])a.end=now;      // replaced by the Pi's own entry, or forgotten by it
    });
    b.seeded[src]=1;
    tidy(b,now);
  }

  function active(b){return b.items.filter(function(a){return !a.end;});}
  function unread(b){return b.items.filter(function(a){return !a.read;});}
  /* Still being retried. Also timed from when the app first saw it, in case the phone's clock is wrong. */
  function waiting(a,now){return a.kind==='video'&&!a.local&&now-a.start<WAIT&&now-(a.seen||0)<WAIT;}
  function ringing(b,now){return b.items.filter(function(a){return !a.end&&!a.read&&!a.quiet&&a.level==='problem'&&!waiting(a,now);});}
  function markRead(b){b.items.forEach(function(a){a.read=true;});}
  function silence(b,now){ringing(b,now).forEach(function(a){a.quiet=true;});}

  var api={load:load,dump:dump,fromHealth:fromHealth,observe:observe,merge:merge,active:active,unread:unread,ringing:ringing,markRead:markRead,silence:silence};
  if(typeof module!=='undefined'&&module.exports)module.exports=api;else root.AlertBook=api;
})(this);
