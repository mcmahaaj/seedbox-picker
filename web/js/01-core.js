let cur="",root="",picked=new Map(),libs=[],lib=null,folder="",tors=new Map(),lastEntries=null,showPaused=false,pendingCheck=null,openJ=new Set(),openM=new Set();
const fmt=n=>{const u=["B","KB","MB","GB","TB"];let i=0;while(n>=1024&&i<4){n/=1024;i++}return (i?n.toFixed(1):n)+" "+u[i]};
const esc=s=>String(s).replace(/[&<>"']/g,c=>({"&":"&amp;","<":"&lt;",">":"&gt;",'"':"&quot;","'":"&#39;"}[c]));
const $=id=>document.getElementById(id);
async function api(url,opt){let r=await fetch(url,opt);if(r.status==401){await askPin();r=await fetch(url,opt)}if(!r.ok){let t=await r.text();const m=t.match(/<p>(.*?)<\/p>/s);t=m?m[1]:t;const ta=document.createElement("textarea");ta.innerHTML=t;throw new Error(ta.value)}return r.json()}
async function askPin(){let msg="Access PIN";for(let i=0;i<5;i++){const pin=prompt(msg);if(pin===null)return;const r=await fetch("/api/login",{method:"POST",headers:{"Content-Type":"application/json"},body:JSON.stringify({pin})});if(r.ok)return;let j={};try{j=await r.json()}catch(e){}msg=(j.error||"Wrong PIN.")+" Access PIN";if(r.status==429){alert(j.error);return}}}
const libEmoji=n=>{n=n.toLowerCase();return n.includes("movie")?"🎬":n.includes("tv")||n.includes("show")?"📺":n.includes("anime")?"🍥":n.includes("audio")||n.includes("book")?"🎧":n.includes("music")?"🎵":"📁"};
async function init(){
 const c=await api("/api/config");root=c.root;libs=c.libraries;
 $("libs").innerHTML=libs.map((l,i)=>`<div class="lib" data-i="${i}" onclick="pickLib(${i})"><div class="e">${libEmoji(l.name)}</div><div class="t">${esc(l.name)}</div></div>`).join("");
 pickLib(0);
 load(c.start||root);setInterval(jobs,2000);jobs();
 if(false&&c.can_add){const d=$("drop");d.style.display="block";  /* drop zone retired: it couldn't confirm the destination folder */
  d.ondragover=e=>{if(window._dragPane)return;e.preventDefault();d.classList.add("over")};d.ondragleave=()=>d.classList.remove("over");
  d.ondrop=e=>{if(window._dragPane)return;e.preventDefault();d.classList.remove("over");sendTorrents(e.dataTransfer.files)}}
 torrents();setInterval(torrents,5000);
 try{const se=await api("/api/search_enabled");if(se.enabled){$("findpane").style.display="block";loadBrowse();loadIndexerNames()}else{$("nosearch").style.display="block";pxPoll(true)}}catch(e){}
 applyCols();try{paneInit()}catch(e){console.error("panel order",e)}if(localStorage.finOpen)$("findrawer").open=true;if(localStorage.wurl)$("wurl").value=localStorage.wurl;
 try{const w=JSON.parse(localStorage.wantLast||"null");if(w&&w.items){wantItems=w.items;wantD=w.d;wantSummary(wantItems.filter(i=>i.have).length)}}catch(e){}
 renderSortHead();autos();setInterval(autos,3000);
 checkUpdate();setInterval(checkUpdate,10*60*1000);try{missHubInit()}catch(e){console.error(e)}plexPoll();setInterval(plexPoll,15000);
}
