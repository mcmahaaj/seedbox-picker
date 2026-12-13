let lastResults=[];
const BCATS=[["movies","🎬","Movies"],["tv","📺","TV"],["anime","🍥","Anime"],["music","🎵","Music"],["audiobooks","🎧","Audiobooks"],["books","📚","Books"],["games","🎮","Games"],["apps","💾","Apps"]];
const BRANGES=[[1,"24 hrs"],[2,"2 days"],[3,"3 days"],[7,"1 week"],[14,"2 weeks"],[30,"1 month"]];
const BSORTS=[["seeders","Most seeded"],["grabs","Most snatched"],["new","Newest"]];
let bcat=localStorage.bcat||"movies",bdays=+(localStorage.bdays||1),bsort=localStorage.bsort||"seeders",browsing=true;
function renderDisc(){
 $("cats").innerHTML=BCATS.map(([k,e,n])=>`<button class="cat ${k==bcat?"on":""}" onclick="setB('cat','${k}')"><span class="o">${e}</span>${n}</button>`).join("");
 $("ranges").innerHTML=BRANGES.map(([d,n])=>`<button class="${d==bdays?"on":""}" onclick="setB('days',${d})">${n}</button>`).join("");
 $("sorts").innerHTML=BSORTS.map(([k,n])=>`<button class="${k==bsort?"on":""}" onclick="setB('sort','${k}')">${n}</button>`).join("");
 const c=BCATS.find(x=>x[0]==bcat),r=BRANGES.find(x=>x[0]==bdays);
 $("dtitle").textContent=(bsort=="new"?"Newest in ":"Top ")+c[2];$("dsub").textContent=`from the past ${r[1].replace("24 hrs","day").replace(/^1 /,"")}, on your trackers`;
}
function libForCat(k){const want={movies:"movie",tv:"tv",anime:"anime",music:"music",audiobooks:"audio",books:"book"}[k];if(!want)return -1;
 return libs.findIndex(l=>{const n=l.name.toLowerCase();return want=="tv"?(n.includes("tv")||n.includes("show")):want=="book"?n.includes("book")&&!n.includes("audio"):n.includes(want)})}
function setB(what,v){if(what=="cat"){bcat=v;localStorage.bcat=v;const i=libForCat(v);if(i>=0&&libs[i]!==lib)pickLib(i)}
 if(what=="days"){bdays=v;localStorage.bdays=v}if(what=="sort"){bsort=v;localStorage.bsort=v}renderDisc();loadBrowse()}
let browseSeq=0;
async function loadBrowse(refresh,quiet){
 browsing=true;$("disc").style.display="block";renderDisc();const my=++browseSeq;
 if(!quiet)$("sres").innerHTML=pixLoader("Pix is checking what's hot on your trackers…","Longer time ranges take a little longer",5);
 try{const d=await api("/api/browse?"+new URLSearchParams({cat:bcat,days:bdays,sort:bsort,...(refresh?{refresh:1}:{})}));if(my!=browseSeq||!browsing)return;
  showResults(d.results,true,d.note+(d.updating?(d.note?" · ":"")+"Showing results from "+Math.max(1,Math.round(d.age/60))+" min ago, updating…":""));
  clearTimeout(window._brT);if(d.updating&&(window._brN=(refresh?0:(window._brN||0))+1)<20)window._brT=setTimeout(()=>{if(my==browseSeq&&browsing)loadBrowse(false,true)},8000);else window._brN=0}
 catch(e){if(my==browseSeq)$("sres").innerHTML=`<div class="warn" style="padding:10px">${esc(e.message)}</div>`}
}
function ago(iso){let h=(Date.now()-new Date(iso))/36e5;if(isNaN(h))return"";h=Math.max(h,0);return h<1?Math.max(1,Math.round(h*60))+"m ago":h<48?Math.round(h)+"h ago":Math.round(h/24)+"d ago"}
function qual(n){const b=[],t=" "+n.replace(/[._]/g," ")+" ";
 if(/\b(2160p|4k|uhd)\b/i.test(t))b.push(["k4","4K"]);else if(/\b1080[pi]\b/i.test(t))b.push(["hd","1080p"]);else if(/\b720p\b/i.test(t))b.push(["hd7","720p"]);else if(/\b(480p|576p|dvdrip|sdtv)\b/i.test(t))b.push(["sd","SD"]);
 if(/\b(dv|dovi|dolby vision)\b/i.test(t))b.push(["fx","DV"]);else if(/\bhdr(10)?(\+|plus)?\b/i.test(t))b.push(["fx","HDR"]);
 if(/\bremux\b/i.test(t))b.push(["rx","REMUX"]);
 return b.length?`<span class="qb">${b.map(([c,x])=>`<i class="${c}">${x}</i>`).join("")}</span>`:""}
