function ipcApp() {
    return {
      ...pentestWorkspace(),
      projects: [], selectedId: null, current: null, broadcasts: [],
      categories: ["pwn","reverse","crypto","web","misc","ai","osint","pentest","web+pwn"],
      sidebarOpen: true, sideTab: "detail", logEnabled: true, logSearch: "", logEntries: [], llmEntries: [],
      showNewProject: false, showIPC: false, showMemory: false, showAddMem: false, showWP: false,
      showGlobalLogs: false, showGlobalWP: false, showOps: false,
      _appStarted: false,
      np: { title:"", category:"web", origin:"", goal:"", hints:[{content:""}] },
      newHint: { content:"", creator:"human" },
      nm: { category:"knowledge", title:"", content:"", tags:"" },
      cfg: null, opsCfg: null, health: {}, memories: [], wpText: "", toast: "",
      wpViewMode: "preview", wpSource: "global", wpProjectId: null, wpEtag: "", wpUpdatedAt: "",
      wpLiveStatus: "offline", wpEventSource: null, wpPollTimer: null, wpReconnectTimer: null,
      wpRetryCount: 0, wpPollToken: 0, wpUpdatedFlash: false, wpFlashTimer: null,
      wpLoading: false, wpError: "", wpNotice: "",
      _removedMembers: [],
      memoryTab: "catalog", catalogTree: [], catalogOpen: {}, selectedCatalog: null,
      globalLogs: [], selectedLogProjectId: null, globalLogKind: "project_log", completedWPs: [], selectedCompletedWPId: null,
      globalLogEntries: [], globalLogLoading: false, globalLogToken: 0, logCompetitionFilterId: "", _ticking: false, _loadingLog: false,
      opsBusy: false, opsStreaming: false, opsInterrupting: false, opsUploading: false, opsCompacting: false, opsRunId: null, opsNextCalls: [], opsSessions: [], opsSessionId: null, opsMessages: [], opsInput: "", opsAttachments: [], opsAtBottom: true,
      opsAnswer: "", opsReasoning: "", opsReasoningOpen: false, opsToolNames: [], opsToolsOpen: false,
      opsError: "", opsRetryMessage: null, opsRunStartedAt: 0, projectPhaseErrorOpen: false,
      opsWorkflows: [], opsWorkflowId: null, workflowTokens: {}, workflowTemplates: [],
      opsConfirmInput: "", opsResult: null,
      opsWorkflowBusy: false, opsConfirmError: "",
      opsStartBusy: false, opsStartError: "",
      projectStatusFilter: [], projectFilterOpen: false,
      competitions: [], competitionFilterId: "", competitionFilterOpen: false,
      runs: [], showRuns: false, selectedRunId: null, runSnapshot: null, runsLoading: false, runControlBusy: false,
      competitionRun: null, wpEnabled: true,
      nowMs: Date.now(), selectedNode: null, cy: null, _poll: null, _clock: null,
      edgeFlowEnabled: true, ctfReducedMotion: false, ctfInspectorOpen: false, _flowFrame: null, _lastFlowAt: 0,

      async init() {
        window._ipc = this;
        this.sidebarOpen = window.innerWidth >= 768;
        this.workspaceMode = localStorage.getItem("ipc.workspace") === "pentest" ? "pentest" : "ctf";
        this.ctfReducedMotion=window.matchMedia?.("(prefers-reduced-motion: reduce)").matches || false;
        this.edgeFlowEnabled=!this.ctfReducedMotion;
        try{ this.wpViewMode = localStorage.getItem("ipc.wp.viewMode") === "source" ? "source" : "preview"; }catch(error){}
        if(!this._wpUnloadBound){
          this._wpUnloadBound = true;
          window.addEventListener("beforeunload", () => this.closeProjectWPLive());
        }
        await this.startApp();
      },
      clearAppData(){
        this.projects=[]; this.selectedId=null; this.current=null; this.broadcasts=[];
        this.logEntries=[]; this.llmEntries=[]; this.globalLogs=[]; this.globalLogEntries=[]; this.globalLogToken=0; this.logCompetitionFilterId=""; this.completedWPs=[]; this.memories=[];
        this.cfg=null; this.opsCfg=null; this.opsSessions=[]; this.opsSessionId=null; this.opsMessages=[]; this.opsRunId=null; this.opsNextCalls=[]; this.opsAttachments=[]; this.opsStreaming=false; this.opsInterrupting=false; this.opsUploading=false; this.opsWorkflows=[]; this.opsWorkflowId=null;
        this.opsAnswer=""; this.opsReasoning=""; this.opsToolNames=[]; this.opsError=""; this.opsRetryMessage=null;
        this.workflowTokens={}; this.workflowTemplates=[]; this.opsResult=null;
        this.competitionRun=null; this.competitions=[]; this.competitionFilterId=""; this.competitionFilterOpen=false;
        this.runs=[]; this.showRuns=false; this.selectedRunId=null; this.runSnapshot=null;
        this.closeProjectWPLive(); this.showWP=false; this.wpText="";
        this.stopEdgeFlow(); this._ctfManualByProject=new Map(); this._ctfLayoutProject=null; this._ctfManualPositions=null;
        if(this.cy){ this.cy.destroy(); this.cy=null; }
      },
      async startApp(){
        if(this._appStarted) return;
        this._appStarted=true;
        try{
          await Promise.all([this.loadProjects(), this.loadCompetitions()]);
          await this.loadRuns();
          await this.loadBroadcasts();
          const status=await this.api("GET","/logs/status"); this.logEnabled=status.enabled;
          try{ const wpStatus=await this.api("GET","/wp/status"); this.wpEnabled=!!wpStatus.enabled; }catch(error){}
          if(this.workspaceProjects().length) await this.openProject(this.workspaceProjects()[0].id);
          this._clock=setInterval(()=>{ this.nowMs=Date.now(); },1000);
          this._poll=setInterval(()=>this.tick(),2500);
        }catch(error){
          this._appStarted=false;
          this.flash(error.message||"Failed to load IPC");
        }
      },
      stopApp(){
        if(this._clock) clearInterval(this._clock);
        if(this._poll) clearInterval(this._poll);
        this.stopEdgeFlow();
        this._clock=null; this._poll=null; this._appStarted=false;
      },
      async tick() {
        if(this._ticking) return;
        this._ticking=true;
        this.nowMs = Date.now();
        try{
          await this.loadProjects(); await this.loadBroadcasts();
          if (this.selectedId) { await this.loadProject(this.selectedId); this.renderGraph(false); }
          if (this.selectedId && this.sideTab==='log') await this.loadLog();
          if(this.showOps && this.opsRunId && !this.opsStreaming) await this.pollOpsRun();
          if(this.showOps && this.opsSessionId) await this.loadQuestions();
        }catch(error){}finally{ this._ticking=false; }
      },
      async api(method, path, body) {
        const opt = { method, headers: {}, credentials:"same-origin" };
        if (body !== undefined) { opt.headers["Content-Type"]="application/json"; opt.body=JSON.stringify(body); }
        const r = await fetch(path, opt);
        if (r.status===204) return null;
        const txt = await r.text();
        let data; try { data = txt ? JSON.parse(txt) : null; } catch(e){ data = txt; }
        if (!r.ok) {
          const detail=(data&&data.detail)||("error "+r.status);
          this.flash(detail);
          throw new Error(detail);
        }
        return data;
      },
      flash(m){ this.toast=m; setTimeout(()=>this.toast="",2500); },
      countBy(s){ return this.workspaceProjects().filter(p=>s==='solved' ? ['solved','completed'].includes(p.status) : p.status===s).length; },
      get hasActive(){ return this.workspaceProjects().some(p=>!["solved","completed","stopped","timeout","infra_error","failed"].includes(p.status)); },
      statusColor(s){ return {running:"text-teal-600",created:"text-slate-500",flag_found:"text-emerald-600",
        solved:"text-emerald-700",completed:"text-emerald-700",timeout:"text-orange-600",infra_error:"text-rose-600",failed:"text-rose-600",
        stopped:"text-amber-600",active:"text-teal-600",done:"text-slate-500",paused:"text-amber-600",idle:"text-slate-400"}[s]||"text-slate-500"; },
      projectStatusBadgeClass(s){ return {running:"bg-teal-50 text-teal-700",created:"bg-slate-100 text-slate-600",
        flag_found:"bg-emerald-50 text-emerald-700",solved:"bg-emerald-100 text-emerald-800",completed:"bg-emerald-100 text-emerald-800",
        timeout:"bg-orange-50 text-orange-700",infra_error:"bg-rose-50 text-rose-700",failed:"bg-rose-50 text-rose-700",
        stopped:"bg-amber-50 text-amber-700"}[s]||"bg-slate-100 text-slate-600"; },
      factBadgeClass(id){ return id==="origin" ? "bg-teal-50 text-teal-700" : id==="goal" ? "bg-rose-50 text-rose-600" : "bg-brand-50 text-brand-700"; },
      formatTime(ts){ if(!ts) return ""; return new Date(ts).toLocaleTimeString([], {hour:"2-digit", minute:"2-digit", second:"2-digit"}); },
      parseTimestamp(ts){ const ms = Date.parse(ts || ""); return Number.isNaN(ms) ? null : ms; },
      formatDuration(ms){
        const totalSeconds = Math.max(0, Math.floor(ms / 1000));
        const hours = Math.floor(totalSeconds / 3600);
        const minutes = Math.floor((totalSeconds % 3600) / 60);
        const seconds = totalSeconds % 60;
        return [hours, minutes, seconds].map(v => String(v).padStart(2, "0")).join(":");
      },
      projectElapsed(project){
        const start = this.parseTimestamp(project?.created_at);
        if (start === null) return "--:--:--";
        const frozen = ["solved","completed","stopped","timeout","infra_error","failed"].includes(project.status) ? this.parseTimestamp(project.flag_verified_at||project.updated_at) : null;
        const end = frozen === null ? this.nowMs : frozen;
        return this.formatDuration(Math.max(0, end - start));
      },
      currentElapsed(){ return this.projectElapsed(this.current?.project); },

      ...ipcProjects(),
      ...ipcLogs(),
      ...ipcCtfGraph(),
      ...ipcWriteups(),
      ...ipcOpsChat(),
      ...ipcWorkflows(),
      ...ipcSettings(),
    };
}
