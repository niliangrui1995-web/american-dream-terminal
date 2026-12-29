const drawPaths={
 dock:'<rect x="2.5" y="4" width="19" height="16" rx="2.5"/><path d="M9 4v16M16 9l-3 3 3 3"/>',
 undock:'<rect x="2.5" y="4" width="19" height="16" rx="2.5"/><path d="M9 4v16M14 9l3 3-3 3"/>',
 keyboard:'<rect x="2" y="5" width="20" height="14" rx="2.5"/><path d="M5.5 9h.1m3.1 0h.1m3.1 0h.1m3.1 0h.1m3.1 0h.1M5.5 12h.1m3.1 0h.1m3.1 0h.1m3.1 0h.1m3.1 0h.1M9 15h6"/>',
 screen:'<path d="M3 5h18l-7 8v6l-4 2v-8Z"/>',
 download:'<path d="M12 3v12m-5-5 5 5 5-5M4 16v4h16v-4"/>',
 sync:'<path d="M20 5v5h-5M4 19v-5h5M5.5 8A7.6 7.6 0 0 1 20 10M18.5 16A7.6 7.6 0 0 1 4 14"/>',
 search:'<circle cx="10.7" cy="10.7" r="6.9"/><path d="m16 16 5 5"/>',
 settings:'<path d="m10 2-1 2.5-2 .9-2.6-.8L2 8.5 4 11v2l-2 2.5 2.4 3.9L7 18.6l2 .9 1 2.5h4l1-2.5 2-.9 2.6.8 2.4-3.9-2-2.5v-2l2-2.5-2.4-3.9-2.6.8-2-.9L14 2Z"/><circle cx="12" cy="12" r="3.3"/>',
 close:'<path d="m6 6 12 12M6 18 18 6"/>',plus:'<path d="M5 12h14M12 5v14"/>',minus:'<path d="M5 12h14"/>',
 star:'<path d="m12 2 3.2 6.5 7.2 1-5.2 5.1 1.2 7.1-6.4-3.4-6.4 3.4 1.2-7.1-5.2-5.1 7.2-1Z"/>',
 candle:'<path d="M6 3v4m0 10v4M17 3v2m0 10v5"/><rect x="3.5" y="7" width="5" height="10" rx=".8"/><rect x="14.5" y="5" width="5" height="10" rx=".8"/>',
 indicator:'<path d="M3 19V5m0 14h18M6 14l4-5 4 2 6-7M7 17l4-3 4 1 5-5"/>',
 down:'<path d="m6 9 6 6 6-6"/>',reset:'<path d="M3.5 10A8.6 8.6 0 1 1 6 18M3 4v6h6"/>',
 camera:'<rect x="2" y="6.5" width="20" height="14" rx="2.5"/><path d="m7 6 2-3h6l2 3"/><circle cx="12" cy="13.5" r="4"/>',
 expand:'<path d="M8 3H3v5m13-5h5v5M3 16v5h5m8 0h5v-5"/>',contract:'<path d="M3 8h5V3m13 5h-5V3M8 21v-5H3m13 5v-5h5"/>',
 mouse:'<rect x="5.5" y="2" width="13" height="20" rx="6.5"/><path d="M12 6v4"/>',
 last:'<path d="m6 5 7 7-7 7m12-14v14"/>',
 left:'<path d="m15 5-7 7 7 7"/>',right:'<path d="m9 5 7 7-7 7"/>',
 list:'<path d="M8 6h13M8 12h13M8 18h13M3 6h.5M3 12h.5M3 18h.5"/>',
 calendar:'<rect x="3" y="5" width="18" height="16" rx="2.5"/><path d="M7 3v4m10-4v4M3 10h18"/>',
 trend:'<path d="m3 17 6-6 4 3 8-9m-7 0h7v7"/>',edit:'<path d="M3 6h13m4 0h1M3 12h3m4 0h11M3 18h11m4 0h3"/><circle cx="18" cy="6" r="2"/><circle cx="8" cy="12" r="2"/><circle cx="16" cy="18" r="2"/>',
};
function icon(name,size=18){return '<svg width="'+size+'" height="'+size+'" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="1.75" stroke-linecap="round" stroke-linejoin="round" aria-hidden="true">'+drawPaths[name]+'</svg>'}
document.querySelectorAll('[data-icon]').forEach(el=>el.innerHTML=icon(el.dataset.icon));
const marks={
 AAPL:['#f0f2f6','<path fill="#13151a" d="M20.7 14.9q.1 3.3 3.2 4.6c-.6 2.3-2.9 6.6-5 6.6-1.2 0-2-.8-3.5-.8-1.3 0-2.3.8-3.4.8C9.4 26.1 6 20.3 6 15.6 6 11.7 8.5 9 11.8 9c1.4 0 2.5.9 3.7.9 1.2 0 2.4-1.1 4.2-1 1.2 0 3.3.5 4.5 2.2q-3.2 1.6-3.5 3.8M15 8.6c-.2-2.5 1.8-5 4.7-5.4.2 2.9-2.2 5.4-4.7 5.4"/>'],
 MSFT:['#f3f4f7','<path fill="#f25022" d="M6 6h8.3v8.3H6z"/><path fill="#7fba00" d="M15.7 6H24v8.3h-8.3z"/><path fill="#00a4ef" d="M6 15.7h8.3V24H6z"/><path fill="#ffb900" d="M15.7 15.7H24V24h-8.3z"/>'],
 TSLA:['#e82d43','<path fill="white" d="M4 7.8c6-3.1 16-3.1 22 0l-.6 1.4c-5.8-2.7-15-2.7-20.8 0ZM5.3 10c2.9-1.1 5.7-1.6 8-1.6l1.7 2.2 1.7-2.2c2.3 0 5.1.5 8 1.6l-1.6 2.8-2.2-1.4-3.3-.4L15 26l-2.6-15-3.3.4-2.2 1.4Z"/>'],
 NVDA:['#78ba05','<path fill="#fff" d="M14 5h12v20H14z"/><path fill="#78ba05" d="M14 8c6 0 9 3 11 6-3 5-6 7-11 7v-2q4.5 0 8-5-3.4-4-8-4zM14 12q3 0 5 2.8-2 3-5 3z"/><path fill="#fff" d="M14 8v2q-4 0-8 4 4 5 8 5v2Q7 21 3 14q4-6 11-6m0 4v5.8q-3-.8-5-3 2-2.8 5-2.8"/>'],
 AMZN:['#f8f9fb','<text x="14.8" y="19" font-size="23" font-weight="bold" font-family="Georgia" text-anchor="middle" fill="#171c25">a</text><path d="M5 20q10 7 19 0m-4 0 4-.3-1 3" stroke-linecap="round" stroke-width="1.7" fill="none" stroke="#f60"/>'],
 GOOGL:['#fcfcfc','<path d="M23.3 15.5H15m8.4-1c.3 3.7-1.2 5.9-3.2 7.3" stroke="#4285f4" stroke-width="4" fill="none"/><path d="M20.8 21.3A8.5 8.5 0 0 1 7.3 18" fill="none" stroke="#34a853" stroke-width="4"/><path d="M7.5 19A8.5 8.5 0 0 1 7.5 11" stroke="#fbbc04" stroke-width="4" fill="none"/><path d="M7.4 11.3A8.5 8.5 0 0 1 21 9" stroke="#ea4335" stroke-width="4" fill="none"/>'],
 META:['#f5f8ff','<path fill="none" stroke="#087bff" stroke-width="3" d="M14.4 14.4c-2 3.7-3.5 6.4-6.2 6.4-5.4 0-1.8-11.6 2.1-11.6 4.5 0 7.4 11.6 11.5 11.6 5.4 0 2-11.6-2.2-11.6-1.8 0-3.2 1.8-5.2 5.2Z"/>'],
 AMD:['#f5f7fb','<path d="M6 6h18v18l-5-5v-8h-8Zm0 18V14l5-5v10h10l-5 5Z" fill="#17191c"/>'],
 AVGO:['#d82542','<path d="M3 17q3 5 7-2t6 1q2 5 4 0t7-2M3 14q3 5 7-2t6 1q2 5 4 0t7-2" fill="none" stroke="white" stroke-width="1.6"/>'],
 NFLX:['#050609','<path d="M9 5h4v20H9zm8 0h4v20h-4" fill="#c00916"/><path d="M9 5h4l8 20-4-.5" fill="#ff2535"/>'],
 INTC:['#167dcc','<text x="15" y="18" text-anchor="middle" font-family="Arial" font-weight="bold" font-size="11" fill="white">intel</text>'],
 PLTR:['#eceef4','<circle cx="15" cy="12.5" r="6" fill="none" stroke="#13171f" stroke-width="2.5"/><path d="M7 20l8 4 8-4" fill="none" stroke="#13171f" stroke-width="2.5"/>']
};
marks.GOOG=marks.GOOGL;
const logoFinishes=new Set(['paper','dark','wide','full','frame','ink']);
function logo(item,amount,ref,priorDay) {
 const symbol=item.symbol, index=item.category==='index';
 const initial=index?icon('trend',18):(/^[A-Z0-9]/.test(symbol)?symbol[0]:'·');
 const prior=amount==null && typeof priorDay==='string' && /^\d{4}-\d\d-\d\d$/.test(priorDay) && priorDay<item.last;
 const note=prior?' title="图标依据 '+priorDay+' 已核实的市值展示，当日市值待核"':'';
 const eligible=!index && !item.identityIssue && item.securityId && Array.isArray(ref) &&
   ref[0]===item.securityId && item.id==='s:'+symbol && /^[A-Z0-9.]+$/.test(symbol) &&
   (prior || Number.isSafeInteger(amount) && amount>=10_000_000_000);
 if(eligible && ref[1]==='inline' && Object.hasOwn(marks,symbol)){
   const [bg,content]=marks[symbol];
   return '<span class="logo" aria-hidden="true"'+note+' style="background:'+bg+'"><svg viewBox="0 0 30 30">'+content+'</svg></span>';
 }
 if(eligible && logoFinishes.has(ref[1]) && typeof ref[2]==='string' && /^[A-Za-z0-9_-]{43}$/.test(ref[2])){
   return '<company-logo class="logo fallback" aria-hidden="true"'+note+' data-ticker="'+symbol+
     '" data-finish="'+ref[1]+'" data-hash="'+ref[2]+'">'+initial+'</company-logo>';
 }
 return '<span class="logo fallback" aria-hidden="true">'+initial+'</span>';
}

