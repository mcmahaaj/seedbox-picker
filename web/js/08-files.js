let psT,psData=[],psSeq=0;
function psClear(){const i=$("psq");i.value="";clearTimeout(psT);psSeq++;$("psres").innerHTML="";i.focus()}
function psChanged(){clearTimeout(psT);psT=setTimeout(()=>psRun(false),220)}
async function psRun(refresh){const q=$("psq").value.trim(),my=++psSeq;
 if(!q&&!refresh){$("psres").innerHTML="";return}
 if(refresh&&!q){$("psres").innerHTML=`<div class="psnote">Rescanning the drives...</div>`}
 else if(!psData.length||refresh)$("psres").innerHTML=`<div class="psnote">Searching every drive...</div>`;
 let d;try{d=await api("/api/plex_search?"+new URLSearchParams({q,refresh:refresh?"1":""}))}catch(e){if(my==psSeq)$("psres").innerHTML=`<div class="psnote">${esc(e.message)}</div>`;return}
 if(my!=psSeq)return;psData=d.groups;
 const off=d.offline.length?`<div class="psnote"><span class="new">Skipped (not available): ${d.offline.map(esc).join(", ")}</span></div>`:"";
 if(!q){$("psres").innerHTML=`<div class="psnote">Drives rescanned.</div>`+off;return}
 if(!psData.length){$("psres").innerHTML=`<div class="psnote">Nothing called “${esc(q)}” on the Plex PC yet.</div>`+off;return}
 $("psres").innerHTML=psData.map((g,gi)=>{const drives=new Set(g.places.map(p=>p.folder.slice(0,2).toUpperCase()));
  return `<div class="psg"><div class="pt"><span>${g.tv?"📺":"🎬"}</span><span class="nm" title="${esc(g.title)}">${esc(g.title)}</span>${drives.size>1?`<span class="pl split">split over ${drives.size} drives</span>`:""}<span class="pl">${esc(g.library)}</span>${g.tv?`<button class="psmiss" title="Which episodes of this show are you missing?" onclick="event.stopPropagation();missShow(${esc(JSON.stringify(g.title))})">missing eps?</button>`:""}</div>`+
  g.places.map((p,pi)=>{const full=p.folder.replace(/[\\\/]+$/,"")+"\\"+p.name;
   const cnt=p.files!=null?`<span class="c">${p.files} file${p.files==1?"":"s"}</span>`:"";
   const ss=g.tv&&p.subs.length?`<div class="ss">${p.subs.map((x,si)=>`<span onclick="event.stopPropagation();psUse(${gi},${pi},${si})" title="Send new downloads into ${esc(full+"\\"+x.name)}">${esc(x.name)}${x.files!=null?`<i>· ${x.files}</i>`:""}</span>`).join("")}</div>`:"";
   return `<div class="psp" onclick="psUse(${gi},${pi},-1)" title="${esc(full)}"><div class="pp"><span>💾</span><span class="w">${esc(full)}</span>${cnt}<span class="use">${g.tv&&p.dir?"use this":"pick drive"}</span></div>${ss}</div>`}).join("")+`</div>`}).join("")+off}
async function psUse(gi,pi,si){const g=psData[gi],p=g&&g.places[pi];if(!p)return;
 const li=libs.findIndex(l=>l.name==g.library);if(li<0)return;
 if(lib!==libs[li])pickLib(li);
 const f=lib.folders.find(x=>x.path==p.folder);if(f&&!f.ok)f.ok=true;
 folder=p.folder;renderDrives();clearSub();await loadSubs();
 if(g.tv&&p.dir){$("show").value=p.name;await loadSeasons();if(si>=0)$("season").value=p.subs[si].name;else{const ps=pickedSeason();if(ps)$("season").value=seasonName(ps,new Set(p.subs.map(x=>x.name)))}}
 showDest();const d=$("dest");if(d){d.animate([{boxShadow:"0 0 0 3px rgba(229,160,13,.7)"},{boxShadow:"0 0 0 0 rgba(229,160,13,0)"}],{duration:900})}}
