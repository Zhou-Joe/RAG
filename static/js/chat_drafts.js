/* Text is tab-scoped. File handles stay in this page and are never written to web storage. */
(function (root) {
  'use strict';
  function create(user, input, attachments) {
    const prefix = 'engenie-draft:' + encodeURIComponent(root.APP_BASE || '/') + ':' + user + ':';
    let shared;
    try {
      if (root.parent !== root && root.parent.FosEmbeddedDrafts?.user === user) shared = root.parent.FosEmbeddedDrafts;
    } catch (_) { /* Cross-origin embeds keep drafts inside the frame. */ }
    const filesBySlot = shared?.files || new Map();
    const textBySlot = shared?.text || new Map();
    let slot = '';
    function saveText() {
      if (!slot) return;
      if (input.value) textBySlot.set(slot, input.value);
      else textBySlot.delete(slot);
      try {
        if (input.value) sessionStorage.setItem(prefix + slot, input.value);
        else sessionStorage.removeItem(prefix + slot);
      } catch (_) { /* Retain the in-memory draft if storage is full or disabled. */ }
    }
    input.addEventListener('input', saveText);
    function remove(key) {
      filesBySlot.delete(key);
      textBySlot.delete(key);
      try { sessionStorage.removeItem(prefix + key); } catch (_) {}
      if (slot === key) slot = '';
    }
    function saveCurrent() {
      if (!slot) return;
      saveText();
      const files = attachments.items().map(entry => entry.file);
      if (files.length) filesBySlot.set(slot, files);
      else filesBySlot.delete(slot);
    }
    document.addEventListener('engenie:save-draft', saveCurrent);
    function has(key) {
      if (filesBySlot.has(key) || textBySlot.has(key)) return true;
      try { return !!sessionStorage.getItem(prefix + key); }
      catch (_) { return false; }
    }
    function select(key, carry = false) {
      if (key === slot) return;
      if (carry) {
        remove(slot);
        slot = key;
        saveText();
        return;
      }
      saveCurrent();
      slot = key;
      attachments.clear();
      attachments.add(filesBySlot.get(key) || []);
      filesBySlot.delete(key);
      let text = textBySlot.get(key);
      try {
        text ??= sessionStorage.getItem(prefix + key);
        // Move older single-composer drafts only into their last known conversation.
        const previousThread = sessionStorage.getItem('rag-ask-' + user);
        const legacyKey = 'rag-assistant-draft-' + user;
        if (key === (previousThread ? 'thread/' + previousThread : 'new//')) {
          text ??= sessionStorage.getItem(legacyKey);
          sessionStorage.removeItem(legacyKey);
        }
      } catch (_) {}
      input.value = text || '';
      input.dispatchEvent(new Event('input'));
    }
    function clear() {
      slot = '';
      filesBySlot.clear();
      textBySlot.clear();
      try {
        sessionStorage.removeItem('rag-assistant-draft-' + user);
        for (const name of Object.keys(sessionStorage)) {
          if (name.startsWith(prefix)) sessionStorage.removeItem(name);
        }
      } catch (_) {}
      attachments.clear();
      input.value = '';
    }
    return {select, has, remove, clear};
  }
  root.FosChatDrafts = {create};
})(globalThis);
