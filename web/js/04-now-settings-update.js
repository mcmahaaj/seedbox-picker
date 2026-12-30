let lastJobs=[],lastAutos=[];
async function resolveAuto(id,action){try{await api("/api/auto/resolve",{method:"POST",headers:{"Content-Type":"application/json"},body:JSON.stringify({id,action})})}catch(e){alert(e.message||e)}autos()}
async function autos(){
 let d;try{d=await api("/api/auto")}catch(e){return}
 const sig=d.items.map(a=>a.id+a.status).join();const changed=window._autoSig!=null&&window._autoSig!=sig;window._autoSig=sig;
 lastAutos=d.items;paintGrabs();renderNow();hub();if(changed)torrents();
}
function stepHtml(cls,ic,label,pct,mini){return `<div class="step ${cls}"><span class="ic">${ic}</span>${label}${mini?`<div class="mini"><div style="width:${pct||0}%"></div></div>`:""}</div>`}
function renderNow(){
 const cutoff=Date.now()/1000-6*3600,cards=[];
 const autoJobs=new Set(lastAutos.map(a=>a.job).filter(Boolean));
 for(const a of lastAutos){
  if(!(a.status=="downloading"||a.status=="copying"||a.added>cutoff))continue;
  const dl=a.status=="downloading",cp=a.status=="copying",ok=a.status=="copied",bad=a.status=="error",cx=a.status=="cancelled";
  const s1=dl?stepHtml("act","⬇",`On seedbox ${a.pct!=null?a.pct+"%":"(starting...)"}`+(a.down_rate?`<br><span class="muted">${fmt(a.down_rate)}/s</span>`:""),a.pct,true):stepHtml(cx?"":"ok","☁","Downloaded");
  const s2=cp?stepHtml("act cp","🚚",`Copying ${a.copy_pct||0}%`,a.copy_pct,true):ok?stepHtml("ok","🚚","Copied"):bad?stepHtml("bad","⚠️","Problem"):stepHtml("","🚚","Copy to Plex");
  const s3=ok?stepHtml("ok",libEmoji(a.library),"In Plex"):stepHtml("",libEmoji(a.library),a.library);
  cards.push({live:dl||cp,t:a.added,html:`<div class="nc ${dl||cp?"live":"fin"} ${cp?"cping":""}"><div class="tt" title="${esc(a.title||a.name)}">${dl?'<span class="livetag">DOWNLOADING</span>':cp?'<span class="livetag">COPYING</span>':""}${esc(a.name)}</div>
   <span class="x">${dl?`<span class="link" onclick="cancelAuto('${a.id}')">cancel</span>`:(cp||bad)?`<span class="link" title="Copy again; files already there are skipped" onclick="resolveAuto('${a.id}','retry')">retry</span> · <span class="link" title="Mark as copied (changes no files)" onclick="resolveAuto('${a.id}','done')">mark done</span>`:cx?'<span class="muted">cancelled</span>':""}</span>
   <div class="steps">${s1}<span class="ar">➜</span>${s2}<span class="ar">➜</span>${s3}</div>
   <div class="d">→ ${esc(a.dest)}${a.note&&!ok?" · "+esc(a.note):""}</div></div>`});
 }
 for(const j of lastJobs){
  if(autoJobs.has(j.id))continue;
  const live=j.status=="running"||j.status=="queued";if(!live&&(j.finished||0)<cutoff)continue;
  const pct=j.status=="done"?100:(j.bytes_total?Math.round(j.bytes_done/j.bytes_total*100):0);
  const name=j.items.length==1?j.items[0].split("/").pop():`${j.items.length} items`;
  const s2=live?stepHtml("act cp","🚚",`Copying ${pct}%`,pct,true):j.status=="done"?stepHtml("ok","🚚","Copied"):stepHtml("bad","⚠️","Problem");
  const s3=j.status=="done"?stepHtml("ok",libEmoji(j.library),"In Plex"):stepHtml("",libEmoji(j.library),j.library);
  cards.push({live,t:j.started,html:`<div class="nc ${live?"live cping":"fin"}"><div class="tt" title="${esc(name)}">${live?'<span class="livetag">COPYING</span>':""}${esc(name)}</div>
   <div class="steps">${stepHtml("ok","☁","On seedbox")}<span class="ar">➜</span>${s2}<span class="ar">➜</span>${s3}</div>
   <div class="d">→ ${esc(j.dest)}${j.current&&live?" · now: "+esc(j.current):""}</div></div>`});
 }
 cards.sort((a,b)=>(b.live-a.live)||(b.t-a.t));
 $("now").style.display=cards.length?"block":"none";
 const live=cards.filter(c=>c.live),fin=cards.filter(c=>!c.live).slice(0,12);
 $("nowcards").innerHTML=live.length?live.map(c=>c.html).join(""):'<div class="nonelive">Nothing moving right now.</div>';
 $("findrawer").style.display=fin.length?"block":"none";
 $("finsum").textContent=`Finished recently (${fin.length})`;
 $("fincards").innerHTML=fin.map(c=>c.html).join("");
 $("nowsum").textContent=live.length?`${live.length} moving now`+(fin.length?` · ${fin.length} finished`:""):`${fin.length} finished recently`;
}
async function cancelAuto(id){if(!confirm("Stop auto-copying this one? (The download on the seedbox is left alone.)"))return;
 await api("/api/auto/cancel",{method:"POST",headers:{"Content-Type":"application/json"},body:JSON.stringify({id})});autos()}
