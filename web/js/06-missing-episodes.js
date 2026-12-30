let miss=null,missHidden=[],missT=0,missOnly=null,missSt={};
const p2=n=>String(n).padStart(2,"0");
function missName(t){return String(t).replace(/\s*\((19|20)\d{2}\)\s*$/,"")}
let missNames=null;
async function missLoadNames(){if(missNames)return;try{const d=await api("/api/missing/shows");missNames=d.shows;$("mshows").innerHTML=missNames.map(n=>`<option value="${esc(n)}">`).join("")}catch(e){}}
function missPick(){const v=$("mshow").value.trim();if(!v){$("mshow").focus();return}
 const hit=(missNames||[]).find(n=>n.toLowerCase()==v.toLowerCase())||(missNames||[]).find(n=>n.toLowerCase().includes(v.toLowerCase()));missShow(hit||v)}
async function openMissing(){missOnly=null;$("mmodal").classList.add("show");missLoadNames();await missLoad()}
function closeMissing(){$("mmodal").classList.remove("show");clearTimeout(missT)}
async function missLoad(){clearTimeout(missT);
 try{const d=await api("/api/missing");miss=d.result;missHidden=d.hidden||[];missSt=d.status;missRender();
  if(d.status.running&&$("mmodal").classList.contains("show"))missT=setTimeout(missLoad,1500)}
 catch(e){$("mbody").innerHTML=`<div class="mempty">${esc(e.message)}</div>`}}
async function missRun(){missOnly=null;try{const d=await api("/api/missing/run",{method:"POST"});missSt=d.status;missRender();missT=setTimeout(missLoad,1200)}catch(e){alert(e.message)}}
async function missShow(name){missOnly={loading:name};$("mmodal").classList.add("show");$("mshow").value=name;missLoadNames();missRender();
 try{const d=await api("/api/missing/show?name="+encodeURIComponent(name));missOnly=d.result}catch(e){missOnly={error:e.message}}
 if(!miss){try{const d=await api("/api/missing");miss=d.result;missHidden=d.hidden||[];missSt=d.status}catch(e){}}
 missRender()}
async function missHide(k,unhide){try{const d=await api("/api/missing/hide",{method:"POST",headers:{"Content-Type":"application/json"},body:JSON.stringify({key:k,unhide:!!unhide})});missHidden=d.hidden;missRender()}catch(e){alert(e.message)}}
// Inline "Find": torrent results open right under the row, so the Missing list stays put.
const inl={};let inlN=0;
function inlEsc(k){return esc(JSON.stringify(k))}
function inlBody(k){const v=inl[k];if(!v)return "";
 if(v.err)return `<div class="warn" style="padding:6px">${esc(v.err)}</div>`;
 if(v.busy&&!v.res.length)return `<div class="muted" style="padding:6px">🔎 Searching ${esc(v.q)}… ${esc(v.note||"")}</div>`;
 if(!v.res.length)return `<div class="muted" style="padding:6px">Nothing found for “${esc(v.q)}”. ${esc(v.note||"")}</div>`;
 return `<div class="muted" style="padding:2px 6px;font-size:12px">${v.busy?"Still searching… ":""}Results for “${esc(v.q)}” (top ${Math.min(v.res.length,10)} of ${v.res.length})</div>`+v.res.slice(0,10).map((r,i)=>`<div class="inlr"><span class="tt" title="${esc(r.title)}">${esc(r.title)}</span><span class="muted">${fmt(r.size)}</span><span class="seed">▲${r.seeders}</span><button class="btn sm iget" onclick="grab(${i},inl[${inlEsc(k)}].res)" ${grabAttr(r.url)}</button></div>`).join("")}
