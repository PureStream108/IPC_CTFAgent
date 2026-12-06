function ipcSettings() {
  return {
      async openIPCConfig(){
        this.cfg=await this.api("GET","/config");
        try{ this.opsCfg=await this.api("GET","/api/ops/config"); }catch(error){ this.opsCfg=null; }
        this.health={}; this._edits={}; this._removedMembers=[]; this.showIPC=true;
      },
      escapeAttr(value){ return String(value??"").replaceAll("&","&amp;").replaceAll('"',"&quot;").replaceAll("<","&lt;").replaceAll(">","&gt;"); },
      llmFields(name, obj){
        const formats=name==="ops_agent"
          ? [["openai","OpenAI-compatible API"],["anthropic","Anthropic API"],["deepseek","DeepSeek API"],["pi","Pi API"],["mock","Mock"]]
          : [["mock","mock"],["openai","openai"],["anthropic","anthropic"],["deepseek","deepseek"],["pi","pi"]];
        const fmt=formats.map(([value,label])=>`<option value="${value}" ${obj.api_format===value?"selected":""}>${label}</option>`).join("");
        const surface=["auto","chat_completions","responses"].map(f=>`<option value="${f}" ${(obj.api_surface||"auto")===f?"selected":""}>${f}</option>`).join("");
        const reasoning=(obj.reasoning_effort && !["auto","none","minimal"].includes(obj.reasoning_effort)?"":"<option value='' selected disabled>Select effort</option>")+["low","medium","high","xhigh","max"].map(f=>`<option value="${f}" ${(obj.reasoning_effort||"auto")===f?"selected":""}>${f}</option>`).join("");
        return `<div class="grid grid-cols-2 gap-2 text-xs text-slate-500">
          <label>Format<select class="w-full rounded-lg px-2 py-1 mt-0.5" oninput="window._ipc.setField('${name}','api_format',this.value)">${fmt}</select></label>
          <label>Model<input class="w-full rounded-lg px-2 py-1 mt-0.5" value="${this.escapeAttr(obj.model||'')}" oninput="window._ipc.setField('${name}','model',this.value)"/></label>
          <label title="OpenAI-compatible APIs only">API surface<select class="w-full rounded-lg px-2 py-1 mt-0.5" oninput="window._ipc.setField('${name}','api_surface',this.value)">${surface}</select></label>
          <label title="Use auto unless a reasoning model needs an explicit effort">Reasoning<select class="w-full rounded-lg px-2 py-1 mt-0.5" oninput="window._ipc.setField('${name}','reasoning_effort',this.value)">${reasoning}</select></label>
          <label class="col-span-2">Base URL<input class="w-full rounded-lg px-2 py-1 mt-0.5" value="${this.escapeAttr(obj.base_url||'')}" oninput="window._ipc.setField('${name}','base_url',this.value)"/></label>
          <label class="col-span-2">API Key <span class="text-slate-400">(${obj.api_key_set?'set: '+this.escapeAttr(obj.api_key_preview):'unset'})</span>
            <input type="password" class="w-full rounded-lg px-2 py-1 mt-0.5" placeholder="leave blank to keep" oninput="window._ipc.setField('${name}','api_key',this.value)"/></label>
        </div>`;
      },
      _edits: {},
      pendingQuestions: [], questionAnswers: {}, questionExpanded: {}, questionCollapsed: {}, questionBusy: false, questionError: "",
      async loadQuestions(){
        if(!this.opsSessionId){ this.pendingQuestions=[]; return; }
        try{
          const result=await this.api("GET","/questions?session_id="+encodeURIComponent(this.opsSessionId));
          this.pendingQuestions=result.questions||[];
        }catch(error){ this.pendingQuestions=[]; }
      },
      async answerQuestion(questionId){
        const question=this.pendingQuestions.find(item=>item.id===questionId)||this.pendingQuestions[0];
        if(this.questionBusy||!question) return;
        const value=this.questionAnswers[question.id]||"";
        if(!value.trim()) return;
        this.questionBusy=true; this.questionError="";
        try{
          await this.api("POST","/questions/"+question.id+"/answer",{session_id:this.opsSessionId,value});
          delete this.questionAnswers[question.id];
          await this.loadQuestions();
          this.opsNextCalls.push({
            id:"answer-"+question.id,
            message:"已回答问题「"+question.title+"」："+value
              +"\n\n请使用该问题原本的 operation key 读取答案，并继续之前的操作。",
            attachments:[]
          });
          await this.drainOpsNextCalls();
          this.scrollOpsToLatest(true);
        }catch(error){ this.questionError=error.message; }
        finally{ this.questionBusy=false; }
      },
      showSkills: false, skillPackages: [], skillTree: {}, skillFolders: [],
      skillBusy: false, skillError: "", skillNotice: "", skillQuery: "",
      skillOpenFolder: null, skillDragging: null, skillDropTarget: null,
      async openSkills(){
        this.skillError=""; this.skillNotice=""; this.skillQuery="";
        this.skillDragging=null; this.skillDropTarget=null;
        this.showSkills=true;
        await this.loadSkills();
      },
      async loadSkills(){
        const result=await this.api("GET","/skills");
        this.applySkills(result);
      },
      applySkills(result){
        if(!result) return;
        this.skillPackages=result.packages||[];
        this.skillTree=result.tree||{};
        this.skillFolders=result.folders||Object.keys(this.skillTree);
        if(this.skillOpenFolder && !this.skillFolders.includes(this.skillOpenFolder)) this.skillOpenFolder=null;
      },
      skillSearchResults(){
        const query=this.skillQuery.trim().toLowerCase();
        if(!query) return [];
        const matches=[];
        for(const folder of this.skillFolders){
          for(const item of (this.skillTree[folder]||[])){
            const haystack=(item.name+" "+item.repository+" "+item.path).toLowerCase();
            if(haystack.includes(query)) matches.push(item);
          }
        }
        return matches;
      },
      skillDragStart(item){ this.skillDragging=item; },
      async skillDrop(folder){
        const item=this.skillDragging;
        this.skillDropTarget=null; this.skillDragging=null;
        if(!item || item.folder===folder) return;
        this.skillError=""; this.skillNotice="";
        try{
          this.applySkills(await this.api("POST","/skills/move",{repository:item.repository,path:item.path,folder}));
          this.skillNotice=item.name+" moved to "+folder;
        }catch(error){ this.skillError=error.message||"could not move the skill"; }
      },
      async installSkillSpec(){
        const spec=this.skillQuery.trim();
        if(this.skillBusy||!spec) return;
        this.skillBusy=true; this.skillError=""; this.skillNotice="Running npx skills add "+spec+"…";
        try{
          const result=await this.api("POST","/skills/add",{spec});
          this.applySkills(result);
          this.skillQuery=""; this.skillNotice="Installed "+spec;
        }catch(error){ this.skillNotice=""; this.skillError=error.message||"install failed"; }
        finally{ this.skillBusy=false; }
      },
      async uploadSkillFile(event){
        const file=(event.target.files||[])[0]; event.target.value="";
        if(!file) return;
        this.skillBusy=true; this.skillError=""; this.skillNotice="";
        try{
          const form=new FormData(); form.append("file",file);
          const response=await fetch("/skills/upload",{method:"POST",body:form,credentials:"same-origin"});
          const text=await response.text(); let data=null; try{ data=text?JSON.parse(text):null; }catch(error){}
          if(!response.ok) throw new Error((data&&data.detail)||("upload failed: "+response.status));
          this.applySkills(data);
          this.skillOpenFolder="Custom";
          this.skillNotice=file.name+" added to Custom";
        }catch(error){ this.skillError=error.message||"upload failed"; }
        finally{ this.skillBusy=false; }
      },
      async toggleSkill(pkg){
        try{ this.applySkills(await this.api("PATCH","/skills",{repository:pkg.repository,enabled:!pkg.enabled})); }
        catch(error){ this.skillError=error.message; }
      },
      async selectLegacyMember(name){
        this.cfg=await this.api("PUT","/config",{use_legacy_member:name});
        delete this._edits.member;
        this.flash("Shared Member configuration selected");
      },
      async clearMemberBackup(){
        this.cfg=await this.api("PUT","/config",{clear_member_backup:true});
        delete this._edits.member_backup;
        this.flash("backup slot cleared");
      },
      setField(name, field, value){ (this._edits[name]=this._edits[name]||{})[field]=value; },
      async saveIPC(){
        const body={}; if(this._edits.diamond) body.diamond=this._edits.diamond;
        if(this._edits.member) body.member=this._edits.member;
        if(this._edits.member_backup) body.member_backup=this._edits.member_backup;
        this.cfg=await this.api("PUT","/config",body);
        if(this._edits.ops_agent) this.opsCfg=await this.api("PUT","/api/ops/config",this._edits.ops_agent);
        this._edits={}; this._removedMembers=[]; this.flash("config saved");
      },
      async runHealth(){
        const result=await this.api("POST","/config/health"); this.health=result.results;
        if(this.opsCfg?.configured){
          try{ this.health={...this.health,ops_agent:await this.api("POST","/api/ops/config/health")}; }
          catch(error){ this.health={...this.health,ops_agent:{ok:false}}; }
        }
        this.flash("health checked");
      },

      async openMemory(){
        this.memories=await this.api("GET","/memory");
        if(!this.catalogTree.length){
          const c=await this.api("GET","/memory/catalog");
          this.catalogTree=c.children||[];
          for(const node of this.catalogTree) this.catalogOpen[node.path]=true;
        }
        this.showMemory=true;
      },
      catalogRows(){
        const out=[];
        const walk=(nodes,depth)=>{
          for(const node of nodes||[]){
            out.push({key:"g:"+node.path,node,depth});
            if(this.catalogOpen[node.path]){
              walk(node.children,depth+1);
              for(const entry of node.entries||[]) out.push({key:"e:"+node.path+":"+entry.id,entry,depth:depth+1});
            }
          }
        };
        walk(this.catalogTree,0);
        return out;
      },
      toggleCatalog(path){ this.catalogOpen[path]=!this.catalogOpen[path]; },
      async openCatalogDoc(id){ this.selectedCatalog=await this.api("GET","/memory/catalog/"+encodeURIComponent(id)); },
      async addMemory(){ await this.api("POST","/memory",{category:this.nm.category,title:this.nm.title,
        content:this.nm.content,tags:this.nm.tags.split(",").map(t=>t.trim()).filter(Boolean)});
        this.nm={category:"knowledge",title:"",content:"",tags:""}; this.showAddMem=false; this.memories=await this.api("GET","/memory"); },
      async deriveMemory(){ const r=await this.api("POST","/memory/derive"); this.flash("exported: "+r.vault); },
  };
}