function pxShow(st){document.querySelectorAll(".pxbox").forEach(b=>{
  b.querySelector(".pxgo").disabled=!!st.running;b.querySelector(".pxgo").textContent=st.found&&!st.running?"⚡ Connect the Prowlarr on this PC":"⚡ Set up Prowlarr for me";
  b.querySelector(".pxstat").innerHTML=st.error?`<div class="warn" style="margin-top:8px">${esc(st.error)}</div>`:st.running?`<div style="margin-top:8px"><span class="spin"></span> ${esc(st.step)}</div>`:st.done?`<div class="ok" style="margin-top:8px">${esc(st.step)} Next: open <a href="${esc(st.url.replace("127.0.0.1",location.hostname))}" target="_blank">Prowlarr</a> → Indexers → Add Indexer, pick your trackers and sign in to them there. They show up here by themselves.</div>`:""})}
async function pxPoll(once){try{const st=await api("/api/prowlarr/setup");pxShow(st);
  if(st.done&&!once){const se=await api("/api/search_enabled");if(se.enabled){$("nosearch").style.display="none";$("findpane").style.display="block";loadBrowse()}}
  if(st.running)setTimeout(()=>pxPoll(false),2000)}catch(e){}}
async function pxSetup(){try{await api("/api/prowlarr/setup",{method:"POST"});pxPoll(false)}catch(e){alert(e.message)}}
async function openSettings(){$("crowdon").checked=!localStorage.crowdOff;
 const s=await api("/api/settings");$("s_url").value=s.prowlarr_url;$("s_key").value="";$("s_upd").value=s.update_source;
 let opts="";try{const f=await api("/api/seedbox_folders");opts=f.folders.map(p=>`<option value="${esc(p)}">`).join("")}catch(e){}
 $("s_dirs").innerHTML=`<datalist id="sfolders">${opts}</datalist>`+Object.entries(s.seedbox_dirs).map(([n,d])=>`<div style="display:grid;grid-template-columns:130px 1fr 140px;gap:8px;align-items:center;margin:4px 0"><span>${libEmoji(n)} ${esc(n)}</span><input class="sdir" list="sfolders" data-n="${esc(n)}" value="${esc(d)}" placeholder="/files/..." style="padding:8px;border-radius:10px;border:1px solid var(--line);background:#0f131c;color:var(--txt)"><input class="slbl" data-n="${esc(n)}" value="${esc(s.seedbox_labels[n]||"")}" placeholder="ruTorrent label (optional)" title="Label put on torrents sent to this library (ruTorrent). Leave empty for none." style="padding:8px;border-radius:10px;border:1px solid var(--line);background:#0f131c;color:var(--txt)"></div>`).join("");
 $("s_pin").value="";$("s_pinst").innerHTML=s.has_pin?'<span class="ok">PIN is set ✓</span> Your phone can open the app over Tailscale. Type a new one to change it.':'<span class="warn">No PIN yet.</span> Set one so your phone can open the app over Tailscale.';$("s_pinclr").style.display=s.has_pin?"":"none";
 loadPlexWatch();$("s_has").innerHTML=s.has_key?'<span class="ok">(saved ✓)</span>':"";$("s_msg").innerHTML="";$("smodal").classList.add("show");pxPoll(true);
}
let plexBusy=false;
function plexPill(w){const p=$("plexpill");if(!p||plexBusy)return;
 const[c,t]=w.held_off?["off","Plex off"]:w.live?["ok","Plex running"]:w.state=="restarting"||w.state=="starting"?["wait","Plex starting..."]:
  w.state=="updating"?["upd","Plex updating"]:w.state=="hung"?["bad","Plex not responding"]:["bad","Plex down"];
 p.className="plexpill "+c+(w.can_power?"":" nopow");p.querySelector(".plab").textContent=t;
 p.title=w.msg+(w.enabled&&!w.held_off?" Auto-restart is on.":"");
 const a=$("arpill");if(a){a.style.display=w.state=="unsupported"?"none":"";a.className="plexpill arpill"+(w.enabled?" on":"")+(w.enabled&&w.held_off?" paused":"");
  a.querySelector(".plab").textContent="Auto-restart "+(w.enabled?(w.held_off?"paused":"on"):"off");$("arsw").checked=w.enabled;
  a.title=w.enabled?(w.held_off?"Auto-restart is on, but paused while you have Plex switched off.":"Auto-restart is on: Plex is started again by itself if it crashes, closes or freezes."):"Auto-restart is off: if Plex stops, it stays stopped."}$("plexsw").checked=!w.held_off&&(w.live||["restarting","starting","hung","updating"].includes(w.state))}
