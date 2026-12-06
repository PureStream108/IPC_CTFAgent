function ipcCtfGraph() {
  return {
      buildElements(){
        const d=this.current; if(!d) return {nodes:[],edges:[]};
        const nodes=[], edges=[]; const have=new Set();
        const add=(id,data)=>{
          if(have.has(id))return;
          have.add(id);
          const size=this.nodeSize(data.label,data.ntype);
          nodes.push({data:{id,...data,width:size.width,height:size.height}});
        };
        for(const a of d.agents){
          add(a.name,{label:a.name.toUpperCase(),ntype:a.role,kind:"agent",agent:a.name,state:a.state});
        }
        for(const f of d.facts){
          const t=f.id==="origin"?"origin":(f.id==="goal"?"goal":"fact");
          const prefix=f.id==="origin"?"ORIGIN":f.id==="goal"?"GOAL":f.id;
          add("fact:"+f.id,{label:prefix+": "+this.truncate(f.description,42),ntype:t,kind:"fact",factId:f.id,description:f.description});
        }
        if(have.has("fact:origin")&&have.has("ipc")){
          edges.push({data:{id:"origin_ipc",source:"fact:origin",target:"ipc",etype:"orch",label:"start"}});
        }
        for(const a of d.agents){
          const contextSource=this.memberContextSource(a.name);
          const contextEdge=this.memberContextEdgeId(a.name);
          if(a.role==="member"&&contextSource&&contextEdge&&have.has(contextSource)&&have.has(a.name)){
            edges.push({data:{id:contextEdge,source:contextSource,target:a.name,etype:"context",label:"context"}});
          }
        }
        const addDerivation=(intent, target, kind, label="")=>{
          for(const source of this.intentDisplaySources(intent)){
            if(have.has(source)){
              edges.push({data:{id:this.derivationEdgeId(intent,source),source,target,etype:kind,intentId:intent.id,label}});
            }
          }
        };
        for(const i of d.intents){
          const intentNode=this.intentNodeId(i);
          const ntype=i.to ? "intent_done" : (i.worker ? "in_progress" : "unclaimed");
          const label=this.intentGraphLabel(i);
          add(intentNode,{label,ntype,kind:"intent",intentId:i.id,description:i.description,creator:i.creator,worker:i.worker});
          addDerivation(i,intentNode,i.to ? "derive" : "explore",i.to ? "" : (i.description||"explore"));
          if(i.to&&have.has("fact:"+i.to)){
            edges.push({data:{id:this.intentResultEdgeId(i),source:intentNode,target:"fact:"+i.to,etype:"create",intentId:i.id,label:""}});
          }
        }
        const resolve=(ref)=>{ if(ref.startsWith("fact:"))return ref; if(ref.startsWith("intent:"))return ref;
          if(ref==="flag"){add("flag",{label:"FLAG",ntype:"flag",kind:"special",specialId:"flag"});return "flag";}
          if(ref==="wp"){add("wp",{label:"WP",ntype:"wp",kind:"special",specialId:"wp"});return "wp";}
          return ref; };
        for(const l of d.agent_links){ if(!["start","assign","report","flag","wp","return","curate"].includes(l.kind)) continue; const s=resolve(l.src),t=resolve(l.dst); if(!have.has(s)||!have.has(t)) continue;
          edges.push({data:{id:"L"+l.id,source:s,target:t,etype:l.kind==="curate"?"curate":"orch",label:l.kind==="curate"?"审阅":l.kind}}); }
        return {nodes,edges:this.decorateCtfEdges(edges)};
      },
      truncate(text,n){ text=(text||"").trim(); return text.length>n ? text.slice(0,n-1)+"..." : text; },
      agentRecord(name){ return this.current ? this.current.agents.find(a=>a.name===name) || null : null; },
      agentRole(name){ return this.agentRecord(name)?.role || ""; },
      originDisplaySource(owner=null){ return owner || (this.agentRecord("aventurine") ? "aventurine" : null); },
      intentNodeId(intent){ const id=typeof intent==="string" ? intent : intent?.id; return "intent:"+id; },
      derivationEdgeId(intent,source){ return `P${intent.id}_${source.replace(/[^A-Za-z0-9_-]/g,"_")}`; },
      intentResultEdgeId(intent){ return `R${intent.id}_${String(intent.to||"open").replace(/[^A-Za-z0-9_-]/g,"_")}`; },
      intentGraphLabel(intent){
        const desc=this.truncate(intent?.description || "explore", intent?.to ? 34 : 28);
        const creator=intent?.creator || "-";
        const worker=intent?.worker || "-";
        return `${intent?.id || "intent"}: ${desc}\nC: ${creator}\nW: ${worker}`;
      },
      memberContextSource(name){
        const agent=this.agentRecord(name);
        if(!agent||agent.role!=="member"||!agent.start_fact_id||agent.start_fact_id==="origin") return null;
        return "fact:"+agent.start_fact_id;
      },
      memberContextEdgeId(name){
        const source=this.memberContextSource(name);
        return source ? `C${name}_${source.replace(/[^A-Za-z0-9_-]/g,"_")}` : null;
      },
      memberForIntent(intent){
        if(!this.current||!intent) return null;
        if(intent.creator && this.agentRole(intent.creator)==="member") return intent.creator;
        const linked=this.current.agent_links.find(l=>l.kind==="explore" && l.dst===`intent:${intent.id}` && this.agentRole(l.src)==="member");
        if(linked) return linked.src;
        if(intent.worker && this.agentRole(intent.worker)==="member") return intent.worker;
        return null;
      },
      intentDisplayOwner(intent){ return this.memberForIntent(intent); },
      intentDisplaySources(intent){
        const owner=this.memberForIntent(intent);
        const from=Array.isArray(intent?.from) ? intent.from : [];
        const facts=from.filter(fid=>fid&&fid!=="origin").map(fid=>"fact:"+fid);
        if(facts.length) return facts;
        if(from.includes("origin")){
          const originSource=this.originDisplaySource(owner);
          return originSource ? [originSource] : [];
        }
        return owner ? [owner] : [];
      },
      decorateCtfEdges(edges){
        const groups=new Map();
        for(const edge of edges){
          const data=edge.data;
          const key=[data.source,data.target].sort().join("\u0000");
          if(!groups.has(key)) groups.set(key,[]);
          groups.get(key).push(data);
        }
        const colors={create:"#059669",derive:"#8b5cf6",explore:"#d97706",context:"#7ca6c5",orch:"#6366f1",curate:"#7c3aed"};
        for(const group of groups.values()){
          group.forEach((data,index)=>{
            const offset=group.length===1 ? 32 : (index-(group.length-1)/2)*48;
            data.curveStyle=data.etype==="context" ? "taxi" : data.etype==="create" ? "bezier" : "unbundled-bezier";
            data.curveDistances=[data.source>data.target ? -offset : offset];
            data.curveWeights=[0.5];
            data.lineColor=colors[data.etype]||"#94a3b8";
          });
        }
        return edges;
      },
      graphStyles(){
        const fontFamily='"PingFang SC","Microsoft YaHei","Noto Sans SC",-apple-system,BlinkMacSystemFont,"Segoe UI",sans-serif';
        const common={"text-valign":"center","text-halign":"center","font-family":fontFamily};
        return [
          {selector:"node",style:{...common,"label":"data(label)","color":"#1e293b","font-size":"11px","font-weight":600,"line-height":1.38,"text-wrap":"wrap","text-max-width":"156px","text-overflow-wrap":"anywhere","width":"data(width)","height":"data(height)","shape":"round-rectangle","background-color":"#fff","border-width":1.5,"border-color":"#818cf8","overlay-opacity":0}},
          {selector:'node[ntype="origin"]',style:{"background-color":"#ecfeff","border-color":"#0891b2","color":"#155e75","text-max-width":"122px"}},
          {selector:'node[ntype="goal"]',style:{"background-color":"#fff1f2","border-color":"#e11d48","color":"#9f1239","text-max-width":"122px"}},
          {selector:'node[ntype="ipc"]',style:{"background-color":"#312e81","border-color":"#312e81","border-width":2,"color":"#fff","text-max-width":"120px"}},
          {selector:'node[ntype="diamond"]',style:{"background-color":"#fff7ed","border-color":"#ea580c","color":"#9a3412","shape":"cut-rectangle","text-max-width":"100px"}},
          {selector:'node[ntype="member"]',style:{"background-color":"#f0f9ff","border-color":"#0284c7","color":"#075985","shape":"hexagon","text-max-width":"100px"}},
          {selector:'node[ntype="curator"]',style:{"background-color":"#f5f3ff","border-color":"#7c3aed","color":"#5b21b6","shape":"hexagon","text-max-width":"116px"}},
          {selector:'node[ntype="flag"]',style:{"background-color":"#059669","border-color":"#059669","shape":"diamond","color":"#fff","width":64,"height":64}},
          {selector:'node[ntype="wp"]',style:{"background-color":"#eff6ff","border-color":"#3b82f6","color":"#1d4ed8","shape":"round-tag","text-max-width":"96px"}},
          {selector:'node[ntype="intent_done"]',style:{"background-color":"#f5f3ff","border-color":"#8b5cf6","color":"#5b21b6","font-size":"10px","text-max-width":"148px"}},
          {selector:'node[ntype="in_progress"]',style:{"background-color":"#fffbeb","border-color":"#d97706","color":"#92400e","font-size":"10px","text-max-width":"148px"}},
          {selector:'node[ntype="unclaimed"]',style:{"background-color":"#f1f5f9","border-color":"#94a3b8","border-style":"dashed","color":"#64748b","font-size":"10px","text-max-width":"148px"}},
          {selector:"node.manual",style:{"underlay-color":"#6366f1","underlay-opacity":0.12,"underlay-padding":5}},
          {selector:"node.is-dragging",style:{"border-color":"#4338ca","border-width":2.5,"underlay-opacity":0.2,"z-index":1000,"opacity":1}},
          {selector:"edge",style:{"width":1.8,"curve-style":"data(curveStyle)","control-point-step-size":44,"control-point-distances":"data(curveDistances)","control-point-weights":"data(curveWeights)","taxi-direction":"vertical","taxi-turn":36,"taxi-turn-min-distance":16,"line-color":"data(lineColor)","target-arrow-color":"data(lineColor)","target-arrow-shape":"triangle","target-arrow-fill":"filled","arrow-scale":0.8,"line-cap":"round","opacity":0.82,"label":"data(label)","font-size":"9px","color":"#64748b","min-zoomed-font-size":10,"text-rotation":"autorotate","text-margin-y":-8,"text-max-width":"180px","text-wrap":"ellipsis","text-background-color":"#f8fafc","text-background-opacity":0.95,"text-background-padding":3,"text-border-width":1,"text-border-color":"#e2e8f0","text-border-opacity":0.65}},
          {selector:'edge[etype="create"]',style:{"width":2.1,"color":"#047857","text-background-color":"#ecfdf5"}},
          {selector:'edge[etype="derive"]',style:{"color":"#6d28d9","text-background-color":"#f5f3ff"}},
          {selector:'edge[etype="explore"]',style:{"line-style":"dashed","line-dash-pattern":[10,7],"color":"#b45309","text-background-color":"#fffbeb"}},
          {selector:'edge[etype="context"]',style:{"line-style":"dashed","line-dash-pattern":[3,5],"width":1.6}},
          {selector:'edge[etype="orch"]',style:{"line-style":"dashed","line-dash-pattern":[2,5],"width":2.2,"color":"#4f46e5","line-gradient-stop-colors":"#6366f1 #06b6d4","line-gradient-stop-positions":"0% 100%"}},
          {selector:'edge[etype="curate"]',style:{"line-style":"dashed","line-dash-pattern":[6,5],"color":"#7c3aed","text-background-color":"#f5f3ff"}},
          {selector:"node.focus",style:{"border-width":2.8,"border-color":"#4338ca","z-index":1000,"underlay-color":"#6366f1","underlay-opacity":0.14,"underlay-padding":6,"overlay-color":"#c7d2fe","overlay-opacity":0.12,"overlay-padding":7}},
          {selector:"edge.focus",style:{"width":2.8,"opacity":1,"z-index":1000,"overlay-color":"#93c5fd","overlay-opacity":0.18,"overlay-padding":5}},
          {selector:".highlight",style:{"z-index":999}},
          {selector:"node.faded",style:{"opacity":0.24}},
          {selector:"edge.faded",style:{"opacity":0.09}},
          {selector:".fresh",style:{"opacity":0}},
        ]; },
      layoutOpts(fit=true, animate=true){ return {name:"dagre",rankDir:"TB",ranker:"longest-path",nodeSep:88,rankSep:116,edgeSep:36,padding:64,fit,animate,animationDuration:520,animationEasing:"ease-in-out-cubic"}; },
      nodeSize(label,ntype){
        if(ntype==="flag") return {width:64,height:64};
        const presets={
          origin:{fontSize:11,maxTextWidth:122,minWidth:106,minHeight:54,paddingX:16,paddingY:12},
          goal:{fontSize:11,maxTextWidth:122,minWidth:106,minHeight:54,paddingX:16,paddingY:12},
          ipc:{fontSize:11,maxTextWidth:120,minWidth:106,minHeight:58,paddingX:18,paddingY:14},
          diamond:{fontSize:11,maxTextWidth:100,minWidth:110,minHeight:58,paddingX:18,paddingY:14},
          member:{fontSize:11,maxTextWidth:100,minWidth:112,minHeight:64,paddingX:18,paddingY:14},
          curator:{fontSize:11,maxTextWidth:116,minWidth:116,minHeight:64,paddingX:18,paddingY:14},
          wp:{fontSize:11,maxTextWidth:96,minWidth:84,minHeight:48,paddingX:16,paddingY:12},
          in_progress:{fontSize:10,maxTextWidth:148,minWidth:108,minHeight:72,paddingX:16,paddingY:13},
          intent_done:{fontSize:10,maxTextWidth:148,minWidth:108,minHeight:72,paddingX:16,paddingY:13},
          unclaimed:{fontSize:10,maxTextWidth:148,minWidth:108,minHeight:72,paddingX:16,paddingY:13},
        };
        const preset=presets[ntype]||{fontSize:11,maxTextWidth:156,minWidth:92,minHeight:54,paddingX:18,paddingY:12};
        const measured=this.measureWrappedText(label,preset.maxTextWidth,preset.fontSize);
        return {
          width:Math.max(preset.minWidth,Math.ceil(measured.width+preset.paddingX*2)),
          height:Math.max(preset.minHeight,Math.ceil(measured.height+preset.paddingY*2)),
        };
      },
      measureWrappedText(text,maxWidth,fontSize){
        const content=(text||"").trim()||" ";
        const lines=[]; let currentWidth=0,currentChars=0,maxLineWidth=0;
        const pushLine=()=>{ if(currentChars===0&&lines.length>0)lines.push(0); else if(currentChars>0)lines.push(currentWidth); maxLineWidth=Math.max(maxLineWidth,currentWidth); currentWidth=0; currentChars=0; };
        for(const char of Array.from(content)){
          if(char==="\n"){ pushLine(); continue; }
          const charWidth=this.estimateLabelCharWidth(char,fontSize);
          if(currentChars>0&&currentWidth+charWidth>maxWidth) pushLine();
          currentWidth+=charWidth; currentChars+=1;
        }
        pushLine();
        const lineCount=Math.max(1,lines.length);
        return {width:Math.min(maxWidth,Math.max(fontSize*1.6,maxLineWidth)),height:lineCount*fontSize*1.35};
      },
      estimateLabelCharWidth(char,fontSize){
        if(/\s/.test(char)) return fontSize*0.35;
        if(/[\u1100-\u115F\u2E80-\uA4CF\uAC00-\uD7A3\uF900-\uFAFF\uFE10-\uFE6F\uFF00-\uFF60\uFFE0-\uFFE6]/.test(char)) return fontSize;
        return fontSize*0.58;
      },
      snapshotNodePositions(){
        const positions=new Map();
        if(!this.cy) return positions;
        this.cy.nodes().forEach(n=>positions.set(n.id(),{x:n.position("x"),y:n.position("y")}));
        return positions;
      },
      anchorPositionFromIds(nodeIds,previousPositions,offset=36){
        const anchors=[];
        for(const nodeId of nodeIds){
          const direct=this.cy?.getElementById(nodeId);
          if(direct?.length){ anchors.push({x:direct.position("x"),y:direct.position("y")}); continue; }
          const cyId=nodeId.startsWith("fact:")?nodeId:"fact:"+nodeId;
          const existing=this.cy?.getElementById(cyId);
          if(existing?.length){ anchors.push({x:existing.position("x"),y:existing.position("y")}); continue; }
          const previous=previousPositions.get(nodeId)||previousPositions.get(cyId);
          if(previous) anchors.push(previous);
        }
        if(!anchors.length) return null;
        const center=anchors.reduce((acc,pos)=>({x:acc.x+pos.x,y:acc.y+pos.y}),{x:0,y:0});
        return {x:center.x/anchors.length,y:center.y/anchors.length+offset};
      },
      initialPositionForNode(nodeData,previousPositions){
        if(!this.current) return null;
        if(nodeData.kind==="intent"){
          const previous=previousPositions.get(nodeData.id);
          if(previous) return previous;
          const intent=this.current.intents.find(i=>i.id===nodeData.intentId);
          return intent ? this.anchorPositionFromIds(this.intentDisplaySources(intent),previousPositions,32) : null;
        }
        if(nodeData.kind==="fact"){
          const intent=this.current.intents.find(i=>i.to===nodeData.factId);
          if(!intent) return null;
          const intentPosition=previousPositions.get(this.intentNodeId(intent))||previousPositions.get("ph:"+intent.id);
          if(intentPosition) return intentPosition;
          return this.anchorPositionFromIds([this.intentNodeId(intent)],previousPositions,44)
            || this.anchorPositionFromIds(this.intentDisplaySources(intent),previousPositions,44);
        }
        return null;
      },
      fadeInFreshElement(element){
        if(!element||element.length===0) return;
        element.addClass("fresh");
        setTimeout(()=>{
          if(!element.inside()) return;
          element.animate({style:{opacity:1}},{duration:500,complete:()=>{ if(element.inside()) element.removeStyle("opacity"); }});
          element.removeClass("fresh");
        },30);
      },
      syncCtfLayoutMemory(){
        this._ctfManualByProject ||= new Map();
        if(this._ctfLayoutProject!==this.selectedId){
          this._ctfLayoutProject=this.selectedId;
          this._ctfManualPositions=this._ctfManualByProject.get(this.selectedId)||new Map();
          this._ctfManualByProject.set(this.selectedId,this._ctfManualPositions);
        }
        return this._ctfManualPositions;
      },
      rememberCtfNodePosition(node){
        const positions=this.syncCtfLayoutMemory();
        positions.set(node.id(),{...node.position()});
        node.addClass("manual");
      },
      restoreCtfManualPositions(){
        if(!this.cy || this.workspaceMode!=="ctf") return;
        const positions=this.syncCtfLayoutMemory();
        for(const [id,position] of positions){
          const node=this.cy.getElementById(id);
          if(node.length) { node.position(position); node.addClass("manual"); }
        }
      },
      ctfManualPositionCount(){ return this.syncCtfLayoutMemory().size; },
      nextCtfOpenPosition(){
        const positions=[...this.snapshotNodePositions().values()];
        const right=Math.max(...positions.map(point=>point.x),0)+230;
        const top=Math.min(...positions.map(point=>point.y),0);
        return {x:right,y:top+(positions.size%5)*112};
      },
      bindCtfGraphInteractions(){
        this.cy.on("tap","node",event=>this.onNodeTap(event));
        this.cy.on("tap","edge",event=>this.onEdgeTap(event));
        this.cy.on("tap",event=>{ if(event.target===this.cy) this.clearSelection(); });
        this.cy.on("mouseover","node",()=>{ document.getElementById("cy").style.cursor="grab"; });
        this.cy.on("mouseout","node",()=>{ document.getElementById("cy").style.cursor=""; });
        this.cy.on("grabon","node",event=>{
          document.getElementById("cy").style.cursor="grabbing";
          event.target.addClass("is-dragging");
          this.rememberCtfNodePosition(event.target);
        });
        this.cy.on("freeon","node",event=>{
          document.getElementById("cy").style.cursor="grab";
          event.target.removeClass("is-dragging");
          this.rememberCtfNodePosition(event.target);
        });
        this.cy.on("layoutstop",()=>this.restoreCtfManualPositions());
        if(!this._flowVisibilityBound){
          this._flowVisibilityBound=true;
          document.addEventListener("visibilitychange",()=>{
            if(document.hidden) this.stopEdgeFlow(); else this.startEdgeFlow();
          });
        }
      },
      relayoutCtf(fit=true,animate=true){
        if(!this.cy || this.workspaceMode!=="ctf") return;
        if(this.ctfManualPositionCount()) {
          this.restoreCtfManualPositions();
          if(fit) this.cy.fit(undefined,64);
          return;
        }
        this.cy.layout(this.layoutOpts(fit,animate)).run();
      },
      resetCtfLayout(){
        if(!this.cy || this.workspaceMode!=="ctf") return;
        this.syncCtfLayoutMemory().clear();
        this.cy.nodes().removeClass("manual is-dragging");
        this.relayoutCtf(true,true);
      },
      renderGraph(fit=true){
        if(this.workspaceMode === "pentest") { this.renderPentest(fit); return; }
        const el=document.getElementById("cy"); if(!el) return;
        this.syncCtfLayoutMemory();
        const {nodes,edges}=this.buildElements();
        const viewport=this.cy ? {pan:{...this.cy.pan()},zoom:this.cy.zoom()} : null;
        if(!this.cy){
          this.cy=cytoscape({container:el,elements:[...nodes,...edges],style:this.graphStyles(),layout:this.layoutOpts(fit,false),minZoom:0.18,maxZoom:3.5,autoungrabify:false});
          this.bindCtfGraphInteractions();
          this.startEdgeFlow();
        } else {
          const wantNodes=new Set(nodes.map(n=>n.data.id));
          const wantEdges=new Set(edges.map(e=>e.data.id));
          const previousPositions=this.snapshotNodePositions();
          let changed=false;
          this.cy.nodes().forEach(node=>{
            if(!wantNodes.has(node.id())) { this._ctfManualPositions.delete(node.id()); node.remove(); changed=true; }
          });
          this.cy.edges().forEach(edge=>{ if(!wantEdges.has(edge.id())){ edge.remove(); changed=true; } });
          for(const data of nodes){
            const existing=this.cy.getElementById(data.data.id);
            if(!existing.length){
              const saved=this._ctfManualPositions.get(data.data.id);
              const position=saved||this.initialPositionForNode(data.data,previousPositions)||(this.ctfManualPositionCount() ? this.nextCtfOpenPosition() : null);
              const added=this.cy.add(position ? {...data,position} : data);
              if(saved) added.addClass("manual");
              this.fadeInFreshElement(added);
              changed=true;
            } else {
              const keys=["ntype","label","description","width","height","state"];
              if(keys.some(key=>existing.data(key)!==data.data[key])){ existing.data(data.data); changed=true; }
            }
          }
          for(const data of edges){
            const existing=this.cy.getElementById(data.data.id);
            if(!existing.length){
              const added=this.cy.add(data);
              this.fadeInFreshElement(added);
              changed=true;
            } else if(["etype","label","curveStyle","lineColor"].some(key=>existing.data(key)!==data.data[key])){
              existing.data(data.data); changed=true;
            }
          }
          if(changed) this.relayoutCtf(fit,true);
        }
        if(!fit && viewport){ this.cy.pan(viewport.pan); this.cy.zoom(viewport.zoom); }
        this.refreshGraphDecorations();
      },
      fit(){
        if(!this.cy) return;
        if(this.workspaceMode!=='pentest'){ this.cy.fit(undefined,50); return; }
        const apply=()=>{
          if(!this.cy || this.workspaceMode!=='pentest') return;
          const nodes=this.cy.nodes();
          if(nodes.length) this.cy.fit(nodes.boundingBox({includeLabels:true,includeEdges:false}),80);
        };
        apply();
        if(this._pentestFitTimer) clearTimeout(this._pentestFitTimer);
        this._pentestFitTimer=setTimeout(()=>{
          this._pentestFitTimer=null;
          if(this.cy){ this.cy.resize(); apply(); }
        },240);
      },
      clearSelection(){ this.selectedNode=null; this.ctfInspectorOpen=false; if(this.cy)this.cy.elements().removeClass('highlight focus faded'); },
      onNodeTap(e){
        const n=e.target, kind=n.data('kind');
        if(kind==="fact") this.selectFact(n.data('factId'));
        else if(kind==="intent") this.selectIntent(n.data('intentId'));
        else if(kind==="agent") this.selectAgent(n.data('agent'));
        else if(kind==="special") this.selectSpecial(n.data('specialId'));
        this.sideTab="detail"; this.ctfInspectorOpen=true;
      },
      onEdgeTap(e){ const iid=e.target.data('intentId'); if(iid) this.selectIntent(iid); this.sideTab="detail"; this.ctfInspectorOpen=true; },
      selectFact(id){ this.selectedNode={type:"fact",id}; this.applyLineageHighlightForFact(id); },
      selectIntent(id){ this.selectedNode={type:"intent",id}; this.applyLineageHighlightForIntent(id); },
      selectAgent(id){ this.selectedNode={type:"agent",id}; this.applyFocus([id],[]); },
      selectSpecial(id){ this.selectedNode={type:"special",id}; this.applyFocus([id],[]); },
      refreshGraphDecorations(){ if(!this.selectedNode||!this.cy)return; if(this.selectedNode.type==="fact")this.applyLineageHighlightForFact(this.selectedNode.id); if(this.selectedNode.type==="intent")this.applyLineageHighlightForIntent(this.selectedNode.id); if(this.selectedNode.type==="agent")this.applyFocus([this.selectedNode.id],[]); if(this.selectedNode.type==="special")this.applyFocus([this.selectedNode.id],[]); },
      startEdgeFlow(){
        if(!this.cy || this.workspaceMode!=="ctf" || this._flowFrame || !this.edgeFlowEnabled || this.ctfReducedMotion) return;
        if(typeof document!=="undefined" && document.hidden) return;
        const tick=now=>{
          this._flowFrame=null;
          if(!this.cy || this.workspaceMode!=="ctf" || !this.edgeFlowEnabled || this.ctfReducedMotion || document.hidden) return;
          if(!this._lastFlowAt || now-this._lastFlowAt>=40){
            this.cy.edges('[etype = "explore"], [etype = "orch"]').style("line-dash-offset",-(now/48)%64);
            this._lastFlowAt=now;
          }
          this._flowFrame=window.requestAnimationFrame(tick);
        };
        this._flowFrame=window.requestAnimationFrame(tick);
      },
      stopEdgeFlow(){
        if(this._flowFrame) window.cancelAnimationFrame(this._flowFrame);
        this._flowFrame=null;
      },
      toggleEdgeFlow(){
        if(this.ctfReducedMotion){ this.edgeFlowEnabled=false; return; }
        this.edgeFlowEnabled=!this.edgeFlowEnabled;
        if(this.edgeFlowEnabled) this.startEdgeFlow(); else this.stopEdgeFlow();
      },
      applyFocus(nodeIds,edgeIds){
        if(!this.cy)return; this.cy.elements().removeClass('highlight focus faded');
        const nodes=this.cy.nodes().filter(n=>nodeIds.includes(n.id()));
        const edges=this.cy.edges().filter(e=>edgeIds.includes(e.id()));
        nodes.addClass('focus'); edges.addClass('focus');
        const visible=nodes.add(edges); if(visible.length===0) return;
        this.cy.elements().not(visible).addClass('faded');
      },
      collectIntentElements(intent,nodeIds,edgeIds){
        const intentNode=this.intentNodeId(intent);
        nodeIds.add(intentNode);
        if(intent.to){
          nodeIds.add("fact:"+intent.to);
          edgeIds.add(this.intentResultEdgeId(intent));
        }
        for(const source of this.intentDisplaySources(intent)){
          nodeIds.add(source); edgeIds.add(this.derivationEdgeId(intent,source));
          if(this.agentRole(source)==="member"){
            const contextSource=this.memberContextSource(source);
            const contextEdge=this.memberContextEdgeId(source);
            if(contextSource) nodeIds.add(contextSource);
            if(contextEdge) edgeIds.add(contextEdge);
          }
        }
      },
      collectFactLineage(fid){
        const facts=new Set(), intents=new Set();
        const walkFact=(id)=>{ if(facts.has(id)||!this.current)return; facts.add(id); for(const i of this.current.intents){ if(i.to===id) walkIntent(i.id); } };
        const walkIntent=(id)=>{ if(intents.has(id)||!this.current)return; intents.add(id); const i=this.current.intents.find(x=>x.id===id); if(!i)return; for(const s of i.from){ if(s!=="origin") walkFact(s); } };
        walkFact(fid); return {facts,intents};
      },
      applyLineageHighlightForIntent(iid){
        if(!this.cy||!this.current)return; const i=this.current.intents.find(x=>x.id===iid); if(!i)return;
        const nodeIds=new Set(), edgeIds=new Set(); this.collectIntentElements(i,nodeIds,edgeIds);
        this.applyFocus([...nodeIds],[...edgeIds]);
      },
      applyLineageHighlightForFact(fid){
        if(!this.cy||!this.current)return; const {facts,intents}=this.collectFactLineage(fid);
        const nodeIds=new Set([...facts].map(x=>"fact:"+x)), edgeIds=new Set();
        for(const iid of intents){ const i=this.current.intents.find(x=>x.id===iid); if(i)this.collectIntentElements(i,nodeIds,edgeIds); }
        nodeIds.add("fact:"+fid); this.applyFocus([...nodeIds],[...edgeIds]);
      },
      getFactRecord(fid){ return this.current ? this.current.facts.find(f=>f.id===fid) || null : null; },
      selectedFactId(){ return this.selectedNode?.type==="fact" ? this.selectedNode.id : null; },
      selectedFactRecord(){ const id=this.selectedFactId(); return id ? this.getFactRecord(id) : null; },
      selectedFactProducingIntent(){ const id=this.selectedFactId(); return id&&this.current ? this.current.intents.find(i=>i.to===id) || null : null; },
      selectedIntentId(){ return this.selectedNode?.type==="intent" ? this.selectedNode.id : null; },
      selectedIntentRecord(){ const id=this.selectedIntentId(); return id&&this.current ? this.current.intents.find(i=>i.id===id) || null : null; },
      selectedAgentRecord(){ const id=this.selectedNode?.type==="agent" ? this.selectedNode.id : null; return id&&this.current ? this.current.agents.find(a=>a.name===id) || null : null; },
      selectedSpecialId(){ return this.selectedNode?.type==="special" ? this.selectedNode.id : null; },
      selectedSpecialLabel(){ return this.selectedSpecialId()==="flag" ? "Flag Captured" : this.selectedSpecialId()==="wp" ? "Writeup" : "Stage"; },
      agentReports(name){ return this.current ? this.current.reports.filter(r=>r.member===name) : []; },
      intentStatusClass(i){ if(i.to) return "text-teal-600"; return i.worker ? "text-amber-600" : "text-slate-400"; },
      intentStatusLabel(i){ if(i.to) return "Concluded"; return i.worker ? "In Progress" : "Unclaimed"; },
      nodeThoughts(){
        const node=this.selectedNode; if(!node) return [];
        const entries=[...this.llmEntries,...this.logEntries];
        if(node.type==="agent") return entries.filter(e=>e.member===node.id || e.worker===node.id).slice(-12).reverse();
        if(node.type==="intent"){
          const intent=this.selectedIntentRecord();
          const worker=intent?.worker;
          return entries.filter(e=>e.intent===node.id || e.intent_id===node.id || (worker && (e.member===worker || e.worker===worker))).slice(-12).reverse();
        }
        if(node.type==="fact"){
          const intent=this.selectedFactProducingIntent();
          const worker=intent?.worker;
          return entries.filter(e=>e.fact===node.id || e.fact_id===node.id || (intent && (e.intent===intent.id || e.intent_id===intent.id)) || (worker && (e.member===worker || e.worker===worker))).slice(-12).reverse();
        }
        return [];
      },
      timelineEvents(){
        if(!this.current) return [];
        const events=[]; let order=0;
        const origin=this.getFactRecord("origin"), goal=this.getFactRecord("goal");
        events.push({id:"created-"+this.current.project.id,type:"project_created",timestamp:this.current.project.created_at,actor:"system",title:this.current.project.title,meta:[origin?.description, goal ? "goal: "+goal.description : null].filter(Boolean),targetType:"fact",targetId:"origin",order:order++});
        for(const h of this.current.hints){ events.push({id:"hint-"+h.id,type:"hint_added",timestamp:h.created_at,actor:h.creator,title:h.content,meta:[],targetType:"hints",targetId:h.id,order:order++}); }
        for(const i of this.current.intents){
          events.push({id:"intent-"+i.id,type:"intent_declared",timestamp:i.created_at,actor:i.creator,title:i.description,meta:[i.id,"from "+i.from.join(", ")],targetType:"intent",targetId:i.id,order:order++});
          if(i.concluded_at&&i.to){ const f=this.getFactRecord(i.to); events.push({id:"done-"+i.id,type:i.to==="goal"?"project_completed":"intent_concluded",timestamp:i.concluded_at,actor:i.worker||i.creator,title:f?.description||i.description,meta:[i.id,"produced "+i.to],targetType:"fact",targetId:i.to,order:order++}); }
        }
        for(const r of this.current.reports){ events.push({id:"report-"+r.id,type:"report",timestamp:r.created_at,actor:r.member,title:r.progress,meta:[r.difficulty,...(r.directions||[])],targetType:"agent",targetId:r.member,order:order++}); }
        return events.sort((a,b)=>(a.timestamp||"").localeCompare(b.timestamp||"")||a.order-b.order).map((e,i,a)=>({...e,isLast:i===a.length-1}));
      },
      timelineEventBadge(e){ return {project_created:"Project",hint_added:"Hint",intent_declared:"Intent",intent_concluded:"Conclude",project_completed:"Complete",report:"Report"}[e.type]||"Event"; },
      timelineEventBadgeClass(e){ return {project_created:"bg-slate-100 text-slate-600",hint_added:"bg-amber-50 text-amber-700",intent_declared:"bg-violet-50 text-violet-700",intent_concluded:"bg-teal-50 text-teal-700",project_completed:"bg-rose-50 text-rose-700",report:"bg-sky-50 text-sky-700"}[e.type]||"bg-slate-100 text-slate-600"; },
      timelineEventDotClass(e){ return {project_created:"bg-slate-400",hint_added:"bg-amber-400",intent_declared:"bg-violet-400",intent_concluded:"bg-teal-400",project_completed:"bg-rose-400",report:"bg-sky-400"}[e.type]||"bg-slate-300"; },
      openTimelineEntry(e){ if(e.targetType==="fact")this.selectFact(e.targetId); if(e.targetType==="intent")this.selectIntent(e.targetId); if(e.targetType==="agent")this.selectAgent(e.targetId); if(e.targetType!=="hints")this.sideTab="detail"; },
  };
}