function inlHtml(k){const v=inl[k];return v?`<div class="inlp" id="inl${v.id}"><button class="inlx" onclick="inlClose(${inlEsc(k)})">✕ close</button>${inlBody(k)}</div>`:""}
function inlPaint(k){const v=inl[k],e=v&&$("inl"+v.id);if(e)e.innerHTML=`<button class="inlx" onclick="inlClose(${inlEsc(k)})">✕ close</button>`+inlBody(k)}
function inlClose(k){const v=inl[k];if(!v)return;const e=$("inl"+v.id);delete inl[k];if(e)e.remove()}
async function inlFind(k,q,cat,rerender){
 if(inl[k]&&inl[k].q==q){inlClose(k);return}
 inlClose(k);const v=inl[k]={id:++inlN,q,res:[],busy:true,note:""};
 // Slot the panel in under the clicked row: redrawing the whole list would fold open sections and jump.
 const row=window.event&&event.target.closest&&event.target.closest(".ffilm,.fseq,.mse");
 if(row)row.insertAdjacentHTML("afterend",inlHtml(k));else rerender();
 if(indexers===null){try{indexers=(await api("/api/indexers")).indexers}catch(e){indexers=[]}}
 const ixs=indexers.length>1?indexers:[{id:"",name:"your trackers"}];let errs=[];
 await Promise.all(ixs.map(async i=>{try{const d=await api("/api/search?"+new URLSearchParams({q,cat,indexer:i.id}));if(inl[k]!==v)return;v.res=v.res.concat(d.results).sort((a,b)=>b.seeders-a.seeders||(b.grabs||0)-(a.grabs||0));inlPaint(k)}catch(e){errs.push(e.message)}}));
 if(inl[k]!==v)return;v.busy=false;if(errs.length)v.note=errs[0];inlPaint(k)}
function missFindQ(t,s,e){return missName(t)+" S"+p2(s)+(e?"E"+p2(e):"")}
function missFindIn(t,s,e){inlFind("e:"+t+":"+s,missFindQ(t,s,e),"tv",missRender)}
function missFind(t,s,e){closeMissing();const st=colState();if(st.find)toggleCol("find");
 const i=libForCat("tv");if(i>=0&&libs[i]!==lib)pickLib(i);
 $("q").value=missName(t)+" S"+p2(s)+(e?"E"+p2(e):"");$("qcat").value="tv";doSearch();$("findpane").scrollIntoView({behavior:"smooth",block:"start"})}
function missAgo(t){const m=Math.round((Date.now()/1000-t)/60);return m<1?"just now":m<60?m+" min ago":m<1440?Math.round(m/60)+" h ago":Math.round(m/1440)+" days ago"}
function missDate(d){if(!d)return"";const x=new Date(d+"T12:00:00");return x.toLocaleDateString(undefined,{month:"short",day:"numeric",year:x.getFullYear()==new Date().getFullYear()?undefined:"numeric"})}
function missRuns(m){const out=[];let i=0;while(i<m.length){let j=i;while(j+1<m.length&&m[j+1].e==m[j].e+1)j++;out.push(m.slice(i,j+1));i=j+1}return out}
function missView(r,whole){const seasons=r.seasons.filter(x=>x.missing.length&&(whole||x.have>0));
 return {...r,show:seasons,miss:seasons.reduce((a,x)=>a+x.missing.length,0)}}