async function plexPoll(){try{plexPill(await api("/api/plexwatch"))}catch(e){}}
async function plexPower(cb){const on=cb.checked;
 if(!on&&!confirm("Switch off Plex Media Server?\n\nAnyone watching right now will be cut off, and auto-restart stays paused until you switch it back on."))
  {cb.checked=true;return}
 plexBusy=true;cb.disabled=true;const p=$("plexpill");p.className="plexpill wait";p.querySelector(".plab").textContent=on?"Starting Plex...":"Stopping Plex...";
 try{const w=await api("/api/plex/power",{method:"POST",headers:{"Content-Type":"application/json"},body:JSON.stringify({on})});plexBusy=false;plexPill(w)}
 catch(e){plexBusy=false;alert(e.message);plexPoll()}cb.disabled=false;
 if(on)[4,10,20,35,60].forEach(s=>setTimeout(plexPoll,s*1000))}
function showPlexWatch(w){plexPill(w);const dot={ok:"🟢",off:"⚪",down:"🔴",hung:"🟠",restarting:"🟡",updating:"🔵",gave_up:"🔴",error:"🔴",unsupported:"⚪",starting:"⚪",stopped:"⚪"}[w.state]||"⚪";
 $("pw_on").checked=w.enabled;$("pw_on").disabled=w.state=="unsupported";$("pw_stat").innerHTML=`${dot} ${esc(w.msg)}`;
 $("pw_log").innerHTML=w.events.length?"Recent: "+w.events.slice(0,5).map(e=>`<div>${esc(new Date(e.t*1000).toLocaleString([], {month:"short",day:"numeric",hour:"numeric",minute:"2-digit"}))}: ${esc(e.msg)}</div>`).join(""):""}