function showDest(){
 const sub=subPath().replace(/\//g,"\\");
 const show=$("show").value.trim(),season=$("season").value.trim(),tv=isTvLib();
 let hint="";
 if(show){if(!shows.has(show))hint=`<span class="new">📁 New folder "${esc(show)}" will be created on this drive</span>`;
  else if(tv&&season&&!seasons.has(season))hint=`<span class="hit">✓ Found "${esc(show)}"</span> · <span class="new">📁 new season folder "${esc(season)}"</span>`;
  else{hint=`<span class="hit">✓ Found "${esc(show)}"${tv&&season?" / "+esc(season):""} on this drive</span>`;
   const se=tv&&season&&seasonEps[season];
   if(se){const dup=pickedEps().filter(e=>se.eps.includes(e));
    hint+=` · <span class="hasep" title="Episodes already in this folder">has ${esc(se.runs)}</span>`;
    if(dup.length)hint+=` · <span class="dupep">⚠ already has ${dup.map(e=>"E"+String(e).padStart(2,"0")).join(", ")}</span>`}}}
 $("subhint").innerHTML=hint;
 $("dest").innerHTML=folder?`<b>Lands in:</b> ${esc(folder+(sub?(folder.endsWith("\\")?"":"\\")+sub:""))}`:`<span class="warn">No drive available for this library</span>`;
}
function pixLoader(msg,sub,rows,compact){return `<div class="pixload${compact?" compact":""}"><div class="pl-top"><img src="/pix.svg" alt="" class="pl-pix"><div><div class="pl-msg">${esc(msg)}<span class="pl-dots"><i></i><i></i><i></i></span></div>${sub?`<div class="muted pl-sub">${esc(sub)}</div>`:""}</div></div>`+
 Array.from({length:rows||0},(_,i)=>`<div class="sk"><span class="sk-a" style="width:${[62,48,71,55,66][i%5]}%"></span><span class="sk-b"></span><span class="sk-c"></span></div>`).join("")+`</div>`}
let loadSeq=0;
async function load(path){
 const box=$("rows").closest(".list"),my=++loadSeq,first=!lastEntries;
 if(first)$("rows").innerHTML=pixLoader("Opening your seedbox…","",4,true);
 const h0=box.getBoundingClientRect().height;box.classList.add("loading");
 const done=()=>{if(my!=loadSeq)return;box.classList.remove("loading");
  // keep the old height, then glide to the new one
  box.style.height=h0+"px";box.scrollTop=0;const sh=box.querySelector(".sorthead"),h1=Math.min((sh?sh.offsetHeight:0)+$("rows").offsetHeight+2,window.innerHeight*0.56);
  requestAnimationFrame(()=>{box.style.transition="height .28s ease";box.style.height=h1+"px";
   setTimeout(()=>{if(my==loadSeq){box.style.transition="";box.style.height=""}},320)})};
 try{
  const d=await api("/api/list?path="+encodeURIComponent(path));cur=d.path;
  const rel=cur.slice(root.length).split("/").filter(Boolean);let acc=root;
  let html=`<span data-p="${esc(root)}" onclick="load(this.dataset.p)">☁ Seedbox</span>`;
  for(const p of rel){acc+=(acc.endsWith("/")?"":"/")+p;html+=` / <span data-p="${esc(acc)}" onclick="load(this.dataset.p)">${esc(p)}</span>`}
  if(my!=loadSeq)return;
  $("crumbs").innerHTML=html;lastEntries=d.entries;renderRows();done();
 }catch(err){if(my!=loadSeq)return;$("rows").innerHTML=`<div class="row"><span></span><span class="warn">${esc(err.message)}</span></div>`;done()}
}
let sortKey=localStorage.getItem("sortKey")||"mtime",sortDir=+(localStorage.getItem("sortDir")||-1);
function renderSortHead(){
 const col=(k,l,cls="")=>`<span class="${cls} ${sortKey==k?"on":""}" onclick="setSort('${k}')">${l}${sortKey==k?(sortDir>0?" ▲":" ▼"):""}</span>`;
 $("sorthead").innerHTML=`<span></span>${col("name","Name")}${col("size","Size","r")}${col("mtime","Added","r")}<span></span>`;
}
function setSort(k){if(sortKey==k)sortDir=-sortDir;else{sortKey=k;sortDir=k=="name"?1:-1}
 localStorage.setItem("sortKey",sortKey);localStorage.setItem("sortDir",sortDir);renderSortHead();renderRows()}
function entrySize(e){const t=tors.get(e.name);return e.dir?(t?t.size:0):e.size}
function sorted(list){return [...list].sort((a,b)=>{let v;
 if(sortKey=="name")v=a.name.localeCompare(b.name,undefined,{numeric:true,sensitivity:"base"});
 else if(sortKey=="size")v=entrySize(a)-entrySize(b);
 else v=(a.mtime||0)-(b.mtime||0);
 return v*sortDir||a.name.localeCompare(b.name)})}
const fdate=t=>{if(!t)return"";const d=new Date(t*1000),now=new Date();return d.toDateString()==now.toDateString()?d.toLocaleTimeString([],{hour:"numeric",minute:"2-digit"}):d.toLocaleDateString([],{month:"short",day:"numeric",year:d.getFullYear()==now.getFullYear()?undefined:"2-digit"})};
function renderRows(){
 if(!lastEntries)return;
 $("rows").innerHTML=sorted(lastEntries).map(e=>{const t=tors.get(e.name),busy=t&&!t.complete;
  const badge=t?(t.complete?'<span class="badge done">✓ ready</span>':`<span class="badge dl">⬇ ${t.pct}%</span>`):"";
  const hv=e.dir&&!inEps[e.name]?"":inPlex[e.name],hb=hv?haveBadge(e.name):"";
  if(busy&&picked.has(e.path))picked.delete(e.path);const on=picked.has(e.path);
  return `<div class="row ${on?"sel":""}"><input type=checkbox data-p="${esc(e.path)}" ${on?"checked":""} ${busy?'disabled title="Still downloading"':""} onchange="pick(this)">
   <span class="n">${e.dir?`<span class="dir" data-p="${esc(e.path)}" onclick="load(this.dataset.p)">📁 ${qual(e.name)}${esc(e.name)}</span>`:"📄 "+qual(e.name)+esc(e.name)}</span>
   <span class="sz">${e.dir?(t?fmt(t.size):""):fmt(e.size)}</span><span class="dt" title="${e.mtime?new Date(e.mtime*1000).toLocaleString():""}">${fdate(e.mtime)}</span>
   <span class="rx">${hb&&!busy?hb:badge}${busy||e.dir?"":`<button class="btn sm cget rowget${hv&&haveDim(e.name)?" dim":""}" title="${hv&&haveDim(e.name)?haveTip(e.name,"Copy"):"Copy just this to your Plex PC"}" onclick="getOne(${esc(JSON.stringify(e.path))})">Get</button>`}</span></div>`}).join("")||'<div class="row"><span></span><span class="muted">Empty folder</span></div>';
 updateGo();checkInPlex();
}
let inPlex={},inPlexAsked=new Set(),inEps={},inWhere={};
function sxe(s,e){return (s>=0?"S"+String(s).padStart(2,"0"):"")+(e!=null?"E"+String(e).padStart(2,"0"):"")}
function haveDim(n){return inPlex[n]=="movie"||inPlex[n]=="ep"}
function haveTip(n,verb){const v=inPlex[n],x=inEps[n];if(v=="movie")return `You already have this. ${verb} it anyway?`;
 if(v=="ep")return `You already have ${x&&x.e.length>1?"these episodes":sxe(x.s,x.e[0])}. ${verb} it anyway?`;return ""}
function haveBadge(n){const v=inPlex[n],x=inEps[n];if(!v)return "";
 if(v=="movie"){const w=inWhere[n];if(!w)return '<span class="badge inplex" title="Already in your Plex library">🎬 Have it</span>';
  return `<span class="badge inplex" style="cursor:pointer" title="Click to see which file matched" onclick="event.stopPropagation();const d=this.nextElementSibling;d.style.display=d.style.display=='block'?'none':'block'">🎬 Have it ⓘ</span><span class="muted" style="display:none;font-size:11px;word-break:break-all;margin-top:2px" onclick="event.stopPropagation()">Matched: ${esc(w[0])}${w[1]?"<br>"+esc(w[1]):""}</span>`}
 const sn=x&&x.s>=0?`Season ${x.s}`:"this show",runs=x&&x.runs?` (${x.runs})`:"";
 if(v=="ep"){const lbl=x.e.length>1?`Have ${sxe(x.s,x.e[0])}–${sxe(-1,x.e[x.e.length-1])}`:`Have ${sxe(x.s,x.e[0])}`;
  return `<span class="badge inplex" title="Already on your Plex PC. You have ${x.have} episode${x.have==1?"":"s"} of ${esc(sn)}${esc(runs)}">✅ ${lbl}</span>`}
 if(v=="season")return `<span class="badge inplex" title="On your Plex PC: ${esc(sn)}${esc(runs)}. This pack may still have episodes you're missing.">📺 Have ${x.have} ep${x.have==1?"":"s"} of ${x.s>=0?"S"+x.s:"it"}</span>`;
 if(x&&x.e.length){const miss=x.missing||x.e,part=miss.length<x.e.length;
  return `<span class="badge newep" title="You have this show${x.have?", "+esc(sn)+esc(runs):""}, but not ${miss.map(e=>sxe(x.s,e)).join(", ")}">🆕 ${part?`${miss.length} of ${x.e.length} eps new`:"New episode"}</span>`}
 if(x)return `<span class="badge newep" title="You have this show, but nothing from ${esc(sn)} yet">🆕 New season</span>`;
 return '<span class="badge inplex" title="This show is already in Plex (check you have these episodes)">📺 Have show</span>'}
async function checkInPlex(extra){const names=(extra||(lastEntries||[]).map(e=>e.name)).filter(n=>!inPlexAsked.has(n)&&!/^\./.test(n));if(!names.length)return;
 names.forEach(n=>inPlexAsked.add(n));
 try{const d=await api("/api/inplex",{method:"POST",headers:{"Content-Type":"application/json"},body:JSON.stringify({names})});if(d.pending){names.forEach(n=>inPlexAsked.delete(n));clearTimeout(window._inpT);window._inpT=setTimeout(()=>{checkInPlex();if(lastResults&&lastResults.length)checkInPlex(lastResults.map(r=>r.title));if(window._lastTorD)checkInPlex(window._lastTorD.torrents.filter(t=>t.complete).map(t=>t.name).slice(0,80))},4000);return}
  Object.assign(inPlex,d.have);Object.assign(inEps,d.eps||{});Object.assign(inWhere,d.where||{});
  if(Object.values(d.have).some(Boolean)){renderRows();if(window._lastTorD)renderDl(window._lastTorD);if(lastResults&&lastResults.length&&lastResults.some(r=>d.have[r.title]))showResults(lastResults,resRanked,resNote,true)}}catch(e){names.forEach(n=>inPlexAsked.delete(n))}}
async function getOne(path){
 picked.clear();picked.set(path,1);renderRows();
 const name=path.split("/").pop(),k=crowdKind(name)[1];
 const want=k=="kan"?/anime/i:k=="ktv"?/tv|show|series/i:k=="kmu"?/music/i:/movie|film/i,li=libs.findIndex(l=>want.test(l.name));if(li>=0&&libs[li]!==lib)pickLib(li);
 try{await autoPlace(name)}catch(e){}
 openConfirm()}
function pick(cb){cb.checked?picked.set(cb.dataset.p,1):picked.delete(cb.dataset.p);cb.closest(".row").classList.toggle("sel",cb.checked);updateGo();
 if(cb.checked&&picked.size==1)autoPlace(cb.dataset.p.split("/").pop())}
let hubLabel=null;
function updateGo(){const n=picked.size;$("go").disabled=!n;$("go").classList.toggle("pulse",n>0);
 const busy=!n&&hubLabel;$("go").classList.toggle("talk",!!busy);
 $("gocount").textContent=n?`Send ${n}`:busy?hubLabel[0]:"Pick files";$("gosub").textContent=n?"to Plex PC":busy?hubLabel[1]:"to Plex PC"}
function addMagnet(){const m=prompt("Paste a magnet link");if(m)addOwn(null,m.trim())}
async function addOwn(file,magnet){
 if(!file&&!magnet)return;
 if(!folder){alert("Pick a drive on the Plex PC side first.");return}
 const raw=file?file.name.replace(/\.torrent$/i,""):((magnet.match(/[?&]dn=([^&]+)/)||[])[1]||"");
 let title=raw;try{title=decodeURIComponent(raw.replace(/\+/g," "))}catch(e){}
 if(title){const rel=parseRelease(title),kc=resultKind({title},rel);
  if(kc){let ki=libForCat(kc);if(ki<0&&kc=="anime")ki=libForCat("tv");if(ki>=0&&libs[ki]!==lib){pickLib(ki);await loadSubs()}}
  await autoPlace(title)}
 const subfolder=subPath(),where=folder+(subfolder?"\\"+subfolder.replace(/\//g,"\\"):"");
 if(!confirm(`Add ${file?'"'+file.name+'"':"this magnet link"} to your seedbox?\n\nWhen it finishes downloading it copies automatically to the Plex PC:\n   ${lib.name} → ${where}\n\nChange the library/drive on the right first if that's not right.`))return;
 const fd=new FormData();if(file)fd.append("torrent",file);else fd.append("magnet",magnet);
 fd.append("title",title);fd.append("library",lib.name);fd.append("folder",folder);fd.append("subfolder",subfolder);
 $("dropmsg").innerHTML="Sending...";
 try{const d=await api("/api/add_own",{method:"POST",body:fd});
  $("dropmsg").innerHTML=`<div class="ok">🚀 ${esc(d.name)} sent to the seedbox</div>`;setTimeout(torrents,2000);autos();
 }catch(e){$("dropmsg").innerHTML=`<div class="warn">✗ ${esc(e.message)}</div>`}
}
function crowdGet(i,src){const t=((src=="r"?window._recent:window._crowd)||[])[i];if(!t||!t.ftp_path)return;
 const k=crowdKind(t.name)[1],want=k=="kan"?/anime/i:k=="ktv"?/tv|show|series/i:k=="kmu"?/music/i:k=="kmv"?/movie|film/i:null;
 const li=want?libs.findIndex(l=>want.test(l.name)):-1;if(li>=0&&libs[li]!==lib)pickLib(li);
 picked.clear();document.querySelectorAll("#rows input[type=checkbox]").forEach(cb=>{cb.checked=false;const r=cb.closest(".row");if(r)r.classList.remove("sel")});
 picked.set(t.ftp_path,1);updateGo();if(k=="ktv"&&!$("show").value){const m=t.name.match(/^(.*?)[ ._-]+(S\d{1,2}|Season)/i);if(m){$("show").value=m[1].replace(/[._]+/g," ").trim();showChanged()}}
 setTimeout(openConfirm,k=="ktv"?600:0)}
function crowdKind(n){
 if(/^\[[^\]]+\]/.test(n)||/\s-\s\d{1,4}(v\d)?\s*[\[(]/.test(n)||/\b(anime|fansub)\b/i.test(n))return["🍥 Anime","kan"];
 if(/\bS\d{1,2}(E\d{1,3})?\b|\bseason[ ._-]?\d|\bcomplete[ ._-]series\b|\b\d{1,2}x\d{2}\b/i.test(n))return["📺 TV","ktv"];
 if(/\b(flac|mp3|320kbps|discography|album)\b/i.test(n))return["🎵 Music","kmu"];
 if(/\b(19|20)\d{2}\b/.test(n))return["🎬 Movie","kmv"];