function missCard(r,open){const t=esc(JSON.stringify(r.title));
 const done=r.seasons.filter(x=>!x.missing.length).map(x=>"S"+p2(x.s));
 const pct=r.aired?Math.round(100*r.have/r.aired):0;
 const rows=r.show.map(x=>{
  if(!x.have)return `<div class="mse none"><b>S${p2(x.s)}</b><span class="of">0 / ${x.total}</span><span class="chips">You have none of this season</span><button class="btn sm" onclick="missFindIn(${t},${x.s})">🔍 Find season</button></div>`+inlHtml("e:"+r.title+":"+x.s);
  const chips=missRuns(x.missing).map(run=>run.length==1
   ?`<button class="mep" title="${esc((run[0].name?"“"+run[0].name+"” · ":"")+"aired "+missDate(run[0].date))}" onclick="missFindIn(${t},${x.s},${run[0].e})">E${p2(run[0].e)}</button>`
   :`<button class="mep" title="${run.length} episodes in a row, aired ${esc(missDate(run[0].date))} to ${esc(missDate(run[run.length-1].date))}. Searches the season." onclick="missFindIn(${t},${x.s})">E${p2(run[0].e)}–E${p2(run[run.length-1].e)}</button>`).join("");
  return `<div class="mse"><b>S${p2(x.s)}</b><span class="of">${x.have} / ${x.total}</span><span class="chips">${chips}</span><button class="btn sm" onclick="missFindIn(${t},${x.s})" title="Search for a pack of the whole season">🔍 Season</button></div>`+inlHtml("e:"+r.title+":"+x.s)}).join("");
 const nx=r.next?`<span>Next: S${p2(r.next.s)}E${p2(r.next.e)}${r.next.name?" “"+esc(r.next.name)+"”":""} on ${esc(missDate(r.next.date))}</span>`:"";
 return `<details class="msh"${open?" open":""}><summary><span class="mt">${esc(missName(r.title))}${r.year?` <small>(${r.year})</small>`:""}</span><span class="mstat${r.status=="Running"?" run":""}">${r.status=="Running"?"● Still airing":esc(r.status||"")}</span><span class="mbar" title="You have ${r.have} of ${r.aired} aired episodes"><i style="width:${pct}%"></i></span><span class="mcount">${r.miss?r.miss+" missing":"✓ complete"}</span></summary>
  <div class="msb">${rows}<div class="mfoot">${done.length?`<span>✓ Complete: ${done.join(", ")}</span>`:""}${nx}<span style="flex:1"></span>${r.url?`<a href="${esc(r.url)}" target="_blank" rel="noopener">Episode list ↗</a>`:""}<button class="lnk" onclick="missHide(${esc(JSON.stringify(r.key))})">Don't list this show</button></div></div></details>`}
