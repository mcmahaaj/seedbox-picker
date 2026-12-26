// ---- missing movies ----
let mm=null,mmHidden=[],mmSt={},mmT=0,mmView=null;
const MM_ROLES=[["","Any"],["series","Series"],["franchise","Franchise"],["director","Director"],["actor","Actor"]];
const MM_ROLE_NAME={series:"film series",franchise:"franchise",director:"director",actor:"actor"};
function mmRoleBar(){const r=localStorage.mmRole||"";$("frole").innerHTML=MM_ROLES.map(([k,n])=>`<button class="${k==r?"on":""}" onclick="localStorage.mmRole='${k}';mmRoleBar();if($('fq').value.trim())mmSearch()">${n}</button>`).join("")}
async function openMMiss(){mmView=null;$("fmodal").classList.add("show");mmRoleBar();await mmLoad()}
function closeMMiss(){$("fmodal").classList.remove("show");clearTimeout(mmT)}
async function mmLoad(){clearTimeout(mmT);
 try{const d=await api("/api/mmissing");mm=d.result;mmHidden=d.hidden||[];mmSt=d.status;mmRender();
  if(d.status.running&&$("fmodal").classList.contains("show"))mmT=setTimeout(mmLoad,1500)}
 catch(e){$("fbody").innerHTML=`<div class="mempty">${esc(e.message)}</div>`}}
async function mmRun(){mmView=null;try{const d=await api("/api/mmissing/run",{method:"POST"});mmSt=d.status;mmRender();mmT=setTimeout(mmLoad,1200)}catch(e){alert(e.message)}}
async function mmSearch(){const q=$("fq").value.trim();if(!q)return;const role=localStorage.mmRole||"";
 mmView={loading:"Looking for “"+q+"”…"};mmRender();
 try{const d=await mmApi("/api/mmissing/search?"+new URLSearchParams({q,role}));mmView={q,role,cands:d.results};
  if(d.results.length==1){const c=d.results[0],k=role||mmBestRole(c);return mmOpen(c.qid,k,c.name,c.desc)}}
 catch(e){mmView={error:e.message}}
 mmRender()}
function mmBestRole(c){const n=c.counts||{};return ["series","director","actor","franchise"].sort((a,b)=>(n[b]||0)-(n[a]||0))[0]}
async function mmApi(u){for(let i=0;i<90;i++){const d=await api(u);if(!d.pending)return d;await new Promise(r=>setTimeout(r,1500))}throw new Error("Wikidata is taking too long. Try again in a minute.")}
async function mmOpen(qid,role,name,desc){const back=mmView&&mmView.cands?mmView:null;
 mmView={loading:"Reading every film of "+name+"…",back};mmRender();
 try{const d=await mmApi("/api/mmissing/list?"+new URLSearchParams({qid,role}));mmView={list:d,qid,role,name,desc,back,tab:d.missing?"missing":"all"}}
 catch(e){mmView={error:e.message,back}}
 mmRender()}
async function mmHide(k,unhide){try{const d=await api("/api/mmissing/hide",{method:"POST",headers:{"Content-Type":"application/json"},body:JSON.stringify({key:k,unhide:!!unhide})});mmHidden=d.hidden;mmRender()}catch(e){alert(e.message)}}
function mmFindIn(t,y){inlFind("m:"+t+":"+y,t.replace(/[:]/g," ").replace(/\s+/g," ").trim()+(y?" "+y:""),"movies",mmRender)}
function mmFind(t,y){closeMMiss();const st=colState();if(st.find)toggleCol("find");
 const i=libForCat("movies");if(i>=0&&libs[i]!==lib)pickLib(i);
 $("q").value=t.replace(/[:]/g," ").replace(/\s+/g," ").trim()+(y?" "+y:"");$("qcat").value="movies";doSearch();$("findpane").scrollIntoView({behavior:"smooth",block:"start"})}
const MM_ST={have:"✓ Have",missing:"Missing",soon:"Coming soon"};
function mmFilm(f,i,numbered){const t=esc(JSON.stringify(f.title));
 return `<div class="ffilm ${f.state}"><span class="no">${numbered?(f.ord||i+1):""}</span><span class="yr">${f.year||"—"}</span><span class="tt" title="${esc(f.title)}${f.date?" · released "+esc(missDate(f.date)):""}">${esc(f.title)}</span><span class="fst ${f.state}">${MM_ST[f.state]}</span>${f.state=="have"?`<span></span>`:`<button class="btn sm" onclick="mmFindIn(${t},${f.year||0})" title="Search for this movie">🔍 Find</button>`}</div>`+inlHtml("m:"+f.title+":"+(f.year||0))}
