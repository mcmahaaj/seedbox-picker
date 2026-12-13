function pickLib(i){
 lib=libs[i];document.querySelectorAll(".lib").forEach(el=>el.classList.toggle("on",+el.dataset.i==i));
 const best=lib.folders.filter(f=>f.ok).sort((a,b)=>b.free-a.free)[0];folder=best?best.path:"";
 renderDrives();clearSub();loadSubs();
}
function renderDrives(){
 $("drives").innerHTML=lib.folders.map((f,i)=>{const used=f.total?100*(1-f.free/f.total):0;
  return `<label class="drive ${f.ok?"":"off"} ${f.path==folder?"on":""}" ${f.ok?`onclick="pickDrive(${i})"`:""}>
   <input type="radio" name="drv" ${f.path==folder?"checked":""} ${f.ok?"":"disabled"}>
   <div><div class="p">💾 ${esc(f.path)}</div>${f.ok?`<div class="bar"><div style="width:${used}%"></div></div><div class="f">${fmt(f.free)} free of ${fmt(f.total)}</div>`:`<div class="f">Drive not available right now</div>`}</div></label>`}).join("");
 showDest();
}
function pickDrive(i){folder=lib.folders[i].path;renderDrives();clearSub();loadSubs()}
let shows=new Set(),seasons=new Set(),seasonEps={},seasonSeq=0;
const isTvLib=()=>{const n=(lib&&lib.name||"").toLowerCase();return n.includes("tv")||n.includes("show")||n.includes("anime")||n.includes("series")};
function clearSub(){$("show").value="";$("season").value="";seasons=new Set();$("seasons").innerHTML="";ddSeasons={};ddEps={};ddOpenShow=""}
function subPath(){return [$("show").value.trim(),isTvLib()?$("season").value.trim():""].filter(Boolean).join("/")}
async function loadSubs(){
 const tv=isTvLib();$("subgrid").classList.toggle("nos",!tv);
 $("sublbl").innerHTML=tv?'3 · Show &amp; season <span style="text-transform:none;letter-spacing:0">(picked for you from the name when possible)</span>':'3 · Subfolder <span style="text-transform:none;letter-spacing:0">(optional)</span>';
 $("show").placeholder=tv?"Show name (leave empty to drop it straight in)":"Leave empty to drop it straight in";
 shows=new Set();$("subs").innerHTML="";if(!folder){showDest();return}
 const q=new URLSearchParams({library:lib.name,folder});
 try{const d=await api("/api/subfolders?"+q);shows=new Set(d.folders);$("subs").innerHTML=d.folders.map(n=>`<option value="${esc(n)}">`).join("")}catch(e){}
 showDest();
}
async function loadSeasons(){
 const show=$("show").value.trim(),my=++seasonSeq;seasons=new Set();seasonEps={};$("seasons").innerHTML="";
 if(!show||!isTvLib()||!shows.has(show)){showDest();return}
 try{const d=await api("/api/subfolders?"+new URLSearchParams({library:lib.name,folder,in:show}));if(my!=seasonSeq)return;
  seasons=new Set(d.folders);seasonEps=d.eps||{};$("seasons").innerHTML=d.folders.map(n=>`<option value="${esc(n)}">`).join("")}catch(e){}
 showDest();
}
let showT;function showChanged(){showDest();clearTimeout(showT);showT=setTimeout(loadSeasons,250)}
let ddOpenShow="",ddSeasons={},ddEps={},ddKb=-1;
function ddEl(){return $("showdd")}
function ddPlace(){const d=ddEl();if(!d.classList.contains("show"))return;const r=$("show").getBoundingClientRect(),below=innerHeight-r.bottom-12,above=r.top-12;
 d.style.left=r.left+"px";d.style.width=r.width+"px";const h=Math.min(340,Math.max(below,above));d.style.maxHeight=h+"px";
 if(below>=Math.min(240,above)){d.style.top=(r.bottom+6)+"px";d.style.bottom=""}else{d.style.top="";d.style.bottom=(innerHeight-r.top+6)+"px"}}
