/* What am I missing: pinned shows (the other two sub-capsules open the missing-episodes / missing-movies dialogs) */
let pinData=null;
function pinSeasonRow(r,x){const t=esc(JSON.stringify(r.title));const nw=new Set(r.new.filter(n=>n.s==x.s).map(n=>n.e));
 const chips=x.missing.map(m=>`<button class="mep${nw.has(m.e)?" new":""}" title="${esc((m.name?"“"+m.name+"” · ":"")+"aired "+missDate(m.date))}" onclick="missFind(${t},${x.s},${m.e})">E${p2(m.e)}</button>`).join("");
 return `<div class="mse${x.have?"":" none"}"><b>S${p2(x.s)}</b><span class="of">${x.have} / ${x.total}</span><span class="chips">${chips||"✓ Complete"}</span>${x.have<x.total&&!x.have?`<button class="btn sm" onclick="missFind(${t},${x.s})">🔍 Season</button>`:""}</div>`}
function pinCard(r){const t=esc(JSON.stringify(r.title)),k=esc(JSON.stringify(r.key));
 if(r.error)return `<div class="pcard"><div class="pnew warn">${esc(r.title)}: ${esc(r.error)} <button class="lnk" onclick="pinRemove(${k})">Unpin</button></div></div>`;
 const have=r.seasons.map(x=>"S"+p2(x.s)+" "+x.have+"/"+x.total).join(" · ");
 const news=r.new.map(n=>`<div class="pnew"><span>🆕 <b>S${p2(n.s)}E${p2(n.e)}</b>${n.name?" “"+esc(n.name)+"”":""} <small>aired ${esc(missDate(n.date))}</small></span><span class="pbt"><button class="btn go2 sm" onclick="missFind(${t},${n.s},${n.e})">⬇ Get it</button><button class="btn sm" title="Not now" onclick="pinDismiss(${k},${n.s},${n.e})">✕</button></span></div>`).join("");
 const nx=r.next?`Next: S${p2(r.next.s)}E${p2(r.next.e)} on ${esc(missDate(r.next.date))}`:(r.status=="Ended"?"Ended":"");
 return `<details class="msh pc"${r.new.length?" open":""}><summary><span class="mt">${esc(missName(r.title))}${r.year?` <small>(${r.year})</small>`:""}</span>${r.new.length?`<span class="newbadge">${r.new.length} new</span>`:""}<span class="mstat${r.status=="Running"?" run":""}">${r.status=="Running"?"● Airing":esc(r.status||"")}</span></summary>
  <div class="msb">${news}<div class="muted" style="font-size:12px;margin:2px 0 6px">You have: ${esc(have)||"none yet"}</div>${r.seasons.map(x=>pinSeasonRow(r,x)).join("")}
  <div class="mfoot"><span>${nx}</span><span style="flex:1"></span><button class="lnk" onclick="pinRemove(${k})">Unpin</button></div></div></details>`}
function pinBadge(n){["pinbadge","pinbadge2"].forEach(i=>{const b=$(i);if(!b)return;b.style.display=n?"":"none";b.textContent=n+" new"})}
async function pinsLoad(refresh){const l=$("pinlist");if(!l)return;
 try{const d=await api("/api/pins"+(refresh?"?refresh=1":""));pinData=d;pinBadge(d.new);
  $("pinsum").textContent=d.pins.length?d.pins.length+" pinned":"";
  l.innerHTML=d.pins.length?d.pins.map(pinCard).join(""):`<div class="muted">Pin a show and it will tell you when a new episode airs that you don't have yet.</div>`}
 catch(e){l.innerHTML=`<div class="warn">${esc(e.message)}</div>`}}
async function pinPost(path,body){return api("/api/pins/"+path,{method:"POST",headers:{"Content-Type":"application/json"},body:JSON.stringify(body)})}
async function pinAdd(){const v=$("pinin").value.trim();if(!v)return;const names=missNames||[];
 const hit=names.find(n=>n.toLowerCase()==v.toLowerCase())||names.find(n=>n.toLowerCase().includes(v.toLowerCase()))||v;
 try{await pinPost("add",{name:hit});$("pinin").value="";await pinsLoad()}catch(e){alert(e.message)}}
async function pinRemove(k){try{await pinPost("remove",{key:k});pinsLoad()}catch(e){alert(e.message)}}
async function pinDismiss(k,s,e){try{await pinPost("dismiss",{key:k,s,e});pinsLoad()}catch(x){alert(x.message)}}
async function missSummary(){try{const d=await api("/api/missing");const r=d.result;if(!r)return;
 const hid=new Set(d.hidden||[]);const g=r.shows.filter(x=>!hid.has(x.key)&&x.missing);
 $("epsum").textContent=g.reduce((a,x)=>a+x.missing,0)+" missing in "+g.length+" shows"}catch(e){}}
function missHubInit(){const p=localStorage.subPins;if(p=="0")$("subpins").open=false;pinsLoad();missSummary();setInterval(pinsLoad,10*60*1000)}
