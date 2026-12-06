function ipcProjects() {
  return {
      async loadProjects(){
        const list = await this.api("GET","/projects");
        this.projects = [...list].sort((a, b) =>
          (this.projectStatusRank(a.status) - this.projectStatusRank(b.status))
          || (a.id < b.id ? 1 : -1));
      },
      projectStatusGroups: [
        {key:"solved", label:"Solved"},
        {key:"running", label:"Running"},
        {key:"created", label:"Created"},
        {key:"stopped", label:"Stopped"},
      ],
      projectStatusGroup(status){
        if(["solved","completed","flag_found"].includes(status)) return "solved";
        if(status==="running") return "running";
        if(status==="created") return "created";
        return "stopped";
      },
      projectStatusRank(status){
        const order={solved:0, running:1, created:2, stopped:3};
        return order[this.projectStatusGroup(status)] ?? 3;
      },
      projectStatusGroupCount(key){
        return this.competitionProjects().filter(project=>this.projectStatusGroup(project.status)===key).length;
      },
      toggleProjectStatusFilter(key){
        this.projectStatusFilter=this.projectStatusFilter.includes(key)
          ? this.projectStatusFilter.filter(item=>item!==key)
          : [...this.projectStatusFilter,key];
      },
      async loadCompetitions(){
        try{
          const data=await this.api("GET","/projects/competitions");
          this.competitions=data.competitions||[];
        }catch(error){ this.competitions=[]; }
        if(this.competitionFilterId && !this.competitions.some(item=>item.id===this.competitionFilterId)){
          this.competitionFilterId="";
        }
      },
      selectCompetitionFilter(id){
        this.competitionFilterId=this.competitionFilterId===id ? "" : id;
        this.competitionFilterOpen=false;
      },
      clearCompetitionFilter(){ this.competitionFilterId=""; this.competitionFilterOpen=false; },
      competitionProjects(){
        if(!this.competitionFilterId) return this.workspaceProjects();
        const group=this.competitions.find(item=>item.id===this.competitionFilterId);
        const ids=new Set(group?.project_ids||[]);
        return this.workspaceProjects().filter(project=>ids.has(project.id));
      },
      competitionProjectCount(item){
        const ids=new Set(item?.project_ids||[]);
        return this.workspaceProjects().filter(project=>ids.has(project.id)).length;
      },
      visibleCompetitions(){
        return this.competitions.filter(item=>this.competitionProjectCount(item)>0);
      },
      competitionFilterLabel(){
        const group=this.competitions.find(item=>item.id===this.competitionFilterId);
        return group?.label || "";
      },
      filteredProjects(){
        const base=this.competitionProjects();
        if(!this.projectStatusFilter.length) return base;
        return base.filter(project=>
          this.projectStatusFilter.includes(this.projectStatusGroup(project.status)));
      },
      async loadBroadcasts(){ this.broadcasts = await this.api("GET","/broadcasts"); },
      async loadProject(id){
        const detail = await this.api("GET","/projects/"+id);
        if(id !== this.selectedId) return;
        this.current = detail;
        if(detail.project.category === "pentest") await this.loadPentest(id);
      },
      async openProject(id){
        if(this.showWP && this.wpSource==="project" && this.wpProjectId!==id) this.closeProjectWP();
        this.selectedId=id; this.selectedNode=null; this.ctfInspectorOpen=false; this.pentestSelected=null; this.pentestBoard=null; this.pentestGraph=null; this.pentestRequest++; this.pentestInspectorOpen=false; this.sideTab=this.workspaceMode==='pentest' ? 'pentest' : 'detail';
        this.stopEdgeFlow(); if(this.cy){ this.cy.destroy(); this.cy=null; }
        await this.loadProject(id); await this.loadLog();
        this.$nextTick(()=>{
          if(id===this.selectedId && this.workspaceMode!=="pentest") this.renderGraph(true);
        });
      },
      async createProject(){
        const body={title:this.np.title,category:this.np.category,origin:this.np.origin,goal:this.np.goal,
          hints:this.np.hints.filter(h=>h.content.trim()).map(h=>({content:h.content,creator:"human"}))};
        if(body.category === "pentest") body.pentest = {scope: this.np.origin,
          constraints: this.pentestConstraints.split("\n").map(s=>s.trim()).filter(Boolean),
          goals: this.pentestGoals.split("\n").map(s=>s.trim()).filter(Boolean)};
        const d=await this.api("POST","/projects",body);
        const files=this.$refs.npfile.files;
        for(const f of files){ const fd=new FormData(); fd.append("file",f); await fetch("/projects/"+d.project.id+"/attachments",{method:"POST",body:fd}); }
        this.showNewProject=false; this.np={title:"",category:"web",origin:"",goal:"",hints:[{content:""}]};
        await this.loadProjects();
        const mode = d.project.category === "pentest" ? "pentest" : "ctf";
        if(this.workspaceMode !== mode) await this.switchWorkspace(mode);
        await this.openProject(d.project.id);
      },
      async addHint(){
        if(!this.selectedId) return;
        const content=this.newHint.content.trim();
        if(!content) return;
        const creator=(this.newHint.creator||"human").trim()||"human";
        await this.api("POST","/projects/"+this.selectedId+"/hints",{content,creator});
        this.newHint={content:"",creator};
        await this.loadProject(this.selectedId);
        await this.loadProjects();
        this.sideTab="hints";
        this.renderGraph(false);
        this.flash("hint added");
      },
      async startSolve(){ const r=await this.api("POST","/projects/"+this.selectedId+"/start"); this.flash("IPC queued: "+(r.phase||r.status)); await this.loadProject(this.selectedId); this.renderGraph(); },
      async resumeSolve(){ const r=await this.api("POST","/projects/"+this.selectedId+"/resume"); this.flash("IPC queued: "+(r.phase||r.status)); await this.loadProject(this.selectedId); this.renderGraph(); },
      async reopenProject(){ await this.api("POST","/projects/"+this.selectedId+"/reopen"); this.flash("reopened"); await this.loadProject(this.selectedId); this.renderGraph(); },
      async stopSolve(){ await this.api("POST","/projects/"+this.selectedId+"/stop"); await this.loadProject(this.selectedId); },
      async stopAll(){
        await this.loadRuns();
        const run=this.activeRun();
        if(this.workspaceMode!=="pentest" && run){
          if(!confirm("Stop run "+run.id+"? Assignments are released and instances are stopped.")) return;
          await this.api("POST","/api/runs/"+encodeURIComponent(run.id)+"/stop",{revision:run.revision});
          await Promise.all([this.loadProjects(),this.loadRuns()]);
          return;
        }
        const active = this.workspaceProjects().filter(p=>!["solved","completed","stopped","timeout","infra_error","failed"].includes(p.status));
        for(const project of active) await this.api("POST","/projects/"+project.id+"/stop");
        await this.loadProjects();
      },
      async loadRuns(){
        try{ const data=await this.api("GET","/api/runs?limit=50"); this.runs=data.runs||[]; }
        catch(error){ this.runs=[]; }
      },
      async openRuns(){
        this.showRuns=true;
        await this.loadRuns();
        if(!this.runs.some(item=>item.id===this.selectedRunId)) this.selectedRunId=this.runs[0]?.id||null;
        if(this.selectedRunId) await this.selectRun(this.selectedRunId);
        else this.runSnapshot=null;
      },
      async selectRun(runId){
        if(!runId) return;
        this.selectedRunId=runId;
        try{ this.runSnapshot=await this.api("GET","/api/runs/"+encodeURIComponent(runId)); }
        catch(error){ this.runSnapshot=null; }
      },
      async runControl(action){
        const run=this.runSnapshot?.run; if(!run||this.runControlBusy) return;
        if(action==="stop" && !confirm("Stop run "+run.id+"? Assignments are released and instances are stopped.")) return;
        this.runControlBusy=true;
        try{
          await this.api("POST","/api/runs/"+encodeURIComponent(run.id)+"/"+action,{revision:run.revision});
          await this.loadRuns();
          await this.selectRun(run.id);
          await Promise.all([this.loadProjects(),this.loadCompetitions()]);
        }catch(error){}
        finally{ this.runControlBusy=false; }
      },
      runStatusClass(status){ return {running:"bg-teal-50 text-teal-700",paused:"bg-amber-50 text-amber-700",blocked:"bg-rose-50 text-rose-700",stopped:"bg-slate-100 text-slate-600",finished:"bg-emerald-50 text-emerald-700",draining:"bg-sky-50 text-sky-700"}[status]||"bg-slate-100 text-slate-600"; },
      activeRun(){ return this.runs.find(item=>!["finished","stopped"].includes(item.status))||null; },
      ctfRunLabel(){ const run=this.activeRun(); return run ? (run.status+" · "+run.id) : "No active run"; },
      async deleteProject(){ if(!confirm("Delete project?"))return; await this.api("DELETE","/projects/"+this.selectedId);
        this.pentestRequest++; this.selectedId=null; this.current=null; this.selectedNode=null; this.pentestBoard=null; this.pentestGraph=null; this.pentestSelected=null; await Promise.all([this.loadProjects(),this.loadCompetitions()]); this.stopEdgeFlow(); if(this.cy){this.cy.destroy();this.cy=null;} },
  };
}
