/* 可平移、缩放的气泡画布。位置只影响展示；连线在用户确认后才保存。 */
const clamp=(value,low,high)=>Math.max(low,Math.min(high,value));
const node=(tag,className,text)=>{
  const value=document.createElement(tag);if(className)value.className=className;
  if(text!==undefined)value.textContent=String(text);return value;
};
const svg=(tag,attributes={},text)=>{
  const value=document.createElementNS('http://www.w3.org/2000/svg',tag);
  Object.entries(attributes).forEach(([key,item])=>value.setAttribute(key,item));
  if(text!==undefined)value.textContent=String(text);return value;
};

import {bubbleDiameter, initialBubblePositions, connectionAttraction, wireGeometry, graphBounds, placeEdgeLabels} from './kb_graph_geometry.js?v=20261130';
import {GraphMinimap} from './kb_graph_minimap.js?v=20261130';

export class BubbleCanvas {
  constructor({host,onConnect,onEdit,onSelect,onInspect,onClearPath,onClearSearch}) {
    this.host=host;this.world=document.getElementById('klWorld');this.edges=document.getElementById('klEdges');
    this.bubbles=document.getElementById('klBubbles');this.chips=document.getElementById('klClusterChips');
    this.wireControls=document.getElementById('klWireControls');this.toolbars=new Map();this.selectedEdge=null;this.hoveredEdge=null;this.edgeHideTimer=null;
    this.status=document.getElementById('klConnectStatus');this.selection=document.getElementById('klSelection');
    this.onConnect=onConnect;this.onEdit=onEdit;this.onSelect=onSelect;this.onInspect=onInspect;this.onClearPath=onClearPath;this.onClearSearch=onClearSearch;this.nodes=[];this.links=[];this.components=[];
    this.positions=new Map();this.displayPositions=new Map();this.elements=new Map();this.edgeElements=new Map();this.map=new Map();this.sizes=new Map();
    this.glides=new Map();this.reactions=new Map();this.degree=new Map();this.motionClock=0;this.motionFrame=null;this.lastMotion=null;this.lastConnection=null;
    this.motionPreference=matchMedia('(prefers-reduced-motion: reduce)');this.reduced=this.motionPreference.matches;
    this.motionPreference.addEventListener('change',()=>{this.reduced=this.motionPreference.matches;if(this.reduced){this.glides.clear();this.reactions.clear();}this.draw();this.startMotion();});
    this.camera={x:0,y:0,zoom:1};this.fitted=false;this.visible=false;this.selected=null;
    this.pathIDs=new Set();this.searchText='';this.queryEdges=null;this.kindFocus=null;this.pinnedNode=null;this.hoverNode=null;this.touches=new Map();
    this.legend=document.getElementById('klLegend');this.miniPanel=document.getElementById('klMinimapPanel');
    this.miniToggle=document.getElementById('klMapToggle');
    const wide=matchMedia('(min-width: 821px)');this.miniOn=wide.matches;
    wide.addEventListener('change',()=>{if(!this.miniChosen){this.miniOn=wide.matches;this.syncMinimap();}});
    this.minimap=new GraphMinimap(document.getElementById('klMinimap'),(x,y)=>{
      this.camera.x=this.host.clientWidth/2-x*this.camera.zoom;this.camera.y=this.host.clientHeight/2-y*this.camera.zoom;this.applyCamera();
    });
    this.miniToggle.addEventListener('click',()=>{this.miniChosen=true;this.miniOn=!this.miniOn;this.syncMinimap();});
    this.labelMeasure=document.createElement('canvas').getContext('2d');this.labelsFrame=0;
    this.gesture=null;this.activeSource=null;this.draft=null;this.target=null;this.frame=null;this.panFrame=null;this.suppressClick=0;
    this.host.addEventListener('pointerdown',event=>this.pointerDown(event));
    this.host.addEventListener('pointermove',event=>this.pointerMove(event));
    this.host.addEventListener('pointerup',event=>this.pointerUp(event));
    this.host.addEventListener('pointercancel',event=>{this.touches.delete(event.pointerId);this.pinch=null;this.suppressTouch=this.touches.size>0;this.cancelGesture();});
    this.host.addEventListener('lostpointercapture',event=>{if(this.gesture?.pointer===event.pointerId)this.cancelGesture();});
    // 触屏抬起后会补发兼容 click；弹窗出现时不能让这次 click 穿透到取消/保存按钮。
    document.addEventListener('pointerdown',()=>{this.ignoreClickUntil=0;},true);
    document.addEventListener('click',event=>{if(event.detail>0&&performance.now()<(this.ignoreClickUntil||0)){
      event.preventDefault();event.stopImmediatePropagation();this.ignoreClickUntil=0;
    }},true);
    this.host.addEventListener('click',event=>{
      if(event.detail!==0&&performance.now()<this.suppressClick)return;
      const port=event.target.closest('[data-kb-port]');
      if(port){this.choosePort(port.dataset.kbPort);return;}
      const body=event.target.closest('[data-kb-body]');if(body)this.select(body.dataset.kbBody,true);
    });
    this.host.addEventListener('keydown',event=>{
      if(event.key==='Escape'){this.clearSpotlight();this.cancelGesture();event.preventDefault();}
      if(event.target===this.host && ['ArrowUp','ArrowDown','ArrowLeft','ArrowRight'].includes(event.key)) {
        event.preventDefault();this.camera.x+=event.key==='ArrowLeft' ? 40 : event.key==='ArrowRight' ? -40 : 0;
        this.camera.y+=event.key==='ArrowUp' ? 40 : event.key==='ArrowDown' ? -40 : 0;this.applyCamera();
      }
    });
    this.host.addEventListener('wheel',event=>{
      if(this.gesture)return;event.preventDefault();
      if(event.ctrlKey||event.metaKey)this.zoomBy(Math.exp(-event.deltaY*.008),{x:event.clientX,y:event.clientY});
      else {const unit=event.deltaMode===1 ? 16 : event.deltaMode===2 ? this.host.clientHeight : 1;
        this.camera.x-=event.deltaX*unit;this.camera.y-=event.deltaY*unit;this.applyCamera();}
    },{passive:false});
    this.observer=new ResizeObserver(()=>{
      const width=this.host.clientWidth,height=this.host.clientHeight;
      if(!width||!height||!this.visible||this.gesture||(width===this.lastWidth&&height===this.lastHeight))return;
      this.lastWidth=width;this.lastHeight=height;this.fit(this.focusSlugs);
    });this.observer.observe(this.host);
    window.addEventListener('blur',()=>{this.touches.clear();this.pinch=null;this.suppressTouch=false;this.cancelGesture();});
    this.intersection=new IntersectionObserver(entries=>{this.onScreen=entries[0].isIntersecting;if(this.onScreen)this.startMotion();else this.stopMotion();});this.intersection.observe(this.host);
    document.addEventListener('visibilitychange',()=>{if(document.hidden)this.stopMotion();else this.startMotion();});
    document.addEventListener('fos:languagechange',()=>{this.localizeDescriptions();this.renderLegend();this.scheduleLabels();});
    window.addEventListener('pagehide',()=>{this.cancelGesture();this.stopMotion();this.observer.disconnect();this.intersection.disconnect();});
  }

