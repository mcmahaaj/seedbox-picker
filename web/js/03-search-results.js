let resSort="seeders",resRanked=false,resNote="";
const RSORT={seeders:(a,b)=>b.seeders-a.seeders||(b.grabs||0)-(a.grabs||0),grabs:(a,b)=>(b.grabs||0)-(a.grabs||0)||b.seeders-a.seeders,
 size:(a,b)=>b.size-a.size,new:(a,b)=>(b.date||"").localeCompare(a.date||"")};
let resDir=1;
function sortRes(k){if(k==resSort)resDir=-resDir;else resDir=1;resSort=k;if(browsing&&k!="size"){bsort=k;localStorage.bsort=k;renderDisc()}showResults(lastResults,resRanked,resNote,true)}
function showResults(list,ranked,note,keep){if(!keep&&browsing){resSort=bsort;resDir=1}resRanked=ranked;resNote=note||"";const cmp=RSORT[resSort]||RSORT.seeders;list=[...list].sort((a,b)=>cmp(a,b)*resDir);lastResults=list;
 const hd=[["size","Size"],["seeders","▲ Seeds"],["grabs","⤓ Snatched"]].map(([k,n])=>`<span class="${resSort==k?"on":""}" onclick="sortRes('${k}')" title="Click again to reverse">${n}${resSort==k?(resDir>0?" ▼":" ▲"):""}</span>`).join("");
 $("sres").innerHTML=(note?`<div class="muted" style="padding:6px 10px">${esc(note)}</div>`:"")+(list.length?`<div class="reshead ${ranked?"ranked":""}">${ranked?"<span class='l'>#</span>":""}<span class="l" style="cursor:pointer" onclick="sortRes('new')">${resSort=="new"?`<b style='color:var(--seed2)'>${resDir>0?"Newest first":"Oldest first"}</b>`:"Name · age"}</span>${hd}<span></span></div>`:"")+(list.length?list.map((r,i)=>`<div class="res ${ranked?"ranked":""}">${ranked?`<span class="rank">${i+1}</span>`:""}<div class="t"><div title="${esc(r.title)}">${qual(r.title)}${esc(r.title)}</div>
   <div class="meta"><span class="ix">${esc(r.indexer)}</span>${esc(r.cats.filter(Boolean).join(" · "))}${r.date?" · "+ago(r.date):""}</div></div>
   <span class="sz">${fmt(r.size)}</span><span class="seed" title="seeders / leechers">▲${r.seeders}</span><span class="grab" title="times snatched">⤓${r.grabs||0}</span>
   <span class="rget">${haveBadge(r.title)}<button class="get${haveDim(r.title)?" dim":""}" id="get${i}" onclick="grab(${i})" ${haveDim(r.title)?`title="${haveTip(r.title,"Get")}"`:""} ${grabAttr(r.url)}</button></span></div>`).join(""):'<div class="muted" style="padding:10px">Nothing here for that time range.</div>');
 qClearShow();checkInPlex(list.map(r=>r.title))}
function qClearShow(){$("qclear").style.display=($("q").value||!browsing)?"block":"none"}
function clearSearch(){$("q").value="";lastResults=[];loadBrowse();qClearShow();$("q").focus()}
function colState(){try{return JSON.parse(localStorage.collapsed||"{}")}catch(e){return{}}}
/* Panel order: drag the ⠿ handle or use ↑ ↓ to stack the left panels however you like */
function paneKey(el){return el.dataset.col||(el.id=="nosearch"?"find":el.id)}
function paneGroups(){const lc=document.querySelector(".leftcol");const g={},order=[];
 [...lc.children].forEach(el=>{if(el.tagName!="SECTION")return;const k=paneKey(el);if(!g[k]){g[k]=[];order.push(k)}g[k].push(el)});return {lc,g,order}}
function paneVisibleOrder(){return paneGroups().order}  /* Discover always shows one of its two panes */
function setPaneOrder(ord,flash){const {lc,g,order}=paneGroups();const full=ord.filter(k=>g[k]).concat(order.filter(k=>!ord.includes(k)));
 full.forEach(k=>g[k].forEach(el=>lc.appendChild(el)));localStorage.paneOrder=JSON.stringify(full);paneArrows();
 if(flash)(g[flash]||[]).forEach(el=>{el.classList.remove("moved");void el.offsetWidth;el.classList.add("moved")})}
function paneArrows(){const vis=paneVisibleOrder();document.querySelectorAll(".leftcol>section>.ph>.mv").forEach(m=>{const k=m.dataset.k,i=vis.indexOf(k);
 m.querySelector(".up").disabled=i<=0;m.querySelector(".dn").disabled=i<0||i>=vis.length-1})}
function paneMove(k,d){const vis=paneVisibleOrder(),i=vis.indexOf(k),j=i+d;if(i<0||j<0||j>=vis.length)return;
 const {order}=paneGroups();const a=order.indexOf(k),b=order.indexOf(vis[j]);order.splice(a,1);order.splice(b,0,k);setPaneOrder(order,k)}
