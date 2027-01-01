/* What am I missing: pinned shows (the other two sub-capsules open the missing-episodes / missing-movies dialogs) */
let pinData=null,pinLast="";
/* which show / season dropdowns are open: kept only while the section stays open, so a refresh never snaps them shut */
let pinOpenSt={};
function pinTog(id,el){if(el.isConnected)pinOpenSt[id]=el.open}
function pinIsOpen(id,dflt){return id in pinOpenSt?pinOpenSt[id]:dflt}
function pinSeasonRow(r,x){const t=esc(JSON.stringify(r.title));const sq=(r.squares||[]).find(q=>q.s==x.s);const eps=sq?sq.eps:[];
 const L={have:"in Plex",miss:"missing",new:"NEW, not in Plex",up:"not aired yet"};
 const cells=eps.map(m=>{const tip=`E${p2(m.e)}${m.n?" “"+m.n+"”":""} · ${L[m.st]}${m.d?" · "+missDate(m.d):""}`;
  return m.st=="have"||m.st=="up"?`<span class="sq ${m.st}" title="${esc(tip)}"><i>${m.e}</i></span>`:`<button class="sq ${m.st}" title="${esc(tip+" · tap to search")}" onclick="missFind(${t},${x.s},${m.e})"><i>${m.e}</i></button>`}).join("");
 const out=eps.filter(m=>m.st=="miss"||m.st=="new").length,pack=!x.have&&out?`<button class="btn sm sqpack" title="Search for the whole season as one download" onclick="missFind(${t},${x.s})">🔍 Search full season</button>`:"";
 const nn=eps.filter(m=>m.st=="new").length,up=eps.filter(m=>m.st=="up").length;
 const sid=r.key+"|"+x.s;return `<details class="psn"${pinIsOpen(sid,nn>0)?" open":""} ontoggle="pinTog(${esc(JSON.stringify(sid))},this)"><summary><b>Season ${x.s}</b><span class="of">${x.have} / ${x.total}${up?` · ${up} to air`:""}</span>${nn?`<span class="newbadge">${nn} new</span>`:""}</summary><div class="sqs">${cells}${pack}</div></details>`}
function pinCard(r){const t=esc(JSON.stringify(r.title)),k=esc(JSON.stringify(r.key));
 if(r.error)return `<div class="pcard"><div class="pnew warn">${esc(r.title)}: ${esc(r.error)} <button class="lnk" onclick="pinRemove(${k},${t})">Unpin</button></div></div>`;
 const have=r.seasons.map(x=>"S"+p2(x.s)+" "+x.have+"/"+x.total).join(" · ");
 const news=r.new.map(n=>`<div class="pnew"><span>🆕 <b>S${p2(n.s)}E${p2(n.e)}</b>${n.name?" “"+esc(n.name)+"”":""} <small>aired ${esc(missDate(n.date))}</small></span><span class="pbt"><button class="btn go2 sm" onclick="missFind(${t},${n.s},${n.e})">⬇ Get it</button><button class="btn sm" title="Not now" onclick="pinDismiss(${k},${n.s},${n.e})">✕</button></span></div>`).join("");
 const nx=r.next?`Next: S${p2(r.next.s)}E${p2(r.next.e)} on ${esc(missDate(r.next.date))}`:(r.status=="Ended"?"Ended":"");
 return `<details class="msh pc"${pinIsOpen(r.key,false)?" open":""} ontoggle="pinTog(${esc(JSON.stringify(r.key))},this)"><summary><span class="mt">${esc(missName(r.title))}${r.year?` <small>(${r.year})</small>`:""}</span>${r.new.length?`<span class="newbadge">${r.new.length} new</span>`:""}<span class="mstat${r.status=="Running"?" run":""}">${r.status=="Running"?"● Airing":esc(r.status||"")}</span><button class="btn sm" title="Hide until new episodes air, then pin it again" onclick="event.preventDefault();event.stopPropagation();pinOff(${k},true)">🌙 Offseason</button><button class="btn sm" title="Stop following this show" onclick="event.preventDefault();event.stopPropagation();pinRemove(${k},${t})">Unpin</button></summary>
  <div class="msb">${news}<div class="sqleg"><span class="a">in Plex</span><span class="b">missing</span><span class="c">new</span><span class="d">not aired</span></div><div class="muted" style="font-size:12px;margin:0 0 4px">Tap a red or orange square to search for that episode.</div><div class="muted" style="font-size:12px;margin:2px 0 4px">Tap a season to see each episode.</div>${(r.squares||[]).map(q=>r.seasons.find(x=>x.s==q.s)||{s:q.s,have:0,total:q.eps.length,missing:[]}).map(x=>pinSeasonRow(r,x)).join("")}
  <div class="mfoot"><span>${nx}</span></div></div></details>`}