  setData(nodes,links,components) {
    if(nodes===this.nodes && links===this.links)return;
    const hadData=this.nodes.length>0,previous=new Set(this.links.map(link=>[link.left,link.right].sort().join('\0'))),preferred=this.lastConnection?.source;
    this.cancelGesture();this.nodes=nodes;this.links=links;this.components=components;
    this.map=new Map(nodes.map(item=>[item.slug,item]));
    this.connectable=nodes.filter(item=>item.can_edit).length>1;
    if(nodes.length>64)this.stopMotion();
    const oldSizes=this.sizes;this.sizes=new Map(nodes.map(item=>[item.slug,bubbleDiameter(item)]));
    for(const [slug,size] of this.sizes)if(oldSizes.has(slug)&&this.positions.has(slug)){
      const difference=(oldSizes.get(slug)-size)/2,p=this.positions.get(slug);this.positions.set(slug,{x:p.x+difference,y:p.y+difference});
      const glide=this.glides.get(slug);if(glide){glide.from.x+=difference;glide.from.y+=difference;}
    }
    const newNodes=nodes.filter(item=>!this.positions.has(item.slug));
    if(!this.positions.size){this.positions=initialBubblePositions(nodes,components,links);this.portraitLayout=null;}
    else {
      const bottom=Math.max(0,...[...this.positions].filter(([slug])=>this.sizes.has(slug)).map(([slug,p])=>p.y+this.sizes.get(slug)))+80;
      newNodes.forEach((item,index)=>this.positions.set(item.slug,{x:60+index%4*310,y:bottom+Math.floor(index/4)*310}));
    }
    for(const slug of this.positions.keys())if(!this.map.has(slug)){this.positions.delete(slug);this.glides.delete(slug);this.reactions.delete(slug);}
    this.degree=new Map();for(const link of links)for(const slug of [link.left,link.right])this.degree.set(slug,(this.degree.get(slug)||0)+1);
    this.adjacent=new Map(nodes.map(item=>[item.slug,new Set()]));
    for(const {left,right} of links){this.adjacent.get(left)?.add(right);this.adjacent.get(right)?.add(left);}
    if(!hadData||!nodes.length){this.fitted=false;this.focusSlugs=undefined;}
    if(!this.map.has(this.selected))this.selected=null;
    if(!this.map.has(this.pinnedNode))this.pinnedNode=null;
    this.hoverNode=null;
    const newLinks=hadData ? links.filter(link=>!previous.has([link.left,link.right].sort().join('\0'))) : [];
    const settling=new Set();
    for(const link of newLinks) {
      const plan=connectionAttraction(this.positions,links,link,preferred,this.sizes);if(!plan)continue;
      const from={...this.positions.get(plan.lighter)},hub=this.positions.get(plan.heavier);
      this.positions.set(plan.lighter,plan.target);settling.add(plan.lighter);settling.add(plan.heavier);
      if(!this.reduced&&nodes.length<=64) {
        this.glides.set(plan.lighter,{from,start:this.motionClock,duration:clamp(1050+Math.hypot(plan.target.x-from.x,plan.target.y-from.y)*.45,1100,1700)});
        const dx=from.x-hub.x,dy=from.y-hub.y,length=Math.hypot(dx,dy)||1;
        this.reactions.set(plan.heavier,{x:dx/length*5,y:dy/length*5,start:this.motionClock,duration:1250});
      }
    }
    this.bubbles.replaceChildren();this.elements.clear();
    for(const item of nodes) {
      const size=this.sizes.get(item.slug),bubble=node('div',`kl-bubble ${item.category==='business' ? 'business' : ''}${size>185 ? ' is-large' : ''}`);
      bubble.dataset.kbNode=item.slug;
      bubble.style.width=size+'px';bubble.style.height=size+'px';
      if(settling.has(item.slug)){bubble.classList.add('is-settling');setTimeout(()=>bubble.classList.remove('is-settling'),1800);}
      const body=node('button','kl-bubble-body');body.type='button';body.dataset.kbBody=item.slug;
      body.setAttribute('aria-pressed','false');
      const icon=svg('svg',{viewBox:'0 0 24 24','aria-hidden':'true'});
      icon.append(svg('path',{d:item.category==='business' ? 'M4 4h16v16H4zM4 9h16M4 14h16M10 4v16' : 'M4 5c3-1 5-1 8 1 3-2 5-2 8-1v14c-3-1-5-1-8 1-3-2-5-2-8-1zM12 6v14'}));
      const name=node('span','kl-bubble-name',item.name);name.translate=false;
      body.append(icon,name,node('span','kl-bubble-count'));
      const hover = () => {if(!this.gesture){this.hoverNode=item.slug;this.emphasize();}};
      body.addEventListener('pointerenter',event=>{if(event.pointerType==='mouse')hover();});
      body.addEventListener('pointerleave',()=>{if(this.hoverNode===item.slug){this.hoverNode=null;this.emphasize();}});
      body.addEventListener('focus',()=>{if(body.matches(':focus-visible'))hover();});
      body.addEventListener('blur',()=>{if(this.hoverNode===item.slug){this.hoverNode=null;this.emphasize();}});
      const port=node('button','kl-port');port.type='button';port.dataset.kbPort=item.slug;
      port.style.left=(size+8)+'px';port.style.top=(size/2)+'px';
      port.setAttribute('aria-label',`连接「${item.name}」到另一知识库`);port.title='拖动圆点连线，也可依次点击两个圆点';
      port.append(node('span','','＋'));bubble.append(body);
      if(item.can_edit&&this.connectable)bubble.append(port);
      this.bubbles.append(bubble);this.elements.set(item.slug,bubble);
    }
    this.edges.replaceChildren();this.edgeElements.clear();this.wireControls.replaceChildren();this.toolbars.clear();this.selectedEdge=null;this.hoveredEdge=null;
    const defs=svg('defs');
    for(const [kind,type] of Object.entries(this.types)){
      if(!type.directed)continue;
      const arrow=svg('marker',{id:'klArrow-'+kind,viewBox:'0 0 10 10',refX:9,refY:5,
        markerUnits:'userSpaceOnUse',markerWidth:clamp(10/this.camera.zoom,5,40),markerHeight:clamp(10/this.camera.zoom,5,40),orient:'auto','data-kind':kind});
      arrow.append(svg('path',{class:'kl-arrow',d:'M0 1L9 5L0 9L2.5 5z'}));defs.append(arrow);
    }
    this.edges.append(defs);
    for(const link of links) {
      if(!this.map.has(link.left)||!this.map.has(link.right))continue;
      const type=this.types[link.kind];
      const group=svg('g',{class:`kl-edge${newLinks.includes(link) ? ' is-new' : ''}`,tabindex:'0',role:'button','data-edge':link.id,'data-kind':link.kind});
      if(newLinks.includes(link))setTimeout(()=>group.classList.remove('is-new'),1800);
      const line=svg('path',{class:'kl-edge-line','vector-effect':'non-scaling-stroke'}),hit=svg('path',{class:'kl-edge-hit','vector-effect':'non-scaling-stroke'});
      const glow=svg('path',{class:'kl-edge-glow','vector-effect':'non-scaling-stroke'});
      if(type.directed)line.setAttribute('marker-end','url(#klArrow-'+link.kind+')');
      group.append(svg('title',{'data-i18n-ignore':''}),glow,line,hit);
      const caption=svg('g',{class:'kl-edge-label','aria-hidden':'true',hidden:''});
      const badge=svg('rect',{y:-9.5,height:19,rx:7});
      const text=svg('text',{'text-anchor':'middle',y:3.5},type.label);
      caption.append(badge,text);group.append(caption);
      const toolbar=node('div','kl-wire-toolbar');toolbar.hidden=true;toolbar.dataset.wireToolbar=link.id;toolbar.setAttribute('role','group');
      const edit=node('button','kl-wire-edit');edit.type='button';edit.dataset.linkEdit=link.id;edit.title='编辑关联备注';
      const pen=svg('svg',{viewBox:'0 0 20 20','aria-hidden':'true'});pen.append(svg('path',{d:'M12.5 3.5l4 4M4 12l9-9 4 4-9 9-5 1z'}));edit.append(pen);
      const remove=node('button','kl-wire-delete');remove.type='button';remove.dataset.linkDelete=link.id;remove.title='删除这条关联';
      const trash=svg('svg',{viewBox:'0 0 20 20','aria-hidden':'true'});trash.append(svg('path',{d:'M3.5 5h13M7 5V3h6v2M5 5l1 12h8l1-12M8 8v6M12 8v6'}));remove.append(trash);
      if(link.can_edit){toolbar.append(edit,remove);this.wireControls.append(toolbar);this.toolbars.set(link.id,toolbar);}
      const inspect=()=>{this.selectEdge(link.id);this.onInspect(link.id);};
      group.addEventListener('click',event=>{event.stopPropagation();inspect();});
      if(link.can_edit)group.addEventListener('dblclick',event=>{event.stopPropagation();this.onEdit(link.id);});
      group.addEventListener('pointerenter',()=>this.showEdgeTools(link.id));group.addEventListener('pointerleave',()=>this.deferHideEdgeTools());
      group.addEventListener('keydown',event=>{if(event.key==='Enter'||event.key===' '){event.preventDefault();event.stopPropagation();inspect();if(link.can_edit)edit.focus({preventScroll:true});}});
      toolbar.addEventListener('pointerenter',()=>this.showEdgeTools(link.id));toolbar.addEventListener('pointerleave',()=>this.deferHideEdgeTools());
      toolbar.addEventListener('focusin',()=>this.selectEdge(link.id));
      this.edges.append(group);this.edgeElements.set(link.id,{line,hit,glow,caption,badge,text,group,link});
    }
    this.preview=svg('path',{class:'kl-draft-wire','vector-effect':'non-scaling-stroke',hidden:'true'});this.edges.append(this.preview);
    this.chips.replaceChildren();
    const all=node('button','is-active','全部');all.type='button';all.setAttribute('aria-pressed','true');all.addEventListener('click',()=>this.focusGroup(all));this.chips.append(all);
    this.defaultFocus=nodes[0]?.slug;
    const groups=components.filter(group=>group.length>1).sort((a,b)=>b.length-a.length);
    groups.forEach((group,index)=>{
      const hub=group.reduce((best,slug)=>this.degree.get(slug)>this.degree.get(best) ? slug : best);
      if(index===0)this.defaultFocus=hub;
      const chip=node('button','',this.map.get(hub).name+' · '+group.length);chip.type='button';chip.setAttribute('aria-pressed','false');chip.translate=false;
      chip.title=group.slice(0,8).map(slug=>this.map.get(slug).name).join(' · ');
      chip.addEventListener('click',()=>this.focusGroup(chip,group));this.chips.append(chip);
    });
    const singles=components.filter(group=>group.length===1).flat();
    if(singles.length){const chip=node('button','',`未关联 · ${singles.length}`);chip.type='button';chip.setAttribute('aria-pressed','false');chip.addEventListener('click',()=>this.focusGroup(chip,singles));this.chips.append(chip);}
    this.localizeDescriptions();this.minimap.setData(nodes,links);this.renderLegend();this.syncMinimap();this.emphasize();
    document.getElementById('klMapEmpty').hidden=nodes.length>0;
    for(const id of ['klZoomIn','klZoomOut','klFit','klArrange','klMapToggle'])document.getElementById(id).disabled=!nodes.length;
    this.draw();this.startMotion();this.selection.hidden=true;
    if(!this.fitted && this.visible)requestAnimationFrame(()=>{if(!this.fitted)this.fit();});
  }

