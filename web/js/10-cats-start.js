document.addEventListener("keydown",e=>{if(e.key=="Escape"){closeConfirm();$("smodal").classList.remove("show")}});
/* The house cats watch your mouse, and trot over to wherever you click */
(function(){const box=$("housecats");if(!box)return;const btn=$("beastbtn"),cats=[...box.querySelectorAll(".cat")],gap=[-64,0,66];
 let tx=null,busyUntil=0,leaving=false;const out=()=>!box.classList.contains("off")&&!leaving;
 const rnd=(a,b)=>a+Math.random()*(b-a),pick=a=>a[Math.floor(Math.random()*a.length)],yarnEl=box.querySelector(".yarn"),sched=(f,ms)=>setTimeout(f,ms);
 const W=()=>box.clientWidth,cw=c=>c.getBoundingClientRect().width||80,X=c=>parseFloat(c.style.left)||0;
 /* poses: lie (loaf), sit, stand (walks), str (stretch) */
 function P(c,p){if(p!="stand"){if(leaving)return;c._gid=(c._gid||0)+1;if(c.classList.contains("run")||c.style.transition.indexOf("left")>=0){const cur=getComputedStyle(c).left;c.style.transition="none";c.style.left=cur;c.classList.remove("run")}}clearTimeout(c._st);c.dataset.p=p}
 function settle(c,ms){clearTimeout(c._st);c._st=setTimeout(()=>{if(c.dataset.p=="stand"&&!c.classList.contains("run"))P(c,Math.random()<.55?"sit":"lie")},ms)}
 const face=(c,right)=>c.classList.toggle("r",!!right);
 const clear=c=>c.classList.remove("sleep","groom","lean-l","lean-r","wiggle","pounce","run","side","curl","roll");
 function wake(){cats.forEach(clear);gap.splice(0,3,-64,0,66)}
 /* keep off the app: the parts of the strip covered by panels or buttons are off-limits */
 function free(){const r=box.getBoundingClientRect(),top=r.bottom-130,bot=r.bottom,w=W(),bl=[];
  document.querySelectorAll("section,#go,#hubmsg:not(:empty)").forEach(el=>{if(box.contains(el))return;const q=el.getBoundingClientRect();if(!q.width||!q.height||q.bottom<top||q.top>bot)return;bl.push([q.left-r.left-8,q.right-r.left+8])});
  bl.sort((a,b)=>a[0]-b[0]);const fr=[];let x=0;for(const [a,b] of bl){if(a>x)fr.push([x,Math.min(a,w)]);x=Math.max(x,b)}if(x<w)fr.push([x,w]);return fr}
 function spot(c,x,anyZone){const fr=free(),n=cw(c),fits=fr.filter(z=>z[1]-z[0]>=n+8);if(!fits.length)return null;
  const cx=X(c)+n/2,home=fits.find(z=>cx>=z[0]&&cx<=z[1]);const pool=(!anyZone&&home)?[home]:fits;
  let best=null,bd=1e9;for(const z of pool){const lo=z[0]+4,hi=z[1]-n-4,l=Math.max(lo,Math.min(hi,x-n/2)),d=Math.abs(l+n/2-x);if(d<bd){bd=d;best=l}}return best}
 const tgt=(c,x)=>{const sp=spot(c,x);return sp==null?X(c):sp},bigZone=()=>{const fr=free();let z=[0,0];fr.forEach(f=>{if(f[1]-f[0]>z[1]-z[0])z=f});return z},eta=(c,x,spd)=>Math.max(350,Math.abs(tgt(c,x)-X(c))/(spd||80)*1000);
 /* walk (or trot when spd is high) to x at spd px/s; legs and bob match the pace */
 function go(c,x,spd,delay){spd=spd||80;delay=delay||0;const gid=c._gid=(c._gid||0)+1;
  sched(()=>{if(c._gid!==gid||leaving)return;const nx=tgt(c,x),old=X(c),ms=Math.max(350,Math.abs(nx-old)/spd*1000),up=c.dataset.p=="stand"?0:240;clear(c);P(c,"stand");
   if(Math.abs(nx-old)>3)face(c,nx>old);c.style.setProperty("--tilt",(nx<old?-2:2)+"deg");c.style.setProperty("--step",(spd>=150?.34:spd>=110?.44:.6)+"s");
   c.style.transition=`left ${ms}ms cubic-bezier(.3,.05,.6,.95) ${up}ms`;c.classList.add("run");c.style.left=nx+"px";
   sched(()=>{if(c._gid!==gid)return;c.classList.remove("run");c.style.transition="none";settle(c,rnd(1200,3500))},ms+up)},delay)}
 function snap(x){cats.forEach((c,i)=>{c.style.transition="none";c.style.left=Math.max(4,Math.min(W()-cw(c)-4,x+gap[i]-cw(c)/2))+"px"})}
 function place(x){let t=0;cats.forEach((c,i)=>{t=Math.max(t,eta(c,x+gap[i],95)+i*150);go(c,x+gap[i],95,i*150)});return t+300}
 function blinkLoop(){cats.forEach(c=>{if(Math.random()<.5&&!c.classList.contains("sleep")){c.classList.add("blink");setTimeout(()=>c.classList.remove("blink"),160)}});setTimeout(blinkLoop,rnd(2500,5000))}
 blinkLoop();
 function lieDown(c,cls,d){clear(c);P(c,"lie");if(cls){void c.offsetWidth;c.classList.add(cls);if(d)sched(()=>c.classList.remove(cls),d)}}
 function hopUp(c){clear(c);P(c,"stand");void c.offsetWidth;c.classList.add("roll");sched(()=>{c.classList.remove("roll");settle(c,rnd(1500,3000))},950)}
 function doStretch(c){clear(c);P(c,"str");sched(()=>{if(c.dataset.p=="str")P(c,"sit")},2300)}
 function doGroom(c){clear(c);P(c,"sit");void c.offsetWidth;c.classList.add("groom");sched(()=>c.classList.remove("groom"),1900)}
 const acts={
  wander(){let t=0;cats.forEach((c,i)=>{const x=X(c)+cw(c)/2+rnd(-220,220),d=i*rnd(200,700);t=Math.max(t,eta(c,x,70)+d);go(c,x,70,d)});return t+800},
  chase(){const o=[0,1,2].sort(()=>Math.random()-.5),bz=bigZone();if(bz[1]-bz[0]<360)return 500;let t=0;
   for(let k=0;k<3;k++){const x=Math.max(bz[0]+70,Math.min(bz[1]-70,X(cats[o[0]])+rnd(-300,300)));o.forEach((ci,j)=>go(cats[ci],x+(j-1)*40,170,t+j*260));t+=2200}
   return t+900},
  pounce(){const [a,b]=[0,1,2].sort(()=>Math.random()-.5);const ca=cats[a],cb=cats[b];clear(ca);clear(cb);P(ca,"stand");P(cb,"stand");face(cb,X(ca)>X(cb));cb.classList.add("wiggle");
   sched(()=>{go(ca,X(cb)+cw(cb)/2+(X(ca)<X(cb)?-30:30),260,0);sched(()=>{ca.classList.remove("run");ca.classList.add("pounce")},20)},700);
   sched(()=>{ca.classList.add("wiggle");cb.classList.add("wiggle")},1300);sched(()=>{clear(ca);clear(cb);settle(ca,800);settle(cb,1500)},2900);return 3200},
  yarn(){const bz=bigZone();if(bz[1]-bz[0]<300)return 500;let x=rnd(bz[0]+40,bz[1]-40),rot=0,t=0;yarnEl.style.transition="none";yarnEl.style.left=(Math.random()<.5?-30:W()+10)+"px";void yarnEl.offsetWidth;yarnEl.style.transition="";yarnEl.classList.add("on");
   const bounces=3+Math.floor(Math.random()*3);
   for(let k=0;k<bounces;k++){const tx=k==0?x:Math.max(bz[0]+40,Math.min(bz[1]-40,x+rnd(-260,260)));sched(()=>{const from=parseFloat(yarnEl.style.left)||0;rot+=(tx-from)*3;yarnEl.style.left=(tx-12)+"px";yarnEl.querySelector(".spin").style.transform=`rotate(${rot}deg)`;
     cats.forEach((c,i)=>go(c,tx+(i-1)*44,140,350+i*230));
     sched(()=>{const c=pick(cats);if(!c.classList.contains("run"))c.classList.add("pounce")},2000)},t);t+=2600}
   sched(()=>yarnEl.classList.remove("on"),t+400);return t+900},
  stretch(){doStretch(pick(cats));return 2200},
  groom(){doGroom(pick(cats));return 2200},
  sit(){const c=pick(cats);clear(c);P(c,"sit");return 1500},
  cuddle(){const bz=bigZone();if(bz[1]-bz[0]<300)return 500;wake();const m=Math.max(bz[0]+140,Math.min(bz[1]-140,X(cats[1])+cw(cats[1])/2+rnd(-200,200)));let t=0;cats.forEach((c,i)=>{t=Math.max(t,eta(c,m+gap[i],80)+i*200+240);go(c,m+gap[i],80,i*200)});
   sched(()=>{cats.forEach(c=>lieDown(c));cats[0].classList.add("lean-r");cats[2].classList.add("lean-l")},t+200);
   sched(()=>cats.forEach((c,i)=>sched(()=>c.classList.add("sleep"),i*700)),t+1500);
   const d=t+rnd(11000,16000);sched(()=>{wake();cats.forEach(c=>{if(c.dataset.p=="lie"&&Math.random()<.5)doStretch(c)})},d);return d+300},
  nap(){const c=pick(cats);lieDown(c,"sleep",rnd(7000,11000));return 1500},
  side(){const c=pick(cats);lieDown(c,"side",rnd(6000,10000));return 1500},
  curl(){const c=pick(cats);lieDown(c,"curl",rnd(7000,12000));return 1500},
  roll(){hopUp(pick(cats));return 1200},
  meow(c){c=c||pick(cats);const m=box.querySelector(".meow"),r=c.getBoundingClientRect(),b=box.getBoundingClientRect();
   if(c.dataset.p=="lie"&&!c.classList.contains("sleep"))P(c,"sit");
   m.textContent=pick(["meow!","mrrp?","mew!","purrr…","mrow!","nya~"]);m.style.left=(r.left-b.left+r.width*.35)+"px";m.style.bottom=Math.min(r.height-14,140)+"px";
   m.classList.add("on");clearTimeout(m._t);m._t=setTimeout(()=>m.classList.remove("on"),1400);c.classList.add("blink");setTimeout(()=>c.classList.remove("blink"),300);return 1500}};
 /* each cat lives its own life (explore, nap, groom, stretch, sit, meow, hop); now and then they get together to chase, play with yarn, pounce or cuddle */
 const solo={
  explore(c){const x=rnd(60,W()-60),spd=rnd(55,90);if(Math.abs(tgt(c,x)-X(c))<20)return 1500;go(c,x,spd,0);return eta(c,x,spd)+800},
  nap(c){const d=rnd(6000,14000);lieDown(c,"sleep",d);return d},
  curl(c){const d=rnd(6000,12000);lieDown(c,"curl",d);return d},
  side(c){const d=rnd(5000,9000);lieDown(c,"side",d);return d},
  groom(c){doGroom(c);return 2200},stretch(c){doStretch(c);return 2700},
  sit(c){clear(c);P(c,"sit");return rnd(2500,5000)},meow(c){acts.meow(c);return 1600},hop(c){hopUp(c);return 1300}};
 const sw=[["explore",7],["nap",3],["curl",1],["side",1],["groom",2],["stretch",2],["sit",3],["meow",1],["hop",1]],stot=sw.reduce((a,w)=>a+w[1],0);
 const gw=[["chase",3],["yarn",3],["pounce",3],["cuddle",3]],gtot=gw.reduce((a,w)=>a+w[1],0);
 const wpick=(ws,tot)=>{let r=Math.random()*tot;for(const [k,w] of ws){if((r-=w)<0)return k}return ws[0][0]};
 function soloLoop(){const now=Date.now();if(now>=busyUntil&&!document.hidden&&out())cats.forEach(c=>{if(now>=(c._busy||0)){
   if(c.classList.contains("sleep")&&Math.random()<.5){c._busy=now+rnd(2000,5000);return}
   c._busy=now+solo[wpick(sw,stot)](c)+rnd(600,3000)}});setTimeout(soloLoop,700)}
 function groupLoop(){const now=Date.now();if(now>=busyUntil&&!document.hidden&&out()&&Math.random()<.3){wake();busyUntil=now+acts[wpick(gw,gtot)]();cats.forEach(c=>c._busy=busyUntil+rnd(0,2000))}
  setTimeout(groupLoop,rnd(8000,15000))}
 setTimeout(soloLoop,3000);setTimeout(groupLoop,12000);
 function blockedRects(){const r=box.getBoundingClientRect(),top=r.bottom-130;return [...document.querySelectorAll("section,#go,#hubmsg:not(:empty)")].map(el=>box.contains(el)?null:el.getBoundingClientRect()).filter(q=>q&&q.width&&q.height&&q.bottom>=top&&q.top<=r.bottom)}
 function onApp(c,bl){const r=c.getBoundingClientRect();if(!r.width)return false;const L=r.left+r.width*.1,R=r.right-r.width*.1,T=r.bottom-r.height*.7,B=r.bottom-2;return bl.some(q=>L<q.right+4&&R>q.left-4&&T<q.bottom&&B>q.top)}
 function openSpot(c){const fr=free(),n=cw(c),fits=fr.filter(z=>z[1]-z[0]>=n+8);if(!fits.length)return null;const cx=X(c)+n/2,others=cats.filter(o=>o!==c).map(o=>X(o)+cw(o)/2);
  let best=null,bs=1e9;fits.forEach(z=>{for(let l=z[0]+4;l<=z[1]-n-4;l+=12){const m=l+n/2;const s=Math.abs(m-cx)+others.reduce((a,o)=>a+(Math.abs(o-m)<70?400:0),0);if(s<bs){bs=s;best=l}}});return best}
 function guard(){if(!out())return;const bl=blockedRects(),fr=free();cats.forEach(c=>{const l=X(c),rr=l+cw(c);if(rr<=0||l>=W())return;const targetOk=fr.some(z=>l>=z[0]-2&&rr<=z[1]+2);
   if(targetOk&&!onApp(c,bl)){c.classList.remove("tuck");return}
   if(c._esc)return;const sp=openSpot(c);c._gid=(c._gid||0)+1;c.classList.remove("run");c.classList.add("tuck");if(sp==null)return;
   /* slip away under the panel and pop out in an open spot, never walking across the app */
   c._esc=1;c._busy=Date.now()+3000;setTimeout(()=>{c.style.transition="none";c.style.left=sp+"px";clear(c);P(c,Math.random()<.5?"sit":"lie");void c.offsetWidth;c.classList.remove("tuck");c._esc=0},450)})}
 setInterval(guard,400);window.addEventListener("scroll",()=>{clearTimeout(guard._t);guard._t=setTimeout(guard,80)},{passive:true});
 /* unleash: trot in from the left edge; put away: stand up and trot off the right edge */
 function label(on){btn.textContent=on?"🧺 Put them away":"🐾 Unleash the beasts"}
 function setOut(on,quiet){try{localStorage.catsOn=on?"1":"0"}catch(e){}if(on||quiet)label(on);
  if(on){leaving=false;box.classList.remove("off");document.body.classList.add("catsout");wake();tx=null;
   if(quiet){snap(W()/2);cats.forEach((c,i)=>{const sp=openSpot(c);if(sp==null)c.classList.add("tuck");else c.style.left=sp+"px";P(c,"lie");sched(()=>c.classList.add("sleep"),400+i*500)});return}
   /* walk in from a screen edge only through open space; a cat whose open spot is boxed in by panels just pops up there */
   let t=0;const fits=free().filter(z=>z[1]-z[0]>=140),wsum=fits.reduce((a,z)=>a+z[1]-z[0],0);
   cats.forEach((c,i)=>{const d=60+(2-i)*260;c.style.transition="none";P(c,"stand");
    if(!fits.length){c.classList.add("tuck");return}
    let r=Math.random()*wsum,z=fits[0];for(const f of fits){if((r-=f[1]-f[0])<0){z=f;break}}
    const x=rnd(z[0]+70,z[1]-70);
    if(z[0]<=1){c.style.left=(-150-i*60)+"px";face(c,true)}
    else if(z[1]>=W()-1){c.style.left=(W()+40+i*60)+"px";face(c,false)}
    else{c.style.left=Math.max(z[0]+4,Math.min(z[1]-cw(c)-4,x-cw(c)/2))+"px";c.classList.add("tuck");sched(()=>{c.classList.remove("tuck");P(c,"sit")},d+300);t=Math.max(t,d+800);return}
    void c.offsetWidth;t=Math.max(t,Math.abs(x-X(c))/150*1000+d+240);go(c,x,150,d)});
   sched(()=>acts.meow(cats[1]),t+200);busyUntil=Date.now()+t+4000;return}
  if(quiet){box.classList.add("off");document.body.classList.remove("catsout");return}
  /* leave by the nearest screen edge that can be reached through open space; otherwise slip away in place */
  leaving=true;btn.disabled=true;let tt=0;const fr=free();
  cats.slice().sort((a,b)=>X(b)-X(a)).forEach((c,i)=>{const l=X(c),n=cw(c),z=fr.find(f=>l>=f[0]-2&&l+n<=f[1]+2),d=150+i*300;
   const toR=z&&z[1]>=W()-1,toL=z&&z[0]<=1,right=toR&&(!toL||l+n/2>W()/2);
   if(!toR&&!toL){sched(()=>{c._gid=(c._gid||0)+1;clear(c);c.classList.add("tuck")},d);tt=Math.max(tt,d+500);return}
   const dest=right?W()+40:-n-150,ms=Math.max(800,Math.abs(dest-l)/170*1000),up=c.dataset.p=="stand"?0:240;tt=Math.max(tt,d+ms+up);
   sched(()=>{c._gid=(c._gid||0)+1;clear(c);P(c,"stand");face(c,right);c.style.setProperty("--step",".36s");c.classList.add("run");
    c.style.transition=`left ${ms}ms cubic-bezier(.4,0,.9,.7) ${up}ms`;c.style.left=dest+"px"},d)});
  sched(()=>{box.classList.add("off");document.body.classList.remove("catsout");leaving=false;btn.disabled=false;label(false);cats.forEach(c=>{clear(c);c.classList.remove("tuck");P(c,"lie")})},tt+150)}
 btn.addEventListener("click",e=>{e.stopPropagation();if(!leaving)setOut(box.classList.contains("off"))});
 setOut(localStorage.catsOn==="1",true);
 window.addEventListener("resize",()=>out()&&snap(tx==null?W()/2:tx));
 document.addEventListener("click",e=>{if(!out())return;const r=box.getBoundingClientRect();
  if(e.clientY>=r.top-30&&e.clientY<=r.bottom+10){ // clicked down by the cats: do something fun
   const near=cats.slice().sort((a,b)=>Math.abs(a.getBoundingClientRect().left+cw(a)/2-e.clientX)-Math.abs(b.getBoundingClientRect().left+cw(b)/2-e.clientX))[0];
   const act=pick(["pounce","roll","meow","chase","yarn","side","curl","stretch","groom","meow","sit"]);
   if(act=="meow")acts.meow(near);else if(act=="stretch")doStretch(near);else if(act=="groom")doGroom(near);else if(act=="sit"){clear(near);P(near,"sit")}
   else if(act=="roll")hopUp(near);else if(["side","curl"].includes(act)){cats.forEach(c=>{if(c!==near)c.classList.remove("side","curl")});lieDown(near,act,rnd(4000,7000))}
   else{acts[act]();busyUntil=Date.now()+5000}near._busy=Date.now()+5000;return}
  tx=e.clientX-r.left;wake();busyUntil=Date.now()+place(tx)+2500;cats.forEach(c=>c._busy=busyUntil+rnd(500,4000))});
 let raf=0,mx=0,my=0;
 document.addEventListener("mousemove",e=>{mx=e.clientX;my=e.clientY;if(!raf)raf=requestAnimationFrame(look)});
 function look(){raf=0;if(!out())return;cats.forEach(c=>{const r=c.getBoundingClientRect();if(!r.width)return;
   const cx=r.left+r.width*.4,cy=r.top+r.height*.35,dx=mx-cx,dy=my-cy,d=Math.hypot(dx,dy)||1,k=Math.min(1,d/200);
   const ox=(dx/d)*2.2*k,oy=(dy/d)*1.8*k;c.querySelectorAll(".pu").forEach(p=>p.setAttribute("transform",`translate(${ox.toFixed(2)} ${oy.toFixed(2)})`))})}
})();
init();