/* shows on offseason: hidden until a new episode airs, listed here so they can be brought back early */
function pinOffList(off){if(!off.length)return "";
 return `<details class="poff"${pinIsOpen("offseason",false)?" open":""} ontoggle="pinTog('offseason',this)"><summary>🌙 Offseason (${off.length})</summary><div class="muted">These pin themselves again when a new episode airs.</div>${off.map(o=>{const t=esc(JSON.stringify(o.title)),k=esc(JSON.stringify(o.key));return `<div class="poffrow"><span>${esc(missName(o.title))}</span><button class="btn sm" onclick="pinOff(${k},false)">Pin now</button><button class="btn sm" onclick="pinRemove(${k},${t})">Unpin</button></div>`}).join("")}</details>`}
function pinRender(){const d=pinData;$("pinsum").textContent=d.pins.length?d.pins.length+" pinned":"";
 const off=d.offseason||[];
 $("pinlist").innerHTML=(d.pins.map(pinCard).join("")+pinOffList(off))||`<div class="muted">Pin a show and it will tell you when a new episode airs that you don't have yet.</div>`}
/* every time the section is opened, all shows start collapsed */
function pinCollapse(){pinOpenSt={};if(pinData)pinRender()}
function pinBadge(n){["pinbadge","pinbadge2"].forEach(i=>{const b=$(i);if(!b)return;b.style.display=n?"":"none";b.textContent=n+" new"})}
async function pinsLoad(refresh){const l=$("pinlist");if(!l)return;
 try{const d=await api("/api/pins"+(refresh?"?refresh=1":""));pinData=d;pinBadge(d.new);
  const sig=JSON.stringify(d);if(sig==pinLast&&l.children.length)return;pinLast=sig;
  pinRender()}
 catch(e){l.innerHTML=`<div class="warn">${esc(e.message)}</div>`}}
async function pinPost(path,body){return api("/api/pins/"+path,{method:"POST",headers:{"Content-Type":"application/json"},body:JSON.stringify(body)})}
async function pinAdd(){const v=$("pinin").value.trim();if(!v)return;const names=missNames||[];
 const hit=names.find(n=>n.toLowerCase()==v.toLowerCase())||names.find(n=>n.toLowerCase().includes(v.toLowerCase()))||v;
 try{await pinPost("add",{name:hit});$("pinin").value="";await pinsLoad()}catch(e){alert(e.message)}}
async function pinRemove(k,t){if(!confirm("Unpin "+missName(t)+"?"))return;try{await pinPost("remove",{key:k});pinsLoad()}catch(e){alert(e.message)}}
async function pinOff(k,on){try{await pinPost("offseason",{key:k,on});pinsLoad()}catch(e){alert(e.message)}}
async function pinDismiss(k,s,e){try{await pinPost("dismiss",{key:k,s,e});pinsLoad()}catch(x){alert(x.message)}}
async function missSummary(){try{const d=await api("/api/missing");const r=d.result;if(!r)return;
 const hid=new Set(d.hidden||[]);const g=r.shows.filter(x=>!hid.has(x.key)&&x.missing);
 $("epsum").textContent=g.reduce((a,x)=>a+x.missing,0)+" missing in "+g.length+" shows"}catch(e){}}
function missHubInit(){const p=localStorage.subPins;if(p=="0")$("subpins").open=false;pinsLoad(true);missSummary();setInterval(()=>pinsLoad(true),5*60*1000);document.addEventListener("visibilitychange",()=>{if(!document.hidden)pinsLoad(true)})}
/* when a copy finishes (or Plex has had a moment to scan it), look at Plex again so the pinned squares flip to "in Plex" */
let pinSeen=null;
function pinJobsWatch(js){const done=new Set(js.filter(j=>j.status=="done").map(j=>j.id));
 if(pinSeen){let fresh=false;done.forEach(i=>{if(!pinSeen.has(i))fresh=true});if(fresh){setTimeout(()=>pinsLoad(true),3000);setTimeout(()=>pinsLoad(true),60000)}}
 pinSeen=done}