  setVisible(value) {this.visible=value;if(!value){this.cancelGesture();this.stopMotion();}else {this.startMotion();requestAnimationFrame(()=>{if(!this.fitted)this.fit();});}}
  focusGroup(chip,slugs) {
    this.onClearSearch();this.clearSpotlight();
    for(const button of this.chips.children){button.classList.toggle('is-active',button===chip);button.setAttribute('aria-pressed',String(button===chip));}
    this.fit(slugs);
  }
  arrange() {this.glides.clear();this.reactions.clear();this.positions=initialBubblePositions(this.nodes,this.components,this.links);this.portraitLayout=null;this.draw();this.focusGroup(this.chips.firstElementChild);}
  fit(slugs) {
    if(!this.visible || !this.host.clientWidth || !this.positions.size)return;
    this.focusSlugs=slugs;
    const w=this.host.clientWidth,h=this.host.clientHeight;
    const availableW=Math.max(60,w-(w<500?34:58)),availableH=Math.max(80,h-(w<500?105:126));
    let all=graphBounds(this.positions,this.sizes);
    const portrait=availableH>availableW;
    if(portrait!==this.portraitLayout){
      this.portraitLayout=portrait;
      const current=Math.min(availableW/all.width,availableH/all.height),rotated=Math.min(availableW/all.height,availableH/all.width);
      if(rotated>current*1.12){
        this.glides.clear();this.reactions.clear();
        for(const p of this.positions.values())[p.x,p.y]=[p.y,p.x];
        all=graphBounds(this.positions,this.sizes);this.draw();
      }
    }
    const bounds=slugs?graphBounds(this.positions,this.sizes,slugs):all;if(!bounds)return;
    this.minZoom=Math.min(.15,availableW/all.width,availableH/all.height);
    const zoom=clamp(Math.min(availableW/bounds.width,availableH/bounds.height),this.minZoom,1.25);
    this.camera={zoom,x:w/2-(bounds.x+bounds.width/2)*zoom,y:(h-12)/2-(bounds.y+bounds.height/2)*zoom};
    this.fitted=true;this.applyCamera();
  }
  zoomBy(factor,anchor) {
    const rect=this.host.getBoundingClientRect(),x=anchor ? anchor.x-rect.left : rect.width/2,y=anchor ? anchor.y-rect.top : rect.height/2;
    const old=this.camera.zoom,next=clamp(old*factor,this.minZoom||.15,2.5);
    this.camera.x=x-(x-this.camera.x)/old*next;this.camera.y=y-(y-this.camera.y)/old*next;this.camera.zoom=next;this.applyCamera();
  }
  applyCamera() {
    const {x,y,zoom}=this.camera;this.world.style.transform=`translate(${x}px,${y}px) scale(${zoom})`;
    if(zoom!==this.styledZoom){
      this.styledZoom=zoom;
      this.world.style.setProperty('--kl-stroke-scale',clamp(1/zoom,.45,4));
      const size=clamp(10/zoom,5,40);
      for(const arrow of this.edges.querySelectorAll('marker')){arrow.setAttribute('markerWidth',size);arrow.setAttribute('markerHeight',size);}
      this.positionEdgeTools(this.selectedEdge);
      if(this.hoveredEdge!==this.selectedEdge)this.positionEdgeTools(this.hoveredEdge);
    }
    this.world.style.setProperty('--kl-port-scale',1/zoom);
    this.world.style.setProperty('--kl-label-scale',clamp(.85/zoom,1,3.4));
    this.world.classList.toggle('is-compact',zoom<.52);
    document.getElementById('klZoomLevel').textContent=Math.round(zoom*100)+'%';
    this.minimap.setCamera(this.camera,this.host.clientWidth,this.host.clientHeight);this.scheduleLabels();
  }
  point(x,y) {const rect=this.host.getBoundingClientRect();return {x:(x-rect.left-this.camera.x)/this.camera.zoom,y:(y-rect.top-this.camera.y)/this.camera.zoom};}
  portPoint(slug) {const p=this.displayPositions.get(slug)||this.positions.get(slug),size=this.sizes.get(slug)||136;return p ? {x:p.x+size+8,y:p.y+size/2} : null;}
  moveBubble(slug,p) {
    const position={x:Math.max(25,p.x),y:Math.max(25,p.y)};this.positions.set(slug,position);
  }
  scheduleDraw() {if(!this.frame)this.frame=requestAnimationFrame(()=>{this.frame=null;this.draw();});}
  draw() {
    this.displayPositions.clear();
    for(const [slug,p] of this.positions) {
      const glide=this.glides.get(slug),reaction=this.reactions.get(slug);let x=p.x,y=p.y;
      if(glide){const progress=clamp((this.motionClock-glide.start)/glide.duration,0,1),t=progress-1,ease=1+1.65*t*t*t+.65*t*t;
        x=glide.from.x+(p.x-glide.from.x)*ease;y=glide.from.y+(p.y-glide.from.y)*ease;if(progress===1)this.glides.delete(slug);}
      if(reaction){const progress=clamp((this.motionClock-reaction.start)/reaction.duration,0,1),amount=Math.sin(progress*Math.PI)*(1-progress);
        x+=reaction.x*amount;y+=reaction.y*amount;if(progress===1)this.reactions.delete(slug);}
      const position={x,y};this.displayPositions.set(slug,position);
      const bubble=this.elements.get(slug);if(bubble)bubble.style.transform=`translate(${position.x.toFixed(2)}px,${position.y.toFixed(2)}px)`;
    }
    const bounds=graphBounds(this.displayPositions,this.sizes);
    const width=bounds?bounds.x+bounds.width+70:0,height=bounds?bounds.y+bounds.height+70:0;
    this.world.style.width=width+'px';this.world.style.height=height+'px';this.edges.setAttribute('width',width);this.edges.setAttribute('height',height);
    const obstacles=this.nodes.length<=64?[...this.displayPositions].map(([slug,p])=>({...p,slug,size:this.sizes.get(slug)})):[];
    this.links.forEach((link,index)=>{
      const a=this.displayPositions.get(link.left),b=this.displayPositions.get(link.right),edge=this.edgeElements.get(link.id);
      if(!a||!b||!edge)return;
      edge.curve=wireGeometry({...a,size:this.sizes.get(link.left)},{...b,size:this.sizes.get(link.right)},
        index,obstacles.filter(point=>point.slug!==link.left&&point.slug!==link.right));
      for(const path of [edge.line,edge.hit,edge.glow])path.setAttribute('d',edge.curve.d);
      this.positionEdgeTools(link.id);
    });
    if(this.miniOn){this.minimap.update(this.displayPositions,this.sizes,bounds);this.minimap.setCamera(this.camera,this.host.clientWidth,this.host.clientHeight);}
    this.scheduleLabels();
    if(!this.preview)return;
    const start=this.draft && this.portPoint(this.draft.source),end=this.draft && (this.draft.target ? this.portPoint(this.draft.target) : this.draft.point);
    this.preview.toggleAttribute('hidden',!start||!end);
    if(start&&end){const bend=Math.max(70,Math.abs(end.x-start.x)*.28);this.preview.setAttribute('d',`M${start.x},${start.y} C${start.x+bend},${start.y-75} ${end.x+bend},${end.y-75} ${end.x},${end.y}`);}
  }