function paneInit(){const {g}=paneGroups();
 Object.keys(g).forEach(k=>g[k].forEach(el=>{const ph=el.querySelector(":scope>.ph");if(!ph||ph.querySelector(".mv"))return;
  const m=document.createElement("span");m.className="mv";m.dataset.k=k;
  m.innerHTML='<button class="up" title="Move up">↑</button><button class="dn" title="Move down">↓</button><span class="grip" title="Drag to reorder" draggable="true">⠿</span>';
  m.addEventListener("click",e=>e.stopPropagation());
  m.querySelector(".up").onclick=()=>paneMove(k,-1);m.querySelector(".dn").onclick=()=>paneMove(k,1);
  const grip=m.querySelector(".grip");
  grip.addEventListener("dragstart",e=>{window._dragPane=k;e.dataTransfer.effectAllowed="move";try{e.dataTransfer.setData("text/plain",k);e.dataTransfer.setDragImage(el,30,20)}catch(_){}el.classList.add("dragging")});
  grip.addEventListener("dragend",()=>{window._dragPane=null;document.querySelectorAll(".leftcol>section").forEach(s=>s.classList.remove("dragging","dropbefore","dropafter"))});
  /* touch / pen: press the handle and slide */
  grip.addEventListener("pointerdown",e=>{if(e.pointerType=="mouse")return;e.preventDefault();window._dragPane=k;el.classList.add("dragging");
   const mv=ev=>paneHover(ev.clientY),up=ev=>{document.removeEventListener("pointermove",mv);document.removeEventListener("pointerup",up);paneDrop(ev.clientY)};
   document.addEventListener("pointermove",mv);document.addEventListener("pointerup",up)});
  ph.appendChild(m)}));
 const lc=document.querySelector(".leftcol");
 lc.addEventListener("dragover",e=>{if(!window._dragPane)return;e.preventDefault();e.dataTransfer.dropEffect="move";paneHover(e.clientY)});
 lc.addEventListener("drop",e=>{if(!window._dragPane)return;e.preventDefault();paneDrop(e.clientY)});
 let saved=[];try{saved=JSON.parse(localStorage.paneOrder||"[]")}catch(_){}
 if(saved.includes("seed")&&!saved.includes("act"))saved.splice(saved.indexOf("seed"),0,"act");
 setPaneOrder(saved)}
function paneTarget(y){const vis=[...document.querySelectorAll(".leftcol>section")].filter(s=>s.style.display!="none"&&paneKey(s)!=window._dragPane);
 for(const s of vis){const r=s.getBoundingClientRect();if(y<r.top+r.height/2)return {el:s,before:true}}
 return vis.length?{el:vis[vis.length-1],before:false}:null}
function paneHover(y){document.querySelectorAll(".leftcol>section").forEach(s=>s.classList.remove("dropbefore","dropafter"));
 const t=paneTarget(y);if(t)t.el.classList.add(t.before?"dropbefore":"dropafter")}
function paneDrop(y){const k=window._dragPane;const t=paneTarget(y);
 document.querySelectorAll(".leftcol>section").forEach(s=>s.classList.remove("dragging","dropbefore","dropafter"));window._dragPane=null;
 if(!k||!t)return;const {order}=paneGroups();order.splice(order.indexOf(k),1);let i=order.indexOf(paneKey(t.el));if(!t.before)i++;order.splice(i,0,k);setPaneOrder(order,k)}
function applyCols(){const st=colState();document.querySelectorAll("[data-col]").forEach(el=>el.classList.toggle("collapsed",!!st[el.dataset.col]))}
function toggleCol(k){const st=colState();st[k]=!st[k];localStorage.collapsed=JSON.stringify(st);applyCols();if(k=="miss"&&!st[k])pinCollapse()}
let indexers=null,searchSeq=0;
async function loadIndexerNames(){try{if(indexers===null)indexers=(await api("/api/indexers")).indexers;const n=indexers.map(i=>i.name).filter(Boolean);
 if(n.length)$("q").placeholder="🔍 Search "+(n.length<=3?n.join(" & "):n.slice(0,2).join(", ")+` + ${n.length-2} more`)+"..."}catch(e){}}