function missRender(){
 const st=missSt||{},run=st.running;
 $("mrun").disabled=!!run;$("mrun").textContent=run?"Checking…":miss?"↻ Check all TV shows again":"Check all TV shows";
 $("mwhen").textContent=miss&&!run?"Last checked "+missAgo(miss.at):"";
 const b=$("mbody");
 if(missOnly){
  if(missOnly.loading){b.innerHTML=pixLoader("Checking "+missOnly.loading+"…","Comparing your files with the full episode list",3,true);return}
  if(missOnly.error){b.innerHTML=`<div class="mempty"><b>Couldn't check that show</b>${esc(missOnly.error)}</div>`;return}
  const r=missOnly.shows[0];
  b.innerHTML=(r?missCard(missView(r,true),true):`<div class="mempty"><b>${esc(missOnly.only)}</b>${missOnly.unmatched.length?"Couldn't find this show on TVmaze, so there's no episode list to compare with.":"Couldn't read episode numbers from the file names (they need something like S01E05)."}</div>`)+
   `<div class="muted" style="margin-top:10px">Want the whole library? <button class="lnk" style="background:none;border:0;color:var(--seed2);cursor:pointer;text-decoration:underline" onclick="missOnly=null;$('mshow').value='';missRender()">See all shows</button></div>`;return}
 let prog="";
 if(run){const pc=st.total?Math.round(100*st.done/st.total):3;
  prog=`<div class="mprog"><i style="width:${pc}%"></i></div><div class="muted" style="font-size:12.5px;margin-bottom:10px">${st.total?`Checking ${st.done+1} of ${st.total}: ${esc(st.show||"")}`:esc(st.show||"Starting")}… <span style="opacity:.7">(about a second per show the first time, quicker after)</span></div>`}
 if(st.error&&!run)prog+=`<div class="warn" style="margin-bottom:8px">The last check stopped: ${esc(st.error)}</div>`;
 if(!miss){b.innerHTML=prog+(run?pixLoader("Reading your shows…","Looking at every TV and anime folder and what Plex lists",3,true):`<div class="mempty"><b>Which episodes are you missing?</b><b style="font-size:14px;font-weight:400;color:var(--mut)">Click <span style="color:var(--plex2)">Check all TV shows</span> to go through your whole library, or type a show name above to check just that one.</b>Each show is compared with its full list of aired episodes (from TVmaze), and the gaps are listed season by season. Upcoming episodes and specials aren't counted.</div>`);return}
 const whole=localStorage.missWhole!="0",q=(localStorage.missQ||"").toLowerCase(),sort=localStorage.missSort||"most";
 const hid=new Set(missHidden);
 let all=miss.shows.filter(r=>!hid.has(r.key)).map(r=>missView(r,whole));
 const gaps=all.filter(r=>r.miss),complete=all.filter(r=>!r.miss);
 let list=gaps.filter(r=>!q||r.title.toLowerCase().includes(q));
 list.sort(sort=="az"?(a,b)=>missName(a.title).localeCompare(missName(b.title)):sort=="pct"?(a,b)=>b.have/b.aired-a.have/a.aired||b.miss-a.miss:(a,b)=>b.miss-a.miss||missName(a.title).localeCompare(missName(b.title)));
 const total=gaps.reduce((a,r)=>a+r.miss,0),cant=miss.unmatched.length+miss.unreadable.length;
 b.innerHTML=prog+`<div class="msum"><span class="w"><b>${total}</b> episodes missing</span><span class="w"><b>${gaps.length}</b> show${gaps.length==1?"":"s"} with gaps</span><span class="g"><b>${complete.length}</b> complete</span>${cant?`<span><b>${cant}</b> couldn't check</span>`:""}</div>
 <div class="mctl"><input type="search" placeholder="Filter shows…" value="${esc(localStorage.missQ||"")}" oninput="localStorage.missQ=this.value;clearTimeout(missT2);missT2=setTimeout(missRender,200)"><label>Sort <select onchange="localStorage.missSort=this.value;missRender()"><option value="most"${sort=="most"?" selected":""}>Most missing</option><option value="pct"${sort=="pct"?" selected":""}>Nearly complete first</option><option value="az"${sort=="az"?" selected":""}>A–Z</option></select></label><label style="cursor:pointer"><input type="checkbox"${whole?" checked":""} onchange="localStorage.missWhole=this.checked?'1':'0';missRender()"> Include seasons I have none of</label></div>`+
 (list.length?list.map((r,i)=>missCard(r,list.length<=3)).join(""):`<div class="mempty"><b>${q?"No show matches that filter":"🎉 Nothing missing"}</b>${q?"":"Every aired episode of every show is there."}</div>`)+
 (complete.length?`<details class="mmore"><summary>✓ Complete (${complete.length})</summary><div class="lst">${complete.map(r=>esc(missName(r.title))).join(" · ")}</div></details>`:"")+
 (cant?`<details class="mmore"><summary>❔ Couldn't check (${cant})</summary><div class="lst">${miss.unmatched.length?`<div><b>Not found on TVmaze:</b> ${miss.unmatched.map(esc).join(" · ")}</div>`:""}${miss.unreadable.length?`<div><b>No episode numbers in the file names</b> (they need something like S01E05): ${miss.unreadable.map(esc).join(" · ")}</div>`:""}</div></details>`:"")+
 (hid.size?`<details class="mmore"><summary>🙈 Not listed (${miss.shows.filter(r=>hid.has(r.key)).length})</summary><div class="lst">${miss.shows.filter(r=>hid.has(r.key)).map(r=>`${esc(missName(r.title))} <button class="lnk" style="background:none;border:0;color:var(--seed2);cursor:pointer" onclick="missHide(${esc(JSON.stringify(r.key))},1)">list again</button>`).join(" · ")}</div></details>`:"")}
let missT2=0;