  syncMinimap() {
    this.miniPanel.hidden=!this.nodes.length||!this.miniOn;
    this.miniToggle.setAttribute('aria-pressed',String(!this.miniPanel.hidden));
    if(this.miniOn&&this.nodes.length&&this.displayPositions.size===this.nodes.length){
      const bounds=graphBounds(this.positions,this.sizes);
      this.minimap.update(this.positions,this.sizes,bounds);
      this.minimap.setCamera(this.camera,this.host.clientWidth,this.host.clientHeight);
    }
  }
  scheduleLabels() {
    if(!this.labelsFrame)this.labelsFrame=requestAnimationFrame(()=>{this.labelsFrame=0;this.drawLabels();});
  }
  drawLabels() {
    const {zoom,x,y}=this.camera,viewport={width:this.host.clientWidth,height:this.host.clientHeight};
    if(!viewport.width)return;
    const project=p=>({x:x+p.x*zoom,y:y+p.y*zoom});
    const obstacles=[];
    for(const [slug,p] of this.displayPositions){
      const w=this.sizes.get(slug)*zoom,screen=project(p);
      if(screen.x+w>=0&&screen.y+w>=0&&screen.x<=viewport.width&&screen.y<=viewport.height)obstacles.push({...screen,w,h:w});
    }
    const candidates=[];
    this.labelMeasure.font='550 11px '+getComputedStyle(this.host).fontFamily;
    for(const [id,edge] of this.edgeElements){
      edge.caption.setAttribute('hidden','');
      if(!edge.curve||edge.group.classList.contains('is-dimmed'))continue;
      const active=edge.group.classList.contains('is-bright'),chosen=id===this.selectedEdge||id===this.hoveredEdge;
      const detailZoom=this.links.length>10 ? .5 : .31;
      if(!active&&zoom<detailZoom&&this.links.length>2)continue;
      const label=globalThis.FOSI18n?.t?.(this.types[edge.link.kind].label)||this.types[edge.link.kind].label;
      const width=Math.ceil(this.labelMeasure.measureText(label).width)+15;
      edge.text.textContent=label;edge.badge.setAttribute('x',-width/2);edge.badge.setAttribute('width',width);
      candidates.push({id,width,priority:chosen?4:this.pathIDs.has(id)?3:active?2:1,
        points:[.5,.36,.64,.24,.76].map(t=>project(edge.curve.point(t)))});
    }
    for(const [id,p] of placeEdgeLabels(candidates,obstacles,viewport)){
      const label=this.edgeElements.get(id).caption;
      label.removeAttribute('hidden');label.setAttribute('transform',`translate(${(p.x-x)/zoom} ${(p.y-y)/zoom}) scale(${1/zoom})`);
    }
  }
  localizeDescriptions() {
    const t=source=>globalThis.FOSI18n?.t(source)||source;
    const formatter=new Intl.NumberFormat(globalThis.FOSI18n?.locale || 'zh-CN');
    for(const [slug,bubble] of this.elements){
      const item=this.map.get(slug),business=item.category==='business';
      const count=formatter.format(Math.max(0,Number(business ? item.record_count : item.document_count)||0));
      const volume=count+(business ? ' 条记录' : ' 份文档'),body=bubble.querySelector('.kl-bubble-body');
      bubble.querySelector('.kl-bubble-count').textContent=t(volume);
      body.title=item.name+' · '+t(volume);
      body.setAttribute('aria-label',t(`选择知识库：${item.name}，${volume}`));
    }
    for(const [id,{link,group}] of this.edgeElements){
      const names=[this.map.get(link.left).name,t(this.types[link.kind].label),this.map.get(link.right).name].join(' ');
      group.setAttribute('aria-label',names);
      group.querySelector('title').textContent=[names,link.summary].filter(Boolean).join('\n');
      const toolbar=this.toolbars.get(id);
      if(toolbar){
        toolbar.setAttribute('aria-label',t(`${names} 的关联操作`));
        toolbar.querySelector('.kl-wire-edit').setAttribute('aria-label',t(`编辑「${names}」的关联备注`));
        toolbar.querySelector('.kl-wire-delete').setAttribute('aria-label',t(`删除「${names}」的关联`));
      }
    }
  }
  renderLegend() {
    if(!this.types)return;
    const kinds=new Set(this.links.map(link=>link.kind));
    if(!kinds.has(this.kindFocus))this.kindFocus=null;
    this.legend.replaceChildren();
    for(const [kind,type] of Object.entries(this.types)){
      if(!kinds.has(kind))continue;
      const control=node('button');control.type='button';control.dataset.kind=kind;
      control.setAttribute('aria-pressed',String(kind===this.kindFocus));control.title=type.label;
      const key=svg('svg',{viewBox:'0 0 24 9','aria-hidden':'true'});
      key.append(svg('line',{x1:1,x2:type.directed?18:23,y1:4.5,y2:4.5}));
      if(type.directed)key.append(svg('path',{d:'M16 1l7 3.5-7 3.5z',fill:'currentColor'}));
      control.append(key,node('span','',type.label));
      control.addEventListener('click',()=>{
        const next=this.kindFocus===kind?null:kind;
        this.onClearSearch();this.clearSpotlight();this.kindFocus=next;this.emphasize();
      });
      this.legend.append(control);
    }
  }
  clearSpotlight() {
    this.pinnedNode=null;this.hoverNode=null;this.kindFocus=null;this.pathIDs.clear();this.onClearPath();this.selectEdge(null);
  }
  emphasize() {
    const id=this.hoveredEdge??this.selectedEdge;
    const specific=id!=null?this.edgeElements.get(id)?.link:null;
    const focus=this.hoverNode||(!this.pathIDs.size?this.pinnedNode:null);
    const hasLens=Boolean(specific||focus||this.pathIDs.size||this.kindFocus);
    const lit=new Set(focus?[focus]:[]);
    for(const [key,edge] of this.edgeElements){
      const link=edge.link;
      const highlighted=specific?link.id===specific.id:focus?(link.left===focus||link.right===focus):
        this.pathIDs.size?this.pathIDs.has(key):Boolean(this.kindFocus&&link.kind===this.kindFocus);
      const found=!this.queryEdges||this.queryEdges.has(key);
      const bright=highlighted&&found,dimmed=!found||(hasLens&&!highlighted);
      edge.group.classList.toggle('is-bright',bright);edge.group.classList.toggle('is-dimmed',dimmed);
      edge.group.classList.toggle('is-path',this.pathIDs.has(key));
      if(bright){lit.add(link.left);lit.add(link.right);}
    }
    for(const [slug,bubble] of this.elements){
      bubble.classList.toggle('is-dimmed',hasLens&&!lit.has(slug));
      bubble.classList.toggle('is-neighbor',lit.has(slug)&&slug!==focus);
    }
    for(const control of this.legend.children)control.setAttribute('aria-pressed',String(control.dataset.kind===this.kindFocus));
    this.scheduleLabels();
  }
  startMotion() {
    if((!this.glides.size&&!this.reactions.size)||!this.nodes.length||this.nodes.length>64||this.motionFrame||!this.visible||this.onScreen===false||document.hidden||this.reduced||this.gesture||this.activeSource||this.draft?.target)return;
    this.lastMotion=null;
    const tick=now=>{
      this.motionFrame=null;
      if(!this.visible||this.onScreen===false||document.hidden||this.reduced||this.gesture||this.activeSource||this.draft?.target){this.lastMotion=null;return;}
      if(this.lastMotion!==null)this.motionClock+=Math.min(40,now-this.lastMotion);this.lastMotion=now;this.draw();if(this.glides.size||this.reactions.size)this.motionFrame=requestAnimationFrame(tick);
    };this.motionFrame=requestAnimationFrame(tick);
  }
  stopMotion() {if(this.motionFrame)cancelAnimationFrame(this.motionFrame);this.motionFrame=null;this.lastMotion=null;}