async function doSearch(){
 const q=$("q").value.trim();if(!q){clearSearch();return}
 browsing=false;browseSeq++;$("disc").style.display="none";const my=++searchSeq,cat=$("qcat").value;
 $("sres").innerHTML=pixLoader("Pix is searching your trackers…","",5);qClearShow();
 if(indexers===null){try{indexers=(await api("/api/indexers")).indexers}catch(e){indexers=[]}}
 const ixs=indexers.length>1?indexers:[{id:"",name:"your trackers"}];
 const st=Object.fromEntries(ixs.map(i=>[i.id,"⏳"]));let all=[],errs=[];const t0=Date.now();
 const status=()=>ixs.map(i=>`${esc(i.name)} ${st[i.id]}`).join(" · ");
 const paint=()=>{if(my!=searchSeq)return;showResults(all,false,status());if(!all.length&&Object.values(st).includes("⏳"))$("sres").innerHTML=`<div class="muted" style="padding:10px">🔎 ${status()}</div>`};
 await Promise.all(ixs.map(async i=>{
  try{const d=await api("/api/search?"+new URLSearchParams({q,cat,indexer:i.id}));all=all.concat(d.results);st[i.id]=`✓ ${d.results.length} (${d.cached?"instant":((Date.now()-t0)/1000).toFixed(1)+"s"})`}
  catch(e){st[i.id]="⚠";errs.push(`${i.name}: ${e.message}`)}
  paint()}));
 if(my==searchSeq&&!all.length&&errs.length)$("sres").innerHTML=`<div class="warn" style="padding:10px">${esc(errs.join(" · "))}</div>`;
}
const KIND_LABEL={movies:"a movie",tv:"a TV show",anime:"anime",music:"music",audiobooks:"an audiobook",books:"a book"};
function resultKind(r,rel){const c=(r.cats||[]).join(" ").toLowerCase();
 if(c.includes("anime"))return "anime";if(c.includes("audiobook"))return "audiobooks";if(c.includes("audio")||c.includes("music"))return "music";
 if(c.includes("tv"))return "tv";if(c.includes("movie"))return "movies";if(c.includes("book"))return "books";
 return rel?"tv":""}
// What each Get button did, by download link, so it survives the lists redrawing.
const grabs={};
function grabLook(url){const g=grabs[url];if(!g)return {t:"Get"};
 if(g.sending)return {t:"Sending…",off:true};
 const a=(lastAutos||[]).find(x=>x.id==g.id);
 if(!a||a.status=="downloading")return {t:"Downloading…",off:true,tip:a&&a.pct!=null?`Seedbox download ${Math.floor(a.pct)}%`:"Downloading on the seedbox"};
 if(a.status=="copying")return {t:"Copying…",off:true,tip:"Copying to the Plex PC"};
 if(a.status=="copied")return {t:"✓ Done",off:true,tip:"Copied to the Plex PC"};
 if(a.status=="error")return {t:"⚠ Failed",off:true,tip:a.note||"See Transfers for details"};
 return {t:"Get"}}
// Ends a <button> tag: the link, the state and the label.
function grabAttr(url){const l=grabLook(url);return `data-g="${esc(url)}"${l.off?" disabled":""}${l.tip?` title="${esc(l.tip)}"`:""}>${l.t}`}
function paintGrabs(){document.querySelectorAll("button[data-g]").forEach(b=>{const l=grabLook(b.dataset.g);
 if(b.textContent!=l.t)b.textContent=l.t;b.disabled=!!l.off;if(l.tip)b.title=l.tip})}
async function grab(i,list,btnId){
 const r=(list||lastResults)[i];if(!folder){alert("Pick a drive on the Plex PC side first.");return}
 if(grabs[r.url]&&grabLook(r.url).off)return;
 grabs[r.url]={sending:true};paintGrabs();
 const undo=()=>{delete grabs[r.url];paintGrabs()};
 try{
 const rel=parseRelease(r.title),kc=resultKind(r,rel),kl=KIND_LABEL[kc]||"";
 let nolib="";if(kc){let ki=libForCat(kc);if(ki<0&&kc=="anime")ki=libForCat("tv");if(ki<0)nolib=`You don't have a ${kl} library, so it goes to ${lib.name}.`;else if(libs[ki]!==lib){pickLib(ki);await loadSubs()}}
 await autoPlace(r.title);
 const subfolder=subPath();
 const where=folder+(subfolder?"\\"+subfolder.replace(/\//g,"\\"):"");
 let sb="";try{const t=await api("/api/seedbox_target?"+new URLSearchParams({library:lib.name}));
  sb=t.kind=="folder"?`   ${t.where}`:t.kind=="default"?`   ${t.where||"your torrent app's default folder"} (no ${lib.name} folder set in ⚙ Settings)`:`   your torrent app's folder (sent via the watch folder ${t.where})`}catch(e){sb="   your torrent app's default folder"}
 const kind=nolib?`This looks like ${kl}. ${nolib}`:kc=="tv"&&rel?`This looks like a TV show (${rel.show}, season ${rel.season}), so it goes to ${lib.name}.`:kc?`This looks like ${kl}, so it goes to ${lib.name}.`:`This goes to your ${lib.name} library.`;
 if(!confirm(`Get "${r.title}" (${fmt(r.size)})?\n\n${kind}\n\n1. Downloads on your seedbox to:\n${sb}\n2. When finished, copies automatically to the Plex PC:\n   ${lib.name} → ${where}\n\nChange the library/drive on the right, or the seedbox folder in ⚙ Settings, if that's not right.`))return undo();
 $("mid").classList.add("dl");$("hubmsg").innerHTML="<b>⬇ Sending to the seedbox...</b>";hubLabel=["Sending to","seedbox"];updateGo();
 try{const d=await api("/api/grab",{method:"POST",headers:{"Content-Type":"application/json"},body:JSON.stringify({url:r.url,title:r.title,library:lib.name,folder,subfolder})});
  grabs[r.url]={id:d.id};paintGrabs();setTimeout(torrents,2000);autos();
 }catch(e){undo();alert(e.message)}
 }catch(e){undo();alert(e.message)}
}