function mmCount(have,total){const pct=total?Math.round(100*have/total):0;return `<span class="mbar" title="You have ${have} of ${total}"><i style="width:${pct}%"></i></span>`}
function mmListView(){const v=mmView,d=v.list,tab=v.tab||"all";
 const films=d.films.filter(f=>tab=="all"||f.state==tab||(tab=="missing"&&f.state=="soon"));
 const tabs=[["missing",`Missing (${d.missing+d.soon})`],["have",`Have (${d.have})`],["all",`All (${d.films.length})`]];
 return `<div class="fhead"><h4>${esc(v.name)}</h4><span class="muted" style="font-size:12.5px">${esc(MM_ROLE_NAME[v.role])}${v.desc?" · "+esc(v.desc):""}</span><span style="flex:1"></span>${v.back?`<button class="lnk" onclick="mmView=mmView.back;mmRender()">← Other matches</button>`:""}</div>
 <div class="msum"><span class="g"><b>${d.have}</b> of ${d.films.length} in your library</span><span class="w"><b>${d.missing}</b> missing</span>${d.soon?`<span><b>${d.soon}</b> not out yet</span>`:""}</div>
 <div class="ftabs">${tabs.map(([k,n])=>`<button class="${k==tab?"on":""}" onclick="mmView.tab='${k}';mmRender()">${n}</button>`).join("")}</div>`+
 (films.length?films.map((f,i)=>mmFilm(f,d.films.indexOf(f),v.role=="series")).join(""):`<div class="mempty"><b>${tab=="missing"?"🎉 You have them all":"Nothing here"}</b></div>`)+
 `<div class="muted" style="font-size:12px;margin-top:10px">Film lists come from Wikidata. Short films aren't listed.</div>`}
function mmCandView(){const v=mmView;
 if(!v.cands.length)return `<div class="mempty"><b>No ${v.role?MM_ROLE_NAME[v.role]:"match"} found for “${esc(v.q)}”</b>Try the full name, or a different type above.</div>`;
 return `<div class="fsec">Which one do you mean?</div>`+v.cands.map(c=>{const n=c.counts||{};
  const roles=(v.role?[v.role]:["series","franchise","director","actor"]).filter(k=>n[k]);
  return `<div class="fcand"><div style="min-width:0;flex:1"><div class="nm">${esc(c.name)}</div><div class="ds">${esc(c.desc)}</div></div><div class="rl">${roles.map(k=>`<button class="btn sm" onclick="mmOpen('${c.qid}','${k}',${esc(JSON.stringify(c.name))},${esc(JSON.stringify(c.desc))})">${{series:"🎞️",franchise:"🌐",director:"🎬",actor:"🎭"}[k]} ${n[k]} film${n[k]==1?"":"s"} as ${MM_ROLE_NAME[k]}</button>`).join("")}</div></div>`}).join("")}
function mmCard(c,open){const k=esc(JSON.stringify(c.key));
 return `<details class="msh"${open?" open":""}><summary><span class="mt">${esc(c.title)}</span><span class="mstat">${c.have} of ${c.total}</span>${mmCount(c.have,c.total)}<span class="mcount">${c.missing?c.missing+" missing":"✓ complete"}</span></summary>
  <div class="msb">${c.films.map((f,i)=>mmFilm(f,i,true)).join("")}<div class="mfoot"><span style="flex:1"></span><a href="https://www.wikidata.org/wiki/${esc(c.key)}" target="_blank" rel="noopener">Series on Wikidata ↗</a><button class="lnk" onclick="mmHide(${k})">Don't list this series</button></div></div></details>`}