  positionEdgeTools(id) {
    const control=this.toolbars.get(id),curve=this.edgeElements.get(id)?.curve;
    if(!control||control.hidden||!curve)return;
    const middle=curve.point(.5);
    control.style.left=middle.x+'px';
    control.style.top=(middle.y-13/this.camera.zoom)+'px';
  }
  showEdgeTools(id) {
    clearTimeout(this.edgeHideTimer);this.hoveredEdge=id;
    for(const [key,toolbar] of this.toolbars)toolbar.hidden=key!==id&&key!==this.selectedEdge;
    this.positionEdgeTools(id);this.emphasize();
  }
  deferHideEdgeTools() {
    clearTimeout(this.edgeHideTimer);this.edgeHideTimer=setTimeout(()=>{
      this.hoveredEdge=null;for(const [id,toolbar] of this.toolbars)toolbar.hidden=id!==this.selectedEdge;this.emphasize();
    },180);
  }
  selectEdge(id) {
    const previous=this.selectedEdge;
    clearTimeout(this.edgeHideTimer);this.selectedEdge=id;this.hoveredEdge=null;
    if(id==null&&previous!=null)this.onInspect(null);
    for(const [key,toolbar] of this.toolbars)toolbar.hidden=key!==id;
    for(const [key,edge] of this.edgeElements)edge.group.classList.toggle('is-selected',key===id);
    this.positionEdgeTools(id);this.emphasize();
  }

