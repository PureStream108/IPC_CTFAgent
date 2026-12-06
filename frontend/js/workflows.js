function ipcWorkflows() {
  return {
      async loadOpsWorkflows(){
        const data=await this.api("GET","/api/ops/workflows");
        this.opsWorkflows=data.workflows||[];
        if(this.opsWorkflowId&&!this.opsWorkflows.some(workflow=>workflow.id===this.opsWorkflowId)) this.opsWorkflowId=null;
      },
      async loadWorkflowPresets(){
        try{
          const data=await this.api("GET","/api/ops/workflow-templates");
          this.workflowTemplates=data.templates||[];
        }catch(error){ this.workflowTemplates=[]; }
      },
      workflowPreset(presetId){
        return this.workflowTemplates.find(item=>item.id===presetId)||null;
      },
      presetTitle(presetId){
        return this.workflowPreset(presetId)?.name || presetId;
      },
      presetSummary(presetId){
        return this.workflowPreset(presetId)?.ipc_setup?.summary || "";
      },
      presetSetupPrompt(presetId){
        return this.workflowPreset(presetId)?.ipc_setup?.prompt ||
          ("Set up the built-in "+presetId+" preset workflow through IPC. Ask me for "+
           "missing platform details with question and never ask for credentials in ordinary chat.");
      },
      async startPresetWithIpc(presetId){
        if(!this.opsCfg){
          try{ this.opsCfg=await this.api("GET","/api/ops/config"); }catch(error){}
        }
        if(!this.opsCfg?.configured){
          this.flash("请先在 Config 中配置 IPC API");
          this.openIPCConfig();
          return;
        }
        if(!this.workflowTemplates.length) await this.loadWorkflowPresets();
        const prompt=this.presetSetupPrompt(presetId);
        this.showOps=true;
        if(this.opsBusy){
          this.opsNextCalls.push({id:"preset-"+Date.now()+"-"+this.opsNextCalls.length,message:prompt,attachments:[]});
          this.flash("预设配置请求已排到当前 IPC 任务之后");
          return;
        }
        await this.runOpsMessage(prompt,[]);
      },
      selectedOpsWorkflow(){ return this.opsWorkflows.find(workflow=>workflow.id===this.opsWorkflowId)||null; },
      categoryLabel(category){ return category==="web+pwn" ? "Web/Pwn" : (category||"misc"); },
      selectOpsWorkflow(workflowId){
        this.opsWorkflowId = this.opsWorkflowId===workflowId ? null : workflowId;
        this.opsConfirmInput=""; this.opsResult=null;
      },
      async confirmOpsWorkflow(){
        const workflow=this.selectedOpsWorkflow(); if(!workflow) return;
        const response=await this.api("POST","/api/ops/workflows/"+workflow.id+"/confirm",{confirmation_phrase:this.opsConfirmInput});
        this.workflowTokens={...this.workflowTokens,[workflow.id]:response.execution_token};
        this.opsWorkflows=this.opsWorkflows.map(item=>item.id===workflow.id?response.workflow:item);
        this.opsConfirmInput=""; this.flash("workflow authorized");
      },
      async authorizeOpsWorkflow(){
        const workflow=this.selectedOpsWorkflow(); if(!workflow||this.opsWorkflowBusy) return;
        this.opsWorkflowBusy=true; this.opsConfirmError="";
        try{
          const preview=await this.api("GET","/api/ops/workflows/"+workflow.id+"/confirmation");
          if((preview.missing_secrets||[]).length){
            this.opsConfirmError="The workflow is missing required configuration; answer the pending IPC question first.";
            return;
          }
          this.opsConfirmInput=preview.confirmation_phrase;
          await this.confirmOpsWorkflow();
        }catch(error){
          this.opsConfirmError=error.message||"authorization failed";
        }finally{
          this.opsConfirmInput=""; this.opsWorkflowBusy=false;
        }
      },
      async deleteOpsWorkflow(workflow){
        if(!workflow||this.opsWorkflowBusy) return;
        if(!confirm("Delete workflow \""+workflow.name+"\"?\n\nIts stored secrets and the execution capability are removed. Imported projects are not deleted.")) return;
        this.opsWorkflowBusy=true;
        try{
          await this.api("DELETE","/api/ops/workflows/"+encodeURIComponent(workflow.id));
          const tokens={...this.workflowTokens}; delete tokens[workflow.id]; this.workflowTokens=tokens;
          if(this.opsWorkflowId===workflow.id){ this.opsWorkflowId=null; this.opsResult=null; this.opsConfirmInput=""; }
          await this.loadOpsWorkflows();
          this.flash("workflow deleted");
        }catch(error){
          this.flash(error.message||"could not delete the workflow");
        }finally{ this.opsWorkflowBusy=false; }
      },
      opsStartSelection(){
        const wanted=(this.projectStatusFilter.length||this.competitionFilterId)?this.filteredProjects():this.projects;
        return wanted
          .filter(project=>!["solved","flag_found"].includes(project.status))
          .map(project=>project.external_id)
          .filter(Boolean);
      },
      opsStartSelectionLabel(){
        const selection=this.opsStartSelection();
        if(!this.projectStatusFilter.length && !this.competitionFilterId) return "all unsolved challenges";
        return selection.length+" selected";
      },
      opsStartBlockedReason(){
        const workflow=this.selectedOpsWorkflow();
        if(!workflow) return "Select a workflow first.";
        return "";
      },
      opsStartReady(){ return !this.opsStartBlockedReason(); },
      async startOpsRun(){
        const workflow=this.selectedOpsWorkflow();
        if(!workflow||!this.opsStartReady()||this.opsStartBusy) return;
        this.opsStartBusy=true; this.opsStartError="";
        try{
          const preflight=await this.api("POST","/api/workflows/"+encodeURIComponent(workflow.id)+"/preflight");
          const random=(globalThis.crypto?.randomUUID?.()||Date.now().toString(36)+Math.random().toString(36).slice(2));
          const payload={idempotency_key:"ui-"+random};
          // Only challenges this workflow actually serves may be selected; the
          // project list may still hold another run's projects.
          const owned=new Set(((preflight&&preflight.challenges)||[]).map(item=>String(item.external_id)));
          const wanted=(this.projectStatusFilter.length||this.competitionFilterId)?this.opsStartSelection():[];
          const selection=wanted.filter(id=>owned.has(String(id)));
          if(selection.length&&selection.length<owned.size) payload.select=selection;
          this.competitionRun=await this.api("POST","/api/workflows/"+encodeURIComponent(workflow.id)+"/start",payload);
          await Promise.all([this.loadProjects(),this.loadCompetitions()]);
          this.flash("run started");
        }catch(error){
          this.opsStartError=error.message||"could not start the run";
        }finally{ this.opsStartBusy=false; }
      },
      async executeOpsWorkflow(operation){
        const workflow=this.selectedOpsWorkflow(); if(!workflow) return;
        const execution_token=this.workflowTokens[workflow.id]; if(!execution_token){ this.flash("authorize the workflow first"); return; }
        this.opsResult=await this.api("POST","/api/ops/workflows/"+workflow.id+"/execute",{execution_token,operation});
        if(operation==="import") await Promise.all([this.loadProjects(),this.loadCompetitions()]);
      },
      async revokeOpsWorkflow(){
        const workflow=this.selectedOpsWorkflow(); if(!workflow) return;
        const updated=await this.api("POST","/api/ops/workflows/"+workflow.id+"/revoke");
        const tokens={...this.workflowTokens}; delete tokens[workflow.id]; this.workflowTokens=tokens;
        this.opsWorkflows=this.opsWorkflows.map(item=>item.id===workflow.id?updated:item);
        this.opsResult=null; this.flash("workflow revoked");
      },
  };
}