async function loadPlexWatch(){try{showPlexWatch(await api("/api/plexwatch"))}catch(e){$("pw_stat").textContent=""}}
async function setPlexWatch(on){try{showPlexWatch(await api("/api/plexwatch",{method:"POST",headers:{"Content-Type":"application/json"},body:JSON.stringify({enabled:on})}));setTimeout(loadPlexWatch,4000)}catch(e){$("pw_stat").innerHTML=`<span class="warn">${esc(e.message)}</span>`;plexPoll()}}
async function clearPin(){if(!confirm("Remove the PIN? Devices at home won't need it, and Tailscale (your phone away from home) will be locked out."))return;
 try{await api("/api/settings",{method:"POST",headers:{"Content-Type":"application/json"},body:JSON.stringify({clear_pin:true})});openSettings()}catch(e){$("s_msg").innerHTML=`<span class="warn">${esc(e.message)}</span>`}}
async function saveSettings(){
 $("s_msg").innerHTML='<span class="muted">Saving...</span>';
 try{const r=await api("/api/settings",{method:"POST",headers:{"Content-Type":"application/json"},body:JSON.stringify({prowlarr_url:$("s_url").value,prowlarr_api_key:$("s_key").value,update_source:$("s_upd").value,access_pin:$("s_pin").value,seedbox_dirs:Object.fromEntries([...document.querySelectorAll(".sdir")].map(i=>[i.dataset.n,i.value])),seedbox_labels:Object.fromEntries([...document.querySelectorAll(".slbl")].map(i=>[i.dataset.n,i.value]))})});
  $("s_msg").innerHTML=`<span class="ok">Saved.</span> ${esc(r.prowlarr||"")}`;
  const se=await api("/api/search_enabled");if(se.enabled){$("findpane").style.display="block";autos();loadBrowse()}
  if($("s_pin").value){$("s_pin").value="";$("s_pinst").innerHTML='<span class="ok">PIN is set ✓</span> Your phone can open the app over Tailscale. Type a new one to change it.';$("s_pinclr").style.display=""}
  checkUpdate();
 }catch(e){$("s_msg").innerHTML=`<span class="warn">${esc(e.message)}</span>`}
}
async function checkUpdate(){
 try{const u=await api("/api/update/check");const rv=u.running||u.current;if(window._ver&&window._ver!=rv){location.reload();return}window._ver=rv;$("ver").textContent="v"+rv+(u.running&&u.current&&u.running!=u.current?" · restart to finish v"+u.current:"");$("upd").style.display=u.available?"block":"none";
  if(u.pending)updWaiting()}catch(e){}
}
function updWaiting(){
 $("upd").textContent="⏳ Update waits for the copy to finish, then installs";
 if(!window._updPoll)window._updPoll=setInterval(checkUpdate,8000);
}
async function doUpdate(){
 const busy=lastJobs.some(j=>j.status=="running"||j.status=="queued");
 if(!confirm(busy?"A copy is running. The update will wait until it finishes, then install and restart by itself (copies are never cut off). OK?":"Install the update now? The app restarts itself (takes ~20 seconds). Your settings and password are kept."))return;
 $("upd").textContent="Updating...";
 const waitBack=()=>{$("upd").textContent="Restarting... (about 20s)";
  const t=setInterval(async()=>{try{const r=await fetch("/api/config",{cache:"no-store"});if(r.ok){clearInterval(t);location.reload()}}catch(e){}},2500)};
 try{const r=await api("/api/update/apply",{method:"POST"});if(r.deferred){updWaiting();return}waitBack()}
 catch(e){if(e instanceof TypeError){waitBack()}else{alert(e.message);$("upd").textContent="✨ Update available, click to install"}}
}