let wantItems=[],wantShow="missing";
function wantFile(f){if(!f)return;const r=new FileReader();r.onload=()=>{$("wtext").value=r.result;$("wurl").value="";wantCheck()};r.readAsText(f)}
async function wantCheck(){
 const text=$("wtext").value,useText=$("wtextwrap").style.display!="none"&&text.trim(),url=useText?"":$("wurl").value.trim();if(url)localStorage.wurl=url;
 $("wsum").innerHTML=pixLoader("Pix is reading your list and checking Plex…","Big lists take a minute",4);$("wres").innerHTML="";
 try{const d=await api("/api/wantlist",{method:"POST",headers:{"Content-Type":"application/json"},body:JSON.stringify({url,text:useText?text:"",kind:$("wkind").value})});
  wantItems=d.items.map((x,i)=>({...x,n:i+1}));wantD={...d,items:null};wantSave();wantSummary(d.have);
 }catch(e){$("wsum").innerHTML=`<div class="warn" style="margin:10px 2px">${esc(e.message)}</div>`;if(/Ctrl\+A/.test(e.message)){$("wtextwrap").style.display="block";$("wtext").focus()}}
}
let wantD=null;
function wantSummary(have){const d=wantD;if(!d)return;const pct=d.total?Math.round(100*have/d.total):0;
  $("wsum").innerHTML=`<div class="wsum"><div class="wring" style="background:conic-gradient(var(--ok) ${pct}%,#253047 0)"><span>${pct}%</span></div>
   <div><b>You have ${have} of ${d.total}</b><div class="muted">${d.total-have} still to get · checked ${d.plex!=null?d.plex+" titles in Plex and ":""}${d.scanned} items in your Plex folders</div></div>
   <span style="flex:1"></span><div class="pills wtabs" id="wtabs"></div></div>`;renderWant()}
function wantSave(){try{localStorage.wantLast=JSON.stringify({items:wantItems,d:wantD})}catch(e){}}
function renderWant(){
 $("wtabs").innerHTML=[["missing","Missing"],["have","Have"],["all","All"]].map(([k,n])=>`<button class="${k==wantShow?"on":""}" onclick="wantShow='${k}';renderWant()">${n}</button>`).join("");
 const list=wantItems.filter(x=>wantShow=="all"||(wantShow=="have")==x.have);
 $("wres").innerHTML=list.length?`<div class="wlist">${list.map(x=>`<div class="wi ${x.have?"have":""}"><span class="n">${x.n}</span><span>${esc(x.title)} <span class="y">${x.year||""}</span>${x.close&&!x.have?`<span class="cl" title="Closest name in your library. If that's the same film, click Have it">≈ ${esc(x.close)}</span>`:""}</span>
  <span class="wb">${x.have?`<span class="badge inplex">🎬 ${x.manual?"Have it (marked)":x.where?"Have it · "+esc(x.where):"Have it"}</span><button class="btn sm mk" title="Not actually in Plex" onclick="wantMark(${x.n},false)">✕</button>`:`<button class="btn sm mk" title="I already have this" onclick="wantMark(${x.n},true)">✓ I have it</button><button class="btn sm cget" onclick='wantFind(${esc(JSON.stringify(x.title+(x.year?" "+x.year:"")))})'>🔍 Find</button>`}</span></div>`).join("")}</div>`:'<div class="muted" style="padding:8px">Nothing here.</div>'}
async function wantMark(n,have){const x=wantItems.find(i=>i.n==n);if(!x)return;
 try{await api("/api/wantlist/mark",{method:"POST",headers:{"Content-Type":"application/json"},body:JSON.stringify({title:x.title,year:x.year,have})});
  x.have=have;x.manual=true;wantSave();const h=wantItems.filter(i=>i.have).length;wantSummary(h)}catch(e){alert(e.message)}}
function wantFind(q){const st=colState();if(st.find){toggleCol("find")}
 const i=libForCat($("wkind").value=="tv"?"tv":"movies");if(i>=0&&libs[i]!==lib)pickLib(i);
 $("q").value=q;$("qcat").value=$("wkind").value=="tv"?"tv":"movies";doSearch();$("findpane").scrollIntoView({behavior:"smooth",block:"start"})}
