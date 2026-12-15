 return["📁 Other","kot"]}
async function torrents(){
 let d;try{d=await api("/api/torrents")}catch(e){return}
 tors=new Map(d.torrents.map(t=>[t.name,t]));window._lastTorD=d;renderDl(d);
 checkInPlex(d.torrents.filter(t=>t.complete).sort((x,y)=>(y.added||0)-(x.added||0)).slice(0,80).map(t=>t.name))}
function renderDl(d){
 const allActive=d.torrents.filter(t=>!t.complete),active=allActive.filter(t=>t.mine!==false),others=allActive.filter(t=>t.mine===false);
 const running=active.filter(t=>t.active),paused=active.filter(t=>!t.active);
 const shown=showPaused?active:running;let html="";
 if(d.waiting.length)html+=`<div class="muted">⏳ Waiting for the seedbox to pick up: ${d.waiting.map(esc).join(", ")}</div>`;
 if(active.length){html+=`<div class="dlh">⬇ Downloading on seedbox</div>`+(shown.length?"":'<div class="muted">Nothing downloading right now.</div>')+
  shown.map(t=>`<div class="tor"><span class="nm" title="${esc(t.name)}">${esc(t.name)}<span class="muted cmeta">${fmt(t.size)}${t.down_rate?" · "+fmt(t.down_rate)+"/s":""}${t.active?"":" · paused"}</span></span>
   <div class="bar"><div style="width:${t.pct}%"></div></div><span class="badge dl">⬇ ${Math.round(t.pct)}%</span></div>`).join("")+
  (paused.length?`<div class="link" onclick="showPaused=!showPaused;torrents()">${showPaused?"Hide":"Show"} ${paused.length} paused</div>`:"")}
 try{
 const crowd=localStorage.crowdOff?[]:d.torrents.filter(t=>t.mine===false).sort((x,y)=>(y.added||0)-(x.added||0)||(x.complete-y.complete));
 window._crowd=crowd;
 if(crowd.length){const nNew=crowd.filter(t=>t.added&&Date.now()/1000-t.added<86400).length,oRun=crowd.filter(t=>!t.complete&&t.active).length;
  const f=localStorage.crowdF||"all",cnt={};crowd.forEach(t=>{const k=crowdKind(t.name)[1];cnt[k]=(cnt[k]||0)+1});
  const chips=[["all","All",crowd.length],["kmv","🎬 Movies",cnt.kmv],["ktv","📺 TV",cnt.ktv],["kan","🍥 Anime",cnt.kan],["kmu","🎵 Music",cnt.kmu],["kot","📁 Other",cnt.kot]].filter(c=>c[2]);
  const q=(window._crowdQ||"").toLowerCase().split(/\s+/).filter(Boolean),norm=n=>n.toLowerCase().replace(/[._]+/g," ");
  const flt=crowd.filter(t=>(f=="all"||crowdKind(t.name)[1]==f)&&q.every(w=>norm(t.name).includes(w)||(t.who||"").toLowerCase()==w)),list=flt.slice(0,window._crowdAll||q.length?300:12);
  html+=`<details class="cap crowd"${localStorage.crowdOpen?" open":""} ontoggle="localStorage.crowdOpen=this.open?1:''"><summary><span class="ct">👥 On this seedbox</span><span class="muted"> what others are adding${nNew?` · <b>${nNew} new today</b>`:""}${oRun?` · ${oRun} downloading`:""}</span><span class="crowdx" title="Turn this off (you can turn it back on in ⚙ Settings)" onclick="event.preventDefault();event.stopPropagation();localStorage.crowdOff='1';torrents()">✕</span></summary>`+
  `<div class="cchips">${chips.map(c=>`<button class="cchip${f==c[0]?" on":""}" onclick="localStorage.crowdF='${c[0]}';torrents()">${c[1]} <span>${c[2]}</span></button>`).join("")}<input id="crowdq" class="crowdq" placeholder="🔍 Search..." value="${esc(window._crowdQ||"")}" oninput="window._crowdQ=this.value;clearTimeout(window._cqT);window._cqT=setTimeout(torrents,200)" autocomplete="off"></div>`+
  (q.length&&!flt.length?'<div class="muted" style="padding:6px 0">Nothing matches.</div>':"")+
  list.map(t=>{const i=crowd.indexOf(t),k=crowdKind(t.name);const st=t.complete?'<span class="badge done">✓ ready</span>':`<span class="badge dl">⬇ ${Math.round(t.pct)}%</span>`;
   const when=t.added?ago(new Date(t.added*1000)):"";
   const hp=inPlex[t.name];
   return `<div class="crow"><span class="who" title="Their folder">${esc(t.who||"?")}</span><span class="kind ${k[1]}">${k[0]}</span>`+
    `<span class="nm" title="${esc(t.name)}">${esc(t.name)}<span class="muted cmeta">${fmt(t.size)}${when?" · "+when:""}</span></span>${hp&&t.complete?haveBadge(t.name):st}`+
    `<span class="cbtns">`+(t.ftp_dir?`<button class="btn sm" title="Show it in the seedbox list" onclick="load(${esc(JSON.stringify(t.ftp_dir))})">Open</button>`:"")+
    (t.ftp_path&&t.complete?`<button class="btn sm cget${haveDim(t.name)?" dim":""}" title="${haveDim(t.name)?haveTip(t.name,"Copy"):"Copy it to your Plex PC"}" onclick="crowdGet(${i})">Get</button>`:"")+`</span></div>`}).join("")+
  (flt.length>12?`<div class="link" onclick="window._crowdAll=!window._crowdAll;torrents()">${window._crowdAll?"Show fewer":"Show all "+flt.length}</div>`:"")+`</details>`}
 const recent=d.torrents.filter(t=>t.mine!==false&&t.complete).sort((x,y)=>(y.added||0)-(x.added||0)).slice(0,window._recAll?40:6);
 window._recent=recent;
 if(recent.length){const nMine=d.torrents.filter(t=>t.mine!==false&&t.complete).length;html+=`<details class="cap mineRec"${localStorage.mineOpen?" open":""} ontoggle="localStorage.mineOpen=this.open?1:''"><summary><span class="ct">✨ Your recent downloads</span><span class="muted"> · ${nMine} finished, newest first</span></summary>`+recent.map((t,i)=>{const k=crowdKind(t.name),when=t.added?ago(new Date(t.added*1000)):"";
   return `<div class="crow mine"><span class="kind ${k[1]}">${k[0]}</span><span class="nm" title="${esc(t.name)}">${esc(t.name)}<span class="muted cmeta">${fmt(t.size)}${when?" · "+when:""}</span></span>${haveBadge(t.name)||'<span class="badge done">✓ ready</span>'}`+
   `<span class="cbtns">`+(t.ftp_dir?`<button class="btn sm" title="Show it in Seedbox files" onclick="load(${esc(JSON.stringify(t.ftp_dir))})">Open</button>`:"")+
   (t.ftp_path?`<button class="btn sm cget${haveDim(t.name)?" dim":""}" title="${haveDim(t.name)?haveTip(t.name,"Copy"):"Copy it to your Plex PC"}" onclick="crowdGet(${i},'r')">Get</button>`:"")+`</span></div>`}).join("")+
  (d.torrents.filter(t=>t.mine!==false&&t.complete).length>6?`<div class="link" onclick="window._recAll=!window._recAll;torrents()">${window._recAll?"Show fewer":"Show more"}</div>`:"")+`</details>`}
 }catch(e){console.error("seedbox feed",e)}
 if(!d.available&&d.error)html+=`<div class="muted">Download progress unavailable: ${esc(d.error)}</div>`;
 const ae=document.activeElement,cqF=ae&&ae.id=="crowdq",cqS=cqF?[ae.selectionStart,ae.selectionEnd]:null;
 $("dlpanel").innerHTML=html;
 if(cqF&&$("crowdq")){const c=$("crowdq");c.focus();try{c.setSelectionRange(cqS[0],cqS[1])}catch(_){}}renderRows();hub();
}
function hub(){
 const run=lastJobs.filter(j=>j.status=="running"||j.status=="queued");
 const dl=[...tors.values()].filter(t=>!t.complete&&t.active&&t.mine!==false);
 // grabs: from the moment Get is clicked until the copy to Plex is done
 const g=lastAutos.filter(a=>a.status=="downloading"||a.status=="copying");
 const gReady=g.filter(a=>a.status=="downloading"&&a.pct>=100),gWait=g.filter(a=>a.status=="downloading"&&(a.pct==null||a.pct<100));
 const cpOn=run.length>0||gReady.length>0,dlOn=!cpOn&&(dl.length>0||gWait.length>0);
 const m=$("mid");m.classList.toggle("cp",cpOn);m.classList.toggle("dl",dlOn);m.classList.toggle("flowing",cpOn);
 let h="";
 if(run.length){const tot=run.reduce((a,j)=>a+(j.bytes_total||0),0),done=run.reduce((a,j)=>a+(j.bytes_done||0),0),pct=tot?Math.round(100*done/tot):0;
  const cur=run.find(j=>j.current);h=`<b>🚚 Copying to Plex ${pct}%</b>${cur?esc(cur.current).slice(0,40):""}<div class="bar"><div style="width:${pct}%"></div></div>`}
 else if(gReady.length){h=`<b>📦 Downloaded!</b>Getting the copy to Plex ready...`}
 else if(!dl.length&&gWait.length){const a=gWait[0];h=`<b>⬇ ${a.pct!=null?"Seedbox downloading "+a.pct+"%":"Sending to the seedbox..."}</b>${esc(a.name).slice(0,40)}<div class="bar"><div style="width:${a.pct||0}%"></div></div>`}
 else if(dl.length){const rate=dl.reduce((a,t)=>a+(t.down_rate||0),0),sz=dl.reduce((a,t)=>a+t.size,0),dn=dl.reduce((a,t)=>a+t.size*t.pct/100,0),pct=sz?Math.round(100*dn/sz):0;
  h=`<b>⬇ Seedbox downloading ${pct}%</b>${dl.length} item${dl.length>1?"s":""}${rate?" · "+fmt(rate)+"/s":""}<div class="bar"><div style="width:${pct}%"></div></div>`}
 $("hubmsg").innerHTML=h;
 const cpPct=run.length?(()=>{const t=run.reduce((a,j)=>a+(j.bytes_total||0),0),d=run.reduce((a,j)=>a+(j.bytes_done||0),0);return t?Math.round(100*d/t):0})():0;
 // The Now bar only follows what you started here (Get, or copies). Other downloads on the seedbox show in the Seedbox panel.
 const mine=gWait.filter(a=>a.pct!=null),dlPct=mine.length?Math.round(mine.reduce((x,a)=>x+a.pct,0)/mine.length):null;
 hubLabel=run.length?["Moving to server",cpPct+"%"]:gReady.length?["Getting ready","to move"]:gWait.length?(dlPct==null?["Sending to","seedbox"]:["Downloading to seedbox",dlPct+"%"]):null;
 const nowName=(run.find(j=>j.current)||{}).current||(g[0]||{}).name||"";
 const nw=$("now"),isCp=run.length>0||gReady.length>0;nw.classList.toggle("live",!!hubLabel);nw.classList.toggle("cp",!!hubLabel&&isCp);nw.classList.toggle("dl",!!hubLabel&&!isCp);
 if(hubLabel){nw.style.display="block";$("nowmini").innerHTML=`<span class="dot"></span>${esc(hubLabel[0])}${hubLabel[1]=="to move"?"":" "+esc(hubLabel[1])}<span class="nm">${esc(nowName)}</span>`;
  $("nowline").firstElementChild.style.width=(run.length?cpPct:gReady.length?100:(dlPct??8))+"%"}
 updateGo();
}
async function openConfirm(){
 if(!folder){alert("No available drive for this library.");return}
 const subfolder=subPath(),paths=[...picked.keys()];
 const q=new URLSearchParams({library:lib.name,folder,subfolder});paths.forEach(p=>q.append("path",p));
 let chk;try{chk=await api("/api/check?"+q)}catch(e){alert(e.message);return}
 pendingCheck={paths,subfolder};
 $("mfrom").innerHTML=paths.map(p=>`<div>${tors.get(p.split("/").pop())?"🎞":"📄"} ${esc(p.split("/").pop())}</div>`).join("");
 $("mto").innerHTML=`<div>${libEmoji(lib.name)} <b>${esc(lib.name)}</b></div><div style="font-family:Consolas,monospace;margin-top:6px;word-break:break-all">${esc(chk.dest)}</div><div class="muted" style="margin-top:6px">${fmt(chk.free)} free on this drive</div>`;
 const ex=chk.items.filter(i=>i.exists);
 $("mwarn").innerHTML=ex.length?`<div class="warn" style="margin-bottom:8px">⚠ Already on the Plex PC (will be skipped, not overwritten): ${ex.map(i=>esc(i.target)).join(", ")}</div>`:"";
 $("modal").classList.add("show");
}
function closeConfirm(){$("modal").classList.remove("show")}
async function doCopy(){
 const {paths,subfolder}=pendingCheck;$("mgo").disabled=true;
 try{await api("/api/copy",{method:"POST",headers:{"Content-Type":"application/json"},body:JSON.stringify({library:lib.name,folder,subfolder,paths})});
  picked.clear();closeConfirm();renderRows();jobs();
 }catch(e){alert(e.message)}finally{$("mgo").disabled=false}
}
function baseName(p){p=String(p||"").replace(/[\\/]+$/,"");return p.split(/[\\/]/).pop()||p}
function jobNames(j,badge){const n=(j.items||[]).map(baseName);
 const first=`<div class="h"><div class="jname" title="${esc(n.join("\n"))}">${n.length?esc(n[0]):esc(j.library)}</div>${badge||""}</div>`;
 if(n.length==1)return first;
 return `${first}<details class="jmore" data-m="${j.id}" ${openM.has(j.id)?"open":""} ontoggle="this.open?openM.add(this.dataset.m):openM.delete(this.dataset.m)"><summary class="muted">and ${n.length-1} more</summary><ul>${n.slice(1).map(x=>`<li>${esc(x)}</li>`).join("")}</ul></details>`}