function mmRender(){
 const st=mmSt||{},run=st.running;
 $("frun").disabled=!!run;$("frun").textContent=run?"Checking…":mm?"↻ Check again":"Check my collections";
 $("fwhen").textContent=mm&&!run&&!mmView?"Last checked "+missAgo(mm.at):"";
 const b=$("fbody");
 if(mmView){
  if(mmView.loading){b.innerHTML=pixLoader(mmView.loading,"Asking Wikidata and comparing with your movies",3,true);return}
  if(mmView.error){b.innerHTML=`<div class="mempty"><b>Couldn't get that list</b>${esc(mmView.error)}</div>`+(mmView.back?`<div style="text-align:center"><button class="btn sm" onclick="mmView=mmView.back;mmRender()">← Back</button></div>`:"");return}
  b.innerHTML=(mmView.list?mmListView():mmCandView())+`<div class="muted" style="margin-top:12px;font-size:12.5px">Want the whole library? <button class="lnk" style="background:none;border:0;color:var(--seed2);cursor:pointer;text-decoration:underline" onclick="mmView=null;mmRender()">See my collections</button></div>`;return}
 let prog="";
 if(run){const pc=st.total?Math.round(100*st.done/st.total):3;
  prog=`<div class="mprog"><i style="width:${pc}%"></i></div><div class="muted" style="font-size:12.5px;margin-bottom:10px">${esc(st.step||"Starting")}… <span style="opacity:.7">(a minute or two the first time, quicker after)</span></div>`}
 if(st.error&&!run)prog+=`<div class="warn" style="margin-bottom:8px">The last check stopped: ${esc(st.error)}</div>`;
 if(!mm){b.innerHTML=prog+(run?pixLoader("Reading your movies…","Finding the series and sequels of every movie you have",3,true):`<div class="mempty"><b>Which movies are you missing?</b>Search above for a series, franchise, director or actor to see every film and which ones you have.<br>Or check your whole library: for every movie you have, it finds the rest of its series and its sequels and prequels.</div>`);return}
 const hid=new Set(mmHidden),q=(localStorage.mmQ||"").toLowerCase(),sort=localStorage.mmSort||"most";
 const all=mm.collections.filter(c=>!hid.has(c.key)),gaps=all.filter(c=>c.missing),complete=all.filter(c=>!c.missing);
 let list=gaps.filter(c=>!q||c.title.toLowerCase().includes(q)||c.films.some(f=>f.title.toLowerCase().includes(q)));
 list.sort(sort=="az"?(a,b)=>a.title.localeCompare(b.title):sort=="pct"?(a,b)=>b.have/b.total-a.have/a.total||a.missing-b.missing:(a,b)=>b.missing-a.missing||a.title.localeCompare(b.title));
 const seq=mm.sequels.filter(s=>!q||s.film.title.toLowerCase().includes(q)||s.of.toLowerCase().includes(q));
 const total=gaps.reduce((a,c)=>a+c.missing,0);
 b.innerHTML=prog+`<div class="msum"><span class="w"><b>${total}</b> movies missing from series</span><span class="w"><b>${gaps.length}</b> series with gaps</span><span class="w"><b>${mm.sequels.length}</b> sequels or prequels</span><span class="g"><b>${complete.length}</b> complete</span></div>
 <div class="mctl"><input type="search" placeholder="Filter series or movies…" value="${esc(localStorage.mmQ||"")}" oninput="localStorage.mmQ=this.value;clearTimeout(mmT2);mmT2=setTimeout(mmRender,200)"><label>Sort <select onchange="localStorage.mmSort=this.value;mmRender()"><option value="most"${sort=="most"?" selected":""}>Most missing</option><option value="pct"${sort=="pct"?" selected":""}>Nearly complete first</option><option value="az"${sort=="az"?" selected":""}>A–Z</option></select></label></div>`+
 (list.length?`<div class="fsec">🎞️ Series you've started</div>`+list.map(c=>mmCard(c,list.length<=3)).join(""):"")+
 (seq.length?`<div class="fsec">➡️ Sequels and prequels you don't have</div>`+seq.map(s=>{const f=s.film;return `<div class="fseq"><span><b>${esc(f.title)}</b>${f.year?` <span class="muted">(${f.year})</span>`:""}<br><span class="of">${s.rel=="sequel"?"Sequel to":"Prequel to"} ${esc(s.of)}</span></span><span class="fst ${f.state}">${MM_ST[f.state]}</span><button class="btn sm" onclick="mmFindIn(${esc(JSON.stringify(f.title))},${f.year||0})">🔍 Find</button></div>${inlHtml("m:"+f.title+":"+(f.year||0))}`}).join(""):"")+
 (!list.length&&!seq.length?`<div class="mempty"><b>${q?"Nothing matches that filter":"🎉 Nothing missing"}</b>${q?"":"Every series you've started is complete."}</div>`:"")+
 (complete.length?`<details class="mmore"><summary>✓ Complete series (${complete.length})</summary><div class="lst">${complete.map(c=>esc(c.title)).join(" · ")}</div></details>`:"")+
 (mm.unmatched?`<details class="mmore"><summary>❔ Couldn't check (${mm.unmatched})</summary><div class="lst">${mm.unmatched} of your ${mm.movies} movies have no IMDb or TMDB match in Plex, so their series can't be looked up. Fix the match in Plex to include them.</div></details>`:"")+
 (hid.size?`<details class="mmore"><summary>🙈 Not listed (${mm.collections.filter(c=>hid.has(c.key)).length})</summary><div class="lst">${mm.collections.filter(c=>hid.has(c.key)).map(c=>`${esc(c.title)} <button class="lnk" style="background:none;border:0;color:var(--seed2);cursor:pointer" onclick="mmHide(${esc(JSON.stringify(c.key))},1)">list again</button>`).join(" · ")}</div></details>`:"")}
let mmT2=0;
