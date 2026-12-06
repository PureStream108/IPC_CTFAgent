function ipcWriteups() {
  return {
      wpLiveLabel(){ return this.wpUpdatedFlash ? "已更新" : ({connecting:"连接中",live:"实时",polling:"轮询",offline:"离线"}[this.wpLiveStatus]||"离线"); },
      wpLiveDotClass(){ return this.wpUpdatedFlash ? "bg-emerald-500" : ({connecting:"bg-sky-400 animate-pulse",live:"bg-emerald-500",polling:"bg-amber-400",offline:"bg-slate-300"}[this.wpLiveStatus]||"bg-slate-300"); },
      wpLiveTextClass(){ return this.wpUpdatedFlash ? "text-emerald-700" : ({connecting:"text-sky-600",live:"text-emerald-700",polling:"text-amber-700",offline:"text-slate-400"}[this.wpLiveStatus]||"text-slate-400"); },
      setWPView(mode){
        if(this.wpSource!=="project" || !["preview","source"].includes(mode)) return;
        if(mode==="preview" && (typeof marked==="undefined" || typeof DOMPurify==="undefined")){
          mode="source"; this.wpNotice="预览渲染库不可用，已切换为源码。";
        }else if(mode==="preview"){ this.wpNotice=""; }
        const container=this.$refs.wpScroll;
        const ratio=container&&container.scrollHeight>container.clientHeight ? container.scrollTop/(container.scrollHeight-container.clientHeight) : 0;
        this.wpViewMode=mode;
        try{ localStorage.setItem("ipc.wp.viewMode",mode); }catch(error){}
        this.$nextTick(()=>{
          const next=this.$refs.wpScroll;
          if(next&&next.scrollHeight>next.clientHeight) next.scrollTop=ratio*(next.scrollHeight-next.clientHeight);
        });
      },
      wpDisplayHTML(){
        if(this.wpSource!=="project" || this.wpViewMode!=="preview") return "";
        if(typeof marked==="undefined" || typeof DOMPurify==="undefined") return "";
        return this.renderMarkdown(this.wpText);
      },
      connectProjectWPStream(projectId){
        this.stopProjectWPLive();
        if(this.wpSource!=="project" || this.wpProjectId!==projectId || !this.showWP) return;
        this.wpLiveStatus="connecting";
        const source=new EventSource("/projects/"+encodeURIComponent(projectId)+"/wp/stream");
        this.wpEventSource=source;
        const current=()=>this.wpSource==="project" && this.wpProjectId===projectId && this.showWP && this.wpEventSource===source;
        source.onopen=()=>{ if(current()){ this.wpLiveStatus="live"; this.wpRetryCount=0; } };
        source.addEventListener("writeup",event=>{
          if(!current()) return;
          try{
            const payload=JSON.parse(event.data);
            this.applyProjectWPUpdate(payload);
            this.wpLiveStatus="live"; this.wpRetryCount=0;
          }catch(error){}
        });
        source.addEventListener("missing",event=>{
          if(!current()) return;
          this.wpError="Writeup 文件已被移除"; this.wpLiveStatus="offline";
          source.close(); if(this.wpEventSource===source) this.wpEventSource=null;
        });
        const onReadError=event=>{
          if(!current() || !event || event.data===undefined) return;
          this.wpError="Writeup 读取失败"; this.wpLiveStatus="offline";
          source.close(); if(this.wpEventSource===source) this.wpEventSource=null;
        };
        source.addEventListener("error",onReadError);
        source.onerror=event=>{
          if(event&&event.data!==undefined){ onReadError(event); return; }
          if(!current()) return;
          source.close(); if(this.wpEventSource===source) this.wpEventSource=null;
          this.scheduleProjectWPReconnect(projectId);
        };
      },
      scheduleProjectWPReconnect(projectId){
        if(this.wpSource!=="project" || this.wpProjectId!==projectId || !this.showWP) return;
        if(this.wpReconnectTimer){ clearTimeout(this.wpReconnectTimer); this.wpReconnectTimer=null; }
        this.wpRetryCount+=1;
        if(this.wpRetryCount>3){ this.startProjectWPPolling(projectId); return; }
        const delay=[1000,2000,5000][Math.min(this.wpRetryCount-1,2)];
        this.wpLiveStatus="connecting";
        this.wpReconnectTimer=setTimeout(()=>{
          this.wpReconnectTimer=null;
          if(this.wpSource==="project" && this.wpProjectId===projectId && this.showWP) this.connectProjectWPStream(projectId);
        },delay);
      },
      startProjectWPPolling(projectId){
        if(this.wpPollTimer){ clearTimeout(this.wpPollTimer); this.wpPollTimer=null; }
        const token=++this.wpPollToken;
        this.wpLiveStatus="polling";
        const poll=async()=>{
          if(token!==this.wpPollToken || this.wpSource!=="project" || this.wpProjectId!==projectId || !this.showWP) return;
          try{
            const headers={};
            if(this.wpEtag) headers["If-None-Match"]='"'+this.wpEtag+'"';
            const response=await fetch("/projects/"+encodeURIComponent(projectId)+"/wp",{headers,cache:"no-store",credentials:"same-origin"});
            if(token!==this.wpPollToken) return;
            if(response.status===404){ this.wpError="Writeup 文件已被移除"; this.wpLiveStatus="offline"; return; }
            if(response.ok && response.status!==304){
              const content=await response.text();
              this.applyProjectWPUpdate({content,etag:response.headers.get("X-WP-ETag")||"",updated_at:response.headers.get("X-WP-Updated-At")||""});
              this.wpLiveStatus="polling";
            }
          }catch(error){ if(token===this.wpPollToken) this.wpLiveStatus="offline"; }
          if(token===this.wpPollToken && this.wpSource==="project" && this.showWP) this.wpPollTimer=setTimeout(poll,2000);
        };
        this.wpPollTimer=setTimeout(poll,2000);
      },
      applyProjectWPUpdate(payload){
        if(this.wpSource!=="project" || !payload || !payload.etag || payload.etag===this.wpEtag) return;
        const container=this.$refs.wpScroll;
        const scrollTop=container?container.scrollTop:0;
        const atBottom=container?container.scrollHeight-container.scrollTop-container.clientHeight<24:true;
        this.wpText=String(payload.content??"");
        this.wpEtag=String(payload.etag||"");
        this.wpUpdatedAt=String(payload.updated_at||"");
        this.wpError="";
        this.wpUpdatedFlash=true;
        if(this.wpFlashTimer) clearTimeout(this.wpFlashTimer);
        this.wpFlashTimer=setTimeout(()=>{ this.wpUpdatedFlash=false; this.wpFlashTimer=null; },2000);
        this.$nextTick(()=>{
          const next=this.$refs.wpScroll;
          if(!next) return;
          next.scrollTop=atBottom?next.scrollHeight:scrollTop;
        });
      },
      stopProjectWPLive(){
        this.wpPollToken+=1;
        if(this.wpEventSource){ this.wpEventSource.close(); this.wpEventSource=null; }
        if(this.wpPollTimer){ clearTimeout(this.wpPollTimer); this.wpPollTimer=null; }
        if(this.wpReconnectTimer){ clearTimeout(this.wpReconnectTimer); this.wpReconnectTimer=null; }
        if(this.wpFlashTimer){ clearTimeout(this.wpFlashTimer); this.wpFlashTimer=null; }
        this.wpUpdatedFlash=false;
      },
      closeProjectWPLive(){
        this.stopProjectWPLive();
        this.wpLiveStatus="offline";
        this.wpRetryCount=0;
      },
      closeProjectWP(){
        this.closeProjectWPLive();
        this.showWP=false; this.wpSource="global";
        this.wpText=""; this.wpEtag=""; this.wpUpdatedAt="";
        this.wpProjectId=null; this.wpLoading=false; this.wpError=""; this.wpNotice="";
      },
      async openWP(projectId){
        const id=projectId||this.selectedId;
        if(!id) return;
        this.closeProjectWPLive();
        this.wpSource="project"; this.wpProjectId=id; this.wpEtag=""; this.wpUpdatedAt="";
        this.wpText=""; this.wpError=""; this.wpNotice=""; this.wpLoading=true; this.wpLiveStatus="connecting"; this.wpRetryCount=0;
        if(typeof marked==="undefined" || typeof DOMPurify==="undefined"){
          this.wpViewMode="source"; this.wpNotice="预览渲染库不可用，已切换为源码。";
        }
        this.showWP=true;
        try{
          const response=await fetch("/projects/"+encodeURIComponent(id)+"/wp",{cache:"no-store",credentials:"same-origin"});
          if(!response.ok){ this.wpError=response.status===404?"Writeup 尚未生成":"Writeup 加载失败"; return; }
          this.wpText=await response.text();
          this.wpEtag=response.headers.get("X-WP-ETag")||(response.headers.get("ETag")||"").replace(/^W\/|"/g,"");
          this.wpUpdatedAt=response.headers.get("X-WP-Updated-At")||"";
        }catch(error){ this.wpError="Writeup 加载失败"; }
        finally{ this.wpLoading=false; }
        if(this.wpSource==="project" && this.wpProjectId===id && !this.wpError) this.connectProjectWPStream(id);
      },
      async openGlobalWP(){
        this.closeProjectWPLive(); this.wpSource="global"; this.wpProjectId=null; this.wpError=""; this.wpText="";
        const r=await this.api("GET","/wp/completed");
        this.completedWPs=r.writeups||[];
        this.selectedCompletedWPId=this.completedWPs[0]?.project_id||null;
        this.showGlobalWP=true;
      },
      selectedCompletedWP(){ return this.completedWPs.find(x=>x.project_id===this.selectedCompletedWPId)||this.completedWPs[0]||null; },
      async deriveWP(){ const r=await this.api("POST","/wp/derive"); this.flash("exported: "+r.dir); },

      renderMarkdown(text){
        const source=(text===null||text===undefined)?"":String(text);
        if(!source) return "";
        if(typeof marked==="undefined" || typeof DOMPurify==="undefined"){
          const escaped=source.replace(/[&<>"']/g,c=>({"&":"&amp;","<":"&lt;",">":"&gt;",'"':"&quot;","'":"&#39;"}[c]));
          return '<p style="white-space:pre-wrap">'+escaped+"</p>";
        }
        const html=marked.parse(source,{gfm:true,breaks:true});
        return DOMPurify.sanitize(html,{
          FORBID_TAGS:["script","style","iframe","object","embed","form","input"],
          FORBID_ATTR:["style","srcdoc"],
          ALLOW_DATA_ATTR:false
        });
      },
  };
}