  highlightPath(ids) {
    this.pathIDs=new Set(ids);if(ids.length){this.onClearSearch();this.pinnedNode=null;this.kindFocus=null;this.selectEdge(null);}this.emphasize();
  }

  select(slug,reveal=false,pin=true) {
    if(this.selectedEdge!=null)this.selectEdge(null);
    if(pin){this.onClearSearch();this.pinnedNode=slug;this.kindFocus=null;this.pathIDs.clear();this.onClearPath();}
    this.emphasize();
    if(this.selected)this.elements.get(this.selected)?.classList.remove('is-selected');this.selected=slug;
    const item=this.map.get(slug);if(!item)return;
    for(const [key,bubble] of this.elements)bubble.querySelector('[data-kb-body]').setAttribute('aria-pressed',String(key===slug));
    this.elements.get(slug)?.classList.add('is-selected');
    this.selection.replaceChildren();this.selection.hidden=false;
    const text=node('div');
    const type=node('span','kl-library-type'+(item.category==='business'?' business':''),item.category==='business'?'业务数据':'手册库');
    const title=node('h3','kl-library-title',item.name);title.translate=false;text.append(type,title);
    if(item.description){const description=node('p','',item.description);description.translate=false;text.append(description);}
    const metrics=node('div','kl-library-metrics');
    for(const [label,count] of [[item.category==='business'?'记录':'文档',item.category==='business'?item.record_count:item.document_count],['直接关联',this.adjacent.get(slug)?.size||0]]){
      const cell=node('div');cell.append(node('strong','',new Intl.NumberFormat(globalThis.FOSI18n?.locale||'zh-CN').format(count||0)),node('span','',label));metrics.append(cell);
    }
    text.append(metrics);
    const actions=node('div','kl-selection-actions'),open=node('a','btn sm outline','知识库主页');open.href=item.url;
    const connect=node('button','btn sm outline','连接…');connect.type='button';connect.dataset.kbConnect=slug;
    actions.append(open);if(item.tracker_url){const tracker=node('a','btn sm outline','查看追踪表');tracker.href=item.tracker_url;actions.append(tracker);}
    if(item.can_edit&&this.connectable)actions.append(connect);this.selection.append(text,actions);this.onSelect(slug,reveal);
  }
  relationTerms(link) {
    const {label,inverse}=this.types[link.kind],t=globalThis.FOSI18n?.t;
    return [label,inverse,t?.(label),t?.(inverse)].filter(Boolean).join(' ');
  }
  setQuery(query) {
    const text=query.trim().toLocaleLowerCase(),matches=new Set(),matchingEdges=new Set();
    const changed=text!==this.searchText;this.searchText=text;
    if(changed&&text)this.clearSpotlight();
    for(const item of this.nodes){
      if(!text||[item.name,item.description].join(' ').toLocaleLowerCase().includes(text))matches.add(item.slug);
    }
    const matchingLibraries=new Set(matches);
    if(text)for(const link of this.links){
      const matchesText=[link.summary,this.relationTerms(link)].join(' ').toLocaleLowerCase().includes(text);
      if(matchesText||matchingLibraries.has(link.left)||matchingLibraries.has(link.right)){
        matchingEdges.add(link.id);
        if(matchesText){matches.add(link.left);matches.add(link.right);}
      }
    }
    this.queryEdges=text?matchingEdges:null;
    for(const [slug,bubble] of this.elements){
      bubble.classList.toggle('is-muted',Boolean(text)&&!matches.has(slug));
      bubble.classList.toggle('is-match',Boolean(text)&&matches.has(slug));
    }
    this.emphasize();
    if(text&&matches.size)this.fit([...matches]);else if(!text&&changed)this.fit();
    return matches.size;
  }
  choosePort(slug) {
    if(this.activeSource && this.activeSource!==slug){this.complete(this.activeSource,slug);return;}
    if(this.activeSource===slug){this.clearDraft();return;}
    this.clearDraft();this.activeSource=slug;this.elements.get(slug)?.classList.add('is-source');
    const start=this.portPoint(slug);this.draft={source:slug,point:{x:start.x+100,y:start.y-40}};
    this.status.textContent=`已选择「${this.map.get(slug).name}」，拖动或点击另一个知识库的圆点完成连接。`;this.scheduleDraw();
  }
  complete(source,target) {
    if(source===target||!this.map.get(source)?.can_edit||!this.map.get(target)?.can_edit){this.clearDraft();return;}
    this.activeSource=null;this.gesture=null;this.stopAutoPan();this.setTarget(null);
    this.elements.get(source)?.classList.add('is-source');this.elements.get(target)?.classList.add('is-target');
    this.lastConnection={source,target};this.draft={source,target};this.draw();this.onConnect(source,target);
  }
  clearDraft() {
    this.activeSource=null;this.draft=null;this.setTarget(null);
    for(const bubble of this.elements.values())bubble.classList.remove('is-source','is-target');
    this.status.textContent='';this.scheduleDraw();
    this.lastConnection=null;this.startMotion();
  }
  setTarget(slug) {if(this.target)this.elements.get(this.target)?.classList.remove('is-target');this.target=slug;if(slug)this.elements.get(slug)?.classList.add('is-target');}
  hit(x,y,source) {
    for(const element of document.elementsFromPoint(x,y)) {
      const bubble=element.closest?.('[data-kb-node]');
      if(bubble&&this.host.contains(bubble)&&bubble.dataset.kbNode!==source&&this.map.get(bubble.dataset.kbNode)?.can_edit)return bubble.dataset.kbNode;
    }
    return null;
  }
  pointerDown(event) {
    if(event.pointerType==='touch'){
      this.touches.set(event.pointerId,{x:event.clientX,y:event.clientY});
      if(this.touches.size===2){
        const [a,b]=[...this.touches.values()];this.cancelGesture();this.hoverNode=null;
        this.pinch={zoom:this.camera.zoom,distance:Math.max(1,Math.hypot(b.x-a.x,b.y-a.y)),world:this.point((a.x+b.x)/2,(a.y+b.y)/2)};
        this.suppressTouch=true;for(const id of this.touches.keys()){try{this.host.setPointerCapture(id);}catch{}}
        event.preventDefault();return;
      }
      if(this.suppressTouch)return;
    }
    if(event.button!==0 || !event.isPrimary || this.gesture || event.target.closest('.kl-edge'))return;
    const port=event.target.closest('[data-kb-port]'),body=event.target.closest('[data-kb-body]');
    if(!port&&!body&&event.target.closest('button,a'))return;
    event.preventDefault();(port||body||this.host).focus({preventScroll:true});
    const world=this.point(event.clientX,event.clientY);
    this.gesture={kind:port ? 'connect' : body ? 'move' : 'pan',pointer:event.pointerId,slug:port?.dataset.kbPort||body?.dataset.kbBody,
      x:event.clientX,y:event.clientY,world,moved:false,camera:{...this.camera},position:body ? {...this.positions.get(body.dataset.kbBody)} : null};
    this.host.classList.add('is-gesturing');
    try{this.host.setPointerCapture(event.pointerId);}catch{}
  }
  pointerMove(event) {
    if(this.touches.has(event.pointerId))this.touches.set(event.pointerId,{x:event.clientX,y:event.clientY});
    if(this.pinch&&this.touches.size>=2){
      const [a,b]=[...this.touches.values()],rect=this.host.getBoundingClientRect();
      const zoom=clamp(this.pinch.zoom*Math.hypot(b.x-a.x,b.y-a.y)/this.pinch.distance,this.minZoom||.15,2.5);
      this.camera={zoom,x:(a.x+b.x)/2-rect.left-this.pinch.world.x*zoom,y:(a.y+b.y)/2-rect.top-this.pinch.world.y*zoom};
      this.applyCamera();return;
    }
    if(this.suppressTouch)return;
    const gesture=this.gesture;
    if(!gesture) {
      if(this.activeSource){const target=this.hit(event.clientX,event.clientY,this.activeSource);this.setTarget(target);
        this.draft={source:this.activeSource,target,point:this.point(event.clientX,event.clientY)};this.scheduleDraw();}
      return;
    }
    if(event.pointerId!==gesture.pointer)return;
    gesture.last={x:event.clientX,y:event.clientY};
    if(!gesture.moved&&Math.hypot(event.clientX-gesture.x,event.clientY-gesture.y)>5) {
      gesture.moved=true;
      if(gesture.kind==='connect'){this.clearDraft();this.elements.get(gesture.slug)?.classList.add('is-source');this.host.classList.add('is-connecting');}
      if(gesture.kind==='move')this.elements.get(gesture.slug)?.classList.add('is-dragging');
      if(gesture.kind==='move'){
        const current=this.displayPositions.get(gesture.slug);
        if(current){gesture.position={...current};this.positions.set(gesture.slug,gesture.position);}
        this.glides.delete(gesture.slug);this.reactions.delete(gesture.slug);
      }
    }
    if(!gesture.moved)return;
    if(gesture.kind==='connect') {
      const target=this.hit(event.clientX,event.clientY,gesture.slug);this.setTarget(target);
      this.draft={source:gesture.slug,target,point:this.point(event.clientX,event.clientY)};this.scheduleDraw();this.startAutoPan();
    } else if(gesture.kind==='move') {
      const p=this.point(event.clientX,event.clientY);this.moveBubble(gesture.slug,{x:gesture.position.x+p.x-gesture.world.x,y:gesture.position.y+p.y-gesture.world.y});this.draw();
    } else {this.camera.x=gesture.camera.x+event.clientX-gesture.x;this.camera.y=gesture.camera.y+event.clientY-gesture.y;this.applyCamera();}
  }
  pointerUp(event) {
    this.touches.delete(event.pointerId);
    if(this.suppressTouch){
      if(this.touches.size<2)this.pinch=null;
      if(!this.touches.size)this.suppressTouch=false;
      this.ignoreClickUntil=performance.now()+500;return;
    }
    const gesture=this.gesture;if(!gesture||event.pointerId!==gesture.pointer)return;
    this.gesture=null;this.stopAutoPan();this.host.classList.remove('is-gesturing','is-connecting');
    this.elements.get(gesture.slug)?.classList.remove('is-dragging');this.suppressClick=performance.now()+400;
    this.ignoreClickUntil=performance.now()+500;
    try{this.host.releasePointerCapture(event.pointerId);}catch{}
    if(gesture.kind==='connect') {
      const target=this.hit(event.clientX,event.clientY,gesture.slug);
      if(gesture.moved){if(target)this.complete(gesture.slug,target);else this.clearDraft();}
      else this.choosePort(gesture.slug);
    } else if(gesture.kind==='move'&&!gesture.moved)this.select(gesture.slug,true);
    else if(gesture.kind==='pan'&&!gesture.moved){this.clearDraft();this.clearSpotlight();}
    this.startMotion();
  }
  cancelGesture() {
    const gesture=this.gesture;this.gesture=null;this.stopAutoPan();this.host.classList.remove('is-gesturing','is-connecting');
    if(gesture){this.elements.get(gesture.slug)?.classList.remove('is-dragging');try{this.host.releasePointerCapture(gesture.pointer);}catch{}}
    this.clearDraft();
  }
  startAutoPan() {
    if(this.panFrame)return;
    const tick=()=>{
      this.panFrame=null;const gesture=this.gesture;if(gesture?.kind!=='connect'||!gesture.last)return;
      const rect=this.host.getBoundingClientRect(),{x,y}=gesture.last;
      if(x>=rect.left&&x<=rect.right&&y>=rect.top&&y<=rect.bottom) {
        const dx=x<rect.left+30 ? 6 : x>rect.right-30 ? -6 : 0,dy=y<rect.top+30 ? 6 : y>rect.bottom-30 ? -6 : 0;
        if(dx||dy){this.camera.x+=dx;this.camera.y+=dy;this.applyCamera();
          const target=this.hit(x,y,gesture.slug);this.setTarget(target);this.draft={source:gesture.slug,target,point:this.point(x,y)};this.scheduleDraw();}
      }
      this.panFrame=requestAnimationFrame(tick);
    };this.panFrame=requestAnimationFrame(tick);
  }
  stopAutoPan() {if(this.panFrame)cancelAnimationFrame(this.panFrame);this.panFrame=null;}
}
