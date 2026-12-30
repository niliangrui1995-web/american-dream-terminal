'use strict';

// A catalog refresh shares one deadline. Standalone reads get their own.
// Reject on cancellation even if a response body never settles, so pending
// entries are released and any eventual late result is ignored.
async function marketRead(read,parent,ms=20000){
  const controller=parent?null:new AbortController();
  const signal=parent||controller.signal;
  if(signal.aborted)throw signal.reason;
  const timer=controller&&setTimeout(()=>controller.abort(),ms);
  let abort;
  const cancelled=new Promise((_,reject)=>{
    abort=()=>reject(signal.reason||Error('行情读取已取消'));
    signal.addEventListener('abort',abort,{once:true});
  });
  try{return await Promise.race([read(signal),cancelled])}
  finally{
    if(controller)clearTimeout(timer);
    signal.removeEventListener('abort',abort);
  }
}

// One in-flight status request and one timer per terminal. The screening
// service consumes the exact snapshot that drove the catalog refresh.
function createMarketSync(io){
  let current=null, timer, screen, catalogChanged=false;
  function stop(){
    clearTimeout(timer);
    const previous=current;
    current=null;
    if(previous){
      clearTimeout(previous.timeout);
      previous.controller.abort();
    }
  }
  function schedule(ms){
    clearTimeout(timer);
    if(io.visible())timer=setTimeout(()=>check(),ms);
  }
  function interval(u,started){
    if(u?.running||u?.queued||u?.screening?.running)return 1800;
    const usual=io.menuOpen()?8000:(!u?.cloud||io.screenOpen()?30000:90000);
    if(!u?.cloud)return usual;
    // Don't miss a cutoff crossed while the catalog or report was loading.
    const step=u.screening?.step??u.step??0;
    const due=[u.next,...(u.stages||[]).slice(step).map(s=>s.at+900)]
      .map(at=>at*1000).filter(ms=>ms>started);
    const untilDeadline=Math.min(...due)+250-Date.now();
    return Math.max(0,Math.min(usual,untilDeadline));
  }
  async function run(job){
    const live=()=>current===job;
    const options={signal:job.controller.signal};
    const started=Date.now();
    job.timeout=setTimeout(()=>job.controller.abort(),20000);
    let delay=30000;
    try{
      let update;
      try{
        update=await io.load('/api/update/status',options);
      }catch(error){
        // Standalone terminals can run the screener without a daily updater.
        if(io.published||!live()||options.signal.aborted)throw error;
      }
      if(!live())return;
      let changed=false;
      if(update)changed=await io.apply(update,live,options);
      else io.offline();
      if(!live())return;
      let retry;
      if(screen){
        job.readingScreen=true;
        const state=update?.screening??(!io.published?await io.load('/api/screen/status',options):null);
        if(!live())return;
        if(!state)throw Error('缺少选股状态');
        const refresh=catalogChanged;
        catalogChanged=false;
        retry=await screen(state,refresh,live,options);
        if(state.running)retry=1800;
      }
      if(!live())return;
      delay=Math.min(retry||Infinity,interval(update,started));
      if(job.manual&&update?.cloud&&!update.error)io.confirm(changed);
    }catch{
      if(!live())return;
      io.offline();
      await screen?.(null,false,live,options);
    }finally{
      clearTimeout(job.timeout);
      if(live()){
        current=null;
        schedule(job.again?0:delay);
      }
    }
  }
  function check({manual=false,catalog=false,afterWrite=false}={}){
    catalogChanged||=catalog;
    if(!io.visible())return;
    if(current){
      current.manual||=manual;
      // A write made after this read started must be observed by a new request.
      current.again||=afterWrite||(catalog&&current.readingScreen);
      return current.promise;
    }
    clearTimeout(timer);
    const job=current={manual,readingScreen:false,again:false,controller:new AbortController()};
    job.promise=run(job);
    return job.promise;
  }
  return {check,stop,connect(handler){screen=handler}};
}