addEventListener("scroll",ddPlace,true);addEventListener("resize",ddPlace);
function openDD(){if(!folder)return;ddEl().classList.add("show");renderDD();ddPlace()}
function closeDD(){ddEl().classList.remove("show");ddKb=-1}
function ddToggle(){ddEl().classList.contains("show")?closeDD():($("show").focus(),openDD())}
document.addEventListener("mousedown",e=>{if(!e.target.closest||!e.target.closest(".combo"))closeDD()});
function seasonNum(x){const k=String(x).match(/(?:season|series|staffel|saison|s)\s*0*(\d+)\s*$/i);return k?+k[1]:null}
function pickedEps(){const out=new Set();for(const p of picked.keys()){const m=String(p).split("/").pop().match(/S\d{1,2}[\s._-]?E(\d{1,3})(?![0-9])(?:[\s._]?-?[\s._]?E(\d{1,3}))?/i);if(m){out.add(+m[1]);if(m[2])out.add(+m[2])}}return [...out]}
function pickedSeason(){for(const p of picked.keys()){const r=parseRelease(String(p).split("/").pop());if(r)return r.season}return null}
async function ddLoadSeasons(show){if(ddSeasons[show])return ddSeasons[show];
 try{const d=await api("/api/subfolders?"+new URLSearchParams({library:lib.name,folder,in:show}));ddSeasons[show]=d.folders;ddEps[show]=d.eps||{}}catch(e){ddSeasons[show]=[]}
 return ddSeasons[show]}
function renderDD(){const tv=isTvLib(),q=$("show").value.trim(),ql=q.toLowerCase();
 const list=[...shows].filter(n=>!ql||n.toLowerCase().includes(ql)||n==ddOpenShow);
 let h="";
 if(q&&!shows.has(q))h+=`<div class="it new" data-a="newshow"><span class="car">＋</span><span class="nm">New ${tv?"show":""} folder “${esc(q)}”</span></div>`;
 if(!list.length&&!q)h+=`<div class="lbl2">No folders here yet. Type a name to make one.</div>`;
 for(const n of list){const open=tv&&n==ddOpenShow;
  h+=`<div class="it ${open?"open":""}" data-a="show" data-n="${esc(n)}"><span class="car">${tv?"▸":"📁"}</span><span class="nm">${esc(n)}</span>${tv&&ddSeasons[n]?`<span class="ct">${ddSeasons[n].length} folder${ddSeasons[n].length==1?"":"s"}</span>`:""}</div>`;
  if(open){const ss=ddSeasons[n];
   if(!ss)h+=`<div class="it se"><span class="nm muted">Loading seasons...</span></div>`;
   else{h+=`<div class="it se" data-a="season" data-n="${esc(n)}" data-s=""><span class="nm muted">Straight into “${esc(n)}”</span></div>`;
    for(const x of ss)h+=`<div class="it se ${$("show").value==n&&$("season").value==x?"on":""}" data-a="season" data-n="${esc(n)}" data-s="${esc(x)}"><span class="nm">📂 ${esc(x)}</span>${(ddEps[n]||{})[x]?`<span class="eps" title="Already here: ${esc(ddEps[n][x].runs)}">${ddEps[n][x].n} ep${ddEps[n][x].n==1?"":"s"} · ${esc(ddEps[n][x].runs)}</span>`:""}</div>`;
    const nums=ss.map(seasonNum).filter(v=>v!=null),ps=pickedSeason();
    const next=ps&&!nums.includes(ps)?ps:(nums.length?Math.max(...nums)+1:1),nm=seasonName(next,new Set(ss));
    h+=`<div class="it se new" data-a="newseason" data-n="${esc(n)}" data-s="${esc(nm)}"><span class="nm">＋ Add a folder…</span><span class="muted ddhint">type its name</span></div>`}}}
 ddEl().innerHTML=h;
 ddEl().querySelectorAll(".it[data-a]").forEach(el=>el.onclick=()=>ddPick(el))}
