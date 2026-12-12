/* Fold once when tools give way to an answer; keep subsequent user toggles. */
(function (root) {
  'use strict';
  const toolNames = {
    inspect_digest_sources:'Inspect selected libraries',compare_source_fields:'Compare tracker fields',
    preview_schedule:'Check upcoming runs',read_design_turn:'Read earlier proposal',
    validate_digest_design:'Validate proposal',read_digest_sources:'Read source data',
    search_personal_memory:'Search personal memory',save_personal_memory:'Update personal memory',
    kb_relationships:'Inspect knowledge base connections',kb_graph_search:'Search verified facts',
    kb_search:'Search knowledge bases',kb_read_chunks:'Read source passages',kb_select_evidence:'Select supporting evidence',kb_show_value:'Display answer card',kb_image_search:'Find images',
    kb_fetch_doc:'Read document content',kb_neighbor_chunk:'Read adjacent passages',tracker_preview:'Preview tracker',tracker_lookup:'Search tracker records',tracker_show_value:'Display answer card',
    tracker_analyze:'Analyze records and prepare report',tracker_visualize:'Create interactive data view',write_analysis:'Prepare analysis',check_analysis:'Check analysis progress',request_verified_export:'Prepare verified export',
    browser_open:'Open webpage',browser_snapshot:'Inspect page structure',browser_action:'Interact with webpage',browser_network:'Inspect network data',
    browser_read_response:'Read API response',browser_extract:'Extract page fields',test_browser_connector:'Replay and validate collection',
    list_mcp_tools:'List MCP tools',probe_mcp:'Test MCP tool',
    probe_api:'Test API data',search_api_docs:'Search documentation',read_api_documentation:'Read documentation',inspect_api_sample:'Inspect API sample',
    inspect_connector_environment:'Check collection environment',test_mapping:'Validate data mapping',show_data_preview:'Preview collected data',
    ask_user_questions:'Request missing information',set_source_access:'Configure source access',preview_calculation:'Preview calculation',
    configure_report_delivery:'Configure report delivery',get_current_time:'Check current time',inspect_task_history:'Inspect task history',
    get_report_site_address:'Check report site address',inspect_report_data:'Inspect report data',preview_report_calculation:'Preview report calculation',
    list_delivery_documents:'Find documents by date',read_delivery_document:'Read delivery source document',
    preview_scheduled_report:'Preview scheduled report',preview_triggered_report:'Preview conditional delivery',
    preview_feed_timestamp:'Preview record time',preview_engenie_digest:'Preview EnGenie Digest'
  };
  const progress = {
    '正在执行…':'Running…','正在执行':'Running','执行完成':'Completed','执行未完成':'Failed',
    '执行完成，请留意结果':'Completed with a warning','完成':'Completed','未通过':'Failed','请留意':'Warning',
    '本轮已结束，工具未返回完成结果':'Round ended without a tool completion result',
    '本轮已中断，工具未返回完成结果':'Round interrupted before the tool returned',
    '正在准备回答':'Preparing answer','正在处理':'Processing','正在整理结果':'Organizing results',
    '正在生成回答':'Generating answer','答案核对未通过':'Answer verification failed',
    '回答完成':'Answer complete','本轮未完成':'This round did not complete','已停止回答':'Answer stopped'
  };
  function english(value, fallback = 'Processing') {
    const source=String(value??'').trim();
    if(!source)return fallback;
    const translated=progress[source]||root.FOSI18n?.t(source,'en')||source;
    // Free-form diagnostics remain in the task log; controlled activity chrome
    // must stay English even when a server returns an untranslated message.
    return /[\u3400-\u9fff]/u.test(translated)?fallback:translated;
  }
  root.FosToolText = {message:english,name:(name,label)=>toolNames[name]||english(label||name,'Run tool')};
  class ToolDisclosure {
    constructor(){this.phase=null;}
    update(phase, open=true){
      if(phase!==this.phase){
        if(phase==='answer')open=false;
        else if(this.phase==='answer')open=true;
        this.phase=phase;
      }
      return open;
    }
    static builderPhase(job){
      const pending=new Set();let answering=false;
      for(const event of job.events||[]){
        const key=(event.turn||0)+':'+event.call_id;
        if(event.kind==='tool_start'){pending.add(key);answering=false;}
        else if(event.kind==='tool_end')pending.delete(key);
        else if(['phase','model_request'].includes(event.kind))answering=false;
        else if(event.kind==='token'&&String(event.text||'').trim())answering=true;
      }
      const completed=['answered','ready','needs_info','enabled','revised'].includes(job.status);
      return completed||(answering&&!pending.size)?'answer':'tools';
    }
  }
  root.FosToolDisclosure=ToolDisclosure;
  root.FosToolTrail = function(job, {el, detailStates, toolDisclosures, completedTools}) {
    const open = new Map();
    for (const ev of job.events || []) {
      const id=(ev.turn||0)+':'+ev.call_id;
      if (ev.kind === 'tool_start') open.set(id, {id,name:ev.tool,note:'Running…',seconds:null,state:'running'});
      else if (ev.kind === 'tool_end') { const row=open.get(id)||{id,name:ev.tool};row.seconds=ev.seconds??null;row.state=ev.warning?'warning':ev.ok===false?'error':'done';row.note=window.FosToolText?.message(ev.message,{warning:'Completed with a warning',error:'Failed',done:'Completed'}[row.state])||({warning:'Completed with a warning',error:'Failed',done:'Completed'})[row.state];open.set(id,row); }
    }
    const rows=[...open.values()];
    if(job.status!=='running')for(const row of rows)if(row.state==='running'){row.state='warning';row.note='Round ended without a tool completion result';}
    if (!rows.length) return null;
    const work = el('details', 'cx-work');work.setAttribute('translate','no');work.setAttribute('lang','en');work.dataset.nodeKey='tools';work.dataset.detailKey=job.id+':tools';
    let disclosure=toolDisclosures.get(job.id);
    if(!disclosure){disclosure=new window.FosToolDisclosure();toolDisclosures.set(job.id,disclosure);}
    work.open=disclosure.update(window.FosToolDisclosure.builderPhase(job),detailStates.get(work.dataset.detailKey)??true);
    detailStates.set(work.dataset.detailKey,work.open);
    work.append(el('summary', null, `Tool activity · ${rows.length} ${rows.length===1?'call':'calls'}`));
    const list = el('div', 'cx-tool-list');
    for (const row of rows) {
      const key=job.id+':'+row.id,fresh=row.state!=='running'&&!completedTools.has(key);
      if(row.state!=='running')completedTools.add(key);
      const line=el('div','cx-tool is-'+row.state+(fresh?' is-fresh':''));line.dataset.toolState=row.state;
      line.dataset.nodeKey='tool:'+row.id;
      const icon=el('span','cx-tool-icon');icon.setAttribute('aria-hidden','true');
      if(row.state==='done')icon.innerHTML='<svg viewBox="0 0 20 20" fill="none"><path d="m4 10 4 4 8-8" stroke="currentColor" stroke-width="2" stroke-linecap="round" stroke-linejoin="round"/></svg>';
      else if(row.state==='error')icon.innerHTML='<svg viewBox="0 0 20 20" fill="none"><path d="M6 6l8 8m0-8-8 8" stroke="currentColor" stroke-width="2" stroke-linecap="round"/></svg>';
      else if(row.state==='warning')icon.innerHTML='<svg viewBox="0 0 20 20" fill="none"><path d="M10 5v6" stroke="currentColor" stroke-width="2" stroke-linecap="round"/><circle cx="10" cy="15" r="1.2" fill="currentColor"/></svg>';
      const title=el('span','cx-tool-name',window.FosToolText?.name(row.name)||row.name||'Run tool');title.title=title.textContent;
      line.append(icon,title,el('span','cx-tool-note',row.note||'Completed'),el('span','cx-tool-time',row.seconds!=null?row.seconds+'s':row.state==='running'?'Running':'Finished'));
      list.append(line);
    }
    work.append(list); return work;
  };

})(globalThis);