function plexScanLine(j){const s=j.plex_scan;if(!s)return"";
 const cls=s.ok===true?"ok":s.ok===false?"bad":"wait",ic=s.ok===true?"📺":s.ok===false?"⚠️":"⏳";
 return `<div class="pscan ${cls}">${ic} ${esc(s.msg)}${s.ok!==null&&j.status=="done"?` <button class="btn mini" onclick="plexRescan('${j.id}')">${s.ok?"Scan again":"Try again"}</button>`:""}</div>`}
async function plexRescan(id){try{await api("/api/jobs/"+id+"/plex_scan",{method:"POST"})}catch(e){}jobs();setTimeout(jobs,2500)}
async function jobs(){
 let d;try{d=await api("/api/jobs")}catch(e){return}
 lastJobs=d.jobs;renderNow();
 try{pinJobsWatch(d.jobs)}catch(e){}
 hub();
 if(!d.jobs.length)return;
 $("jobs").innerHTML=d.jobs.map(j=>{const pct=j.status=="done"?100:(j.bytes_total?Math.min(100,j.bytes_done/j.bytes_total*100):0);
  const n=j.items.length,err=j.status=="error"?(j.log.filter(l=>/ERROR:/.test(l)).pop()||"").replace(/^.*?ERROR:\s*/,""):"";
  const badge=`<span class="badge ${j.status=="done"?"done":j.status=="error"?"err":j.status=="running"?"inplex":""}">${{queued:"Waiting",running:`Copying ${pct.toFixed(0)}%`,done:"✓ Done",error:"⚠ Problem"}[j.status]||esc(j.status)}</span>`;
  const size=j.status=="done"?`${fmt(j.bytes_total)} copied`:j.status=="queued"?"Waiting to start":`${fmt(j.bytes_done)} of ${fmt(j.bytes_total)}`;
  return `<div class="job ${esc(j.status)}">${jobNames(j,badge)}
  <div class="jmeta" title="${esc(j.dest)}"><span>${libEmoji(j.library)} ${esc(j.library)}${n>1?` · ${n} items`:""}</span><span>→</span><span class="jp"><bdi dir="ltr">${esc(j.dest)}</bdi></span></div>
  ${j.status=="running"&&j.current&&!(n==1&&baseName(j.current)==baseName(j.items[0]))?`<div class="jnow" title="${esc(j.current)}">Now: ${esc(baseName(j.current))}</div>`:""}
  <div class="bar"><div style="width:${pct}%"></div></div>
  ${err?`<div class="jerr">⚠ ${esc(err)}</div>`:""}
  ${plexScanLine(j)}
  <div class="jfoot"><span>${size}</span><details data-j="${j.id}" ${openJ.has(j.id)?"open":""} ontoggle="this.open?openJ.add(this.dataset.j):openJ.delete(this.dataset.j)"><summary>${openJ.has(j.id)?"Hide log ▴":"Show log ▾"}</summary><pre>${esc(j.log.join("\n"))}</pre></details></div></div>`}).join("");
}