async function ddPick(el){const a=el.dataset.a,n=el.dataset.n,tv=isTvLib();
 if(a=="newshow"){closeDD();$("season").value="";await loadSeasons();if(tv){const ps=pickedSeason();if(ps)$("season").value=seasonName(ps,new Set())}showDest();return}
 if(a=="show"){$("show").value=n;if(!tv){closeDD();loadSeasons();return}
  if(ddOpenShow==n){ddOpenShow="";renderDD();return}ddOpenShow=n;$("season").value="";renderDD();await ddLoadSeasons(n);await loadSeasons();renderDD();return}
 if(a=="newseason"){
  el.dataset.a="";el.onclick=null;el.classList.add("editing");
  el.innerHTML=`<span class="nm">＋</span><input class="ddnew" value="${esc(el.dataset.s)}" placeholder="Folder name, e.g. Season 06" autocomplete="off"><button class="btn sm cget" type="button">Add</button>`;
  const inp=el.querySelector("input"),ok=async()=>{const v=inp.value.trim().replace(/[\\/:*?"<>|]+/g," ").trim();if(!v){inp.focus();return}
   $("show").value=n;await loadSeasons();$("season").value=v;closeDD();showDest()};
  inp.onkeydown=e=>{e.stopPropagation();if(e.key=="Enter"){e.preventDefault();ok()}else if(e.key=="Escape"){renderDD();$("show").focus()}};
  el.querySelector("button").onclick=e=>{e.stopPropagation();ok()};
  inp.focus();inp.select();return}
 if(a=="season"){$("show").value=n;await loadSeasons();$("season").value=el.dataset.s;closeDD();showDest()}}
function ddKey(e){const its=[...ddEl().querySelectorAll(".it[data-a]")];if(e.key=="Escape"){closeDD();return}
 if(!its.length)return;if(e.key=="ArrowDown"||e.key=="ArrowUp"){e.preventDefault();if(!ddEl().classList.contains("show"))openDD();ddKb=(ddKb+(e.key=="ArrowDown"?1:-1)+its.length)%its.length;its.forEach((x,i)=>x.classList.toggle("kb",i==ddKb));its[ddKb].scrollIntoView({block:"nearest"})}
 else if(e.key=="Enter"&&ddKb>=0){e.preventDefault();ddPick(its[ddKb])}}
function seasonName(n,existing){const m=[...existing].find(x=>{const k=x.match(/(?:season|series|s)\s*0*(\d+)\s*$/i);return k&&+k[1]==n});if(m)return m;
 const two=[...existing].some(x=>/season\s+0\d/i.test(x));const one=[...existing].some(x=>/season\s+[1-9]$/i.test(x));
 return "Season "+(one&&!two?n:String(n).padStart(2,"0"))}
function parseRelease(t){const m=t.match(/^(.*?)[\s._-]+(?:S(\d{1,2})(?:E\d{1,3}|[\s._-]|$)|Season[\s._-]*(\d{1,2}))/i);
 if(!m)return null;let name=m[1].replace(/[._]+/g," ").replace(/\s+(19|20)\d{2}$/,"").replace(/\s+\((19|20)\d{2}\)$/,"").trim();return name?{show:name,season:+(m[2]||m[3])}:null}
async function autoPlace(title){
 if(!isTvLib())return false;const r=parseRelease(title);if(!r)return false;
 let match=null;try{const d=await api("/api/find_show?"+new URLSearchParams({library:lib.name,name:r.show}));match=d.matches.find(m=>lib.folders.some(f=>f.path==m.folder&&f.ok))}catch(e){}
 if(match){folder=match.folder;renderDrives();await loadSubs();$("show").value=match.show;await loadSeasons();$("season").value=seasonName(r.season,new Set(match.seasons))}
 else{$("show").value=r.show;await loadSeasons();$("season").value=seasonName(r.season,new Set())}
 showDest();return true}