// Load only visible marks, sharing each image across the list, search and quote.
// Keep the letter in place until a reviewed image has actually decoded.
if(typeof customElements!=='undefined' && typeof IntersectionObserver!=='undefined'){
 const cache=new Map(), active=new Map(), queue=new Set();
 const observer=new IntersectionObserver(changes=>{
   for(const {target,isIntersecting} of changes){
     if(isIntersecting && target.isConnected)queue.add(target);
     else queue.delete(target);
   }
   drain();
 });
 function show(el,hash,image){
   if(!el.isConnected || el.dataset.hash!==hash)return;
   observer.unobserve(el);
   if(!image)return;
   el.replaceChildren(image.cloneNode(false));
   el.classList.remove('fallback');
   el.classList.add('branded');
 }
 async function picture(ticker,hash){
   try{
     const response=await fetch('/api/logo?id='+encodeURIComponent('s:'+ticker)+'&v='+encodeURIComponent(hash),
       {mode:'same-origin',redirect:'error',credentials:'same-origin'});
     if(!response.ok)return null;
     const {image}=await response.json();
     if(typeof image!=='string' || image.length>262200 ||
         !/^data:image\/(?:png|webp|jpeg|x-icon|gif);base64,[A-Za-z0-9+/]+=*$/.test(image))return null;
     const img=new Image();
     img.alt='';img.draggable=false;img.src=image;
     await img.decode();
     return img;
   }catch{return null}
 }
 function drain(){
   for(const el of queue){
     if(!el.isConnected){queue.delete(el);continue}
     const {hash,ticker}=el.dataset;
     const hit=cache.get(hash);
     if(hit && hit.until>Date.now()){
       queue.delete(el);show(el,hash,hit.image);continue;
     }
     if(!active.has(hash)){
       if(active.size>=4)continue;
       const task=picture(ticker,hash).then(image=>{
         cache.delete(hash);
         if(cache.size>=192)cache.delete(cache.keys().next().value);
         cache.set(hash,{image,until:Date.now()+(image?3600000:90000)});
         active.delete(hash);
         drain();
         return image;
       });
       active.set(hash,task);
     }
     queue.delete(el);
     active.get(hash).then(image=>show(el,hash,image));
   }
 }
 customElements.define('company-logo',class extends HTMLElement{
   connectedCallback(){
     const hash=this.dataset.hash,hit=cache.get(hash);
     if(hit && hit.until>Date.now())queueMicrotask(()=>show(this,hash,hit.image));
     else observer.observe(this);
   }
   disconnectedCallback(){observer.unobserve(this);queue.delete(this)}
 });
}
