/* Preserve the compact layout across source selection and design revisions. */
(() => {
  'use strict';
  if(window.parent===window)return;
  const post=data=>parent.postMessage(data,location.origin);
  document.addEventListener('click',event=>{
    const a=event.target.closest('a[href]');
    if(!a||a.hasAttribute("data-task-top")||event.defaultPrevented||a.hasAttribute('download')||a.getAttribute('href').startsWith('#'))return;
    const url=new URL(a.href,location.href);
    if(url.origin===location.origin && a.closest('.digest-source-list,.dg-threads,.digest-sources .settings-navigation,.dg-designer .cx-header')
       && /\/(?:feeds\/builder|tracker\/delivery|libraries\/design(?:\/[a-f\d-]+)?)\/$/i.test(url.pathname)){
      url.searchParams.set('embed','1');
      a.href=url.href;
    }else if(url.protocol==='https:'||url.protocol==='http:'){
      a.target='_blank';a.rel='noopener noreferrer';
    }
  });
  window.addEventListener('message',event=>{
    if(event.origin!==location.origin||event.source!==parent||event.data?.type!=='automation:setup')return;
    const message=document.querySelector('#dgCompose [name=message]');
    if(message && event.data.answer && !document.getElementById('dgChatAnswer')){
      const field=document.createElement('input');
      field.type='hidden';field.name='chat_answer';field.id='dgChatAnswer';field.value=event.data.answer;
      document.getElementById('dgCompose').append(field);
    }
    if(message && event.data.text && !message.value){
      message.value=event.data.text;
      message.dispatchEvent(new Event('input',{bubbles:true}));
    }
  });
  // The cross-library editor replaces its form after each revision, without a frame load.
  const host=document.getElementById('pageContent');
  if(host?.querySelector('.dg-designer')){
    const notifyDesign=()=>{
      const match=location.pathname.match(/\/design\/([a-f0-9-]{36})\/$/i);
      if(match)post({type:'automation:draft',draft:match[1]});
    };
    new MutationObserver(notifyDesign).observe(host,{childList:true});
    notifyDesign();
  }
  document.addEventListener('keydown',event=>{
    if(event.key==='Escape'&&!document.querySelector('dialog[open]')&&!event.defaultPrevented)post({type:'automation:back'});
  });
  document.addEventListener('input',event=>{
    if(event.target.matches('#connectorPrompt,#dgCompose [name=message]'))post({type:'automation:dirty',dirty:!!event.target.value});
  });
  document.addEventListener('submit',event=>{
    if(event.target.id==='dgCompose')post({type:'automation:dirty',dirty:false});
  });
})();
